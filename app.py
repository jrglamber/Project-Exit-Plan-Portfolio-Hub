from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional

from financial_review import financial_review_line
import hub_metals_live_positions_bridge as metals_live
import hub_metals_lane_basket_r as metals_lane_r
from hub_basket_activity_guard import position_observation, transition_events
import hub_metals_combined_observed_hwm as metals_hwm
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

APP_NAME = "Project Exit Plan — Portfolio Hub"
APP_VERSION = "0.6.4"
SCHEMA_VERSION = 1

POLL_SECONDS = max(5, min(int(float(os.getenv("AGGREGATE_POLL_SECONDS", "20"))), 300))
SOURCE_TIMEOUT_SECONDS = max(1.0, min(float(os.getenv("AGGREGATE_SOURCE_TIMEOUT_SECONDS", "5")), 20.0))
STALE_AFTER_SECONDS = max(30, min(int(float(os.getenv("AGGREGATE_STALE_AFTER_SECONDS", "120"))), 3600))
SUMMARY_PATH = os.getenv("AGGREGATE_SUMMARY_PATH", "/api/portfolio-summary").strip() or "/api/portfolio-summary"
SOURCE_SECRET = os.getenv("AGGREGATE_SOURCE_SECRET", "").strip()

SOURCES = {
    "indices": {"label": "Indices", "url": os.getenv("INDICES_SERVICE_URL", "").strip().rstrip("/")},
    "metals": {"label": "Metals", "url": os.getenv("METALS_SERVICE_URL", "").strip().rstrip("/")},
    "bco": {"label": "BCO", "url": os.getenv("BCO_SERVICE_URL", "").strip().rstrip("/")},
}

# Short live-lane descriptions for the cockpit. These are presentation-only and
# can be overridden without changing producer contracts.
STRATEGY_LANE_NOTES = {
    "indices": os.getenv("INDICES_LANE_NOTE", "NAS100 + US500 live - long-only"),
    "metals": os.getenv("METALS_LANE_NOTE", "XAU LONG + XAU SHORT + XAG SHORT live; XAG LONG research-only"),
    "bco": os.getenv("BCO_LANE_NOTE", "BCO live"),
}

# Agreed manual portfolio risk profiles. Values are percentage points of live NAV.
# A button press recalculates the cash target from fresh producer/OANDA NAV.
FIXED_RISK_PCT_OF_NAV = {
    "indices": 0.05,
    "metals": 0.075,
    "bco": 0.10,
}

# v0.3.0: producer app versions are informational only.
# Compatibility is enforced by the shared portfolio-summary schema contract,
# not by exact Indices/Metals/BCO build numbers. Producer apps can therefore
# be upgraded independently without requiring a Portfolio Hub redeploy.
REQUIRED_SOURCE_SCHEMA_VERSION = SCHEMA_VERSION

LIVE_PORTFOLIO_STRATEGIES = tuple(
    x.strip().lower()
    for x in os.getenv("AGGREGATE_LIVE_STRATEGIES", "indices,metals,bco").split(",")
    if x.strip().lower() in SOURCES
)

# Indices and Metals read the same broker account independently, so their NAV
# snapshots can differ slightly simply because they were sampled seconds apart.
# Only flag a genuine mismatch when the spread is materially larger than normal
# live-market drift.
NAV_MISMATCH_ABS_GBP = max(
    0.01, float(os.getenv("PORTFOLIO_NAV_MISMATCH_ABS_GBP", "10"))
)
NAV_MISMATCH_PCT = max(
    0.0, float(os.getenv("PORTFOLIO_NAV_MISMATCH_PCT", "0.0025"))
)

# Signal-feed freshness is intentionally separate from service/API freshness.
# Hourly TradingView alerts can stop while the producer apps remain perfectly
# healthy, so the Hub tracks the most recent signal timestamp independently.
SIGNAL_WARN_AFTER_SECONDS = max(
    900, int(float(os.getenv("PORTFOLIO_SIGNAL_WARN_AFTER_SECONDS", "5400")))
)
SIGNAL_STALE_AFTER_SECONDS = max(
    SIGNAL_WARN_AFTER_SECONDS + 300,
    int(float(os.getenv("PORTFOLIO_SIGNAL_STALE_AFTER_SECONDS", "9000"))),
)


def signal_expected_now() -> bool:
    """Conservative 24/5 guard to avoid weekend false alarms.

    Producer feeds are hourly CFDs. We deliberately keep this broad: Monday to
    Friday is considered active. The 150-minute stale threshold tolerates a
    normal one-hour market/data pause without hiding a genuinely expired alert.
    """
    return datetime.now(timezone.utc).weekday() < 5


def signal_health_state(last_signal_at_utc: Any) -> Dict[str, Any]:
    age = iso_age_seconds(last_signal_at_utc)
    expected = signal_expected_now()
    if not expected:
        status = "MARKET_CLOSED"
    elif age is None:
        status = "UNKNOWN"
    elif age > SIGNAL_STALE_AFTER_SECONDS:
        status = "STALE"
    elif age > SIGNAL_WARN_AFTER_SECONDS:
        status = "LATE"
    else:
        status = "OK"
    return {
        "status": status,
        "expected_now": expected,
        "last_signal_at_utc": last_signal_at_utc or None,
        "age_seconds": age,
        "warn_after_seconds": SIGNAL_WARN_AFTER_SECONDS,
        "stale_after_seconds": SIGNAL_STALE_AFTER_SECONDS,
    }

app = FastAPI(title=APP_NAME, version=APP_VERSION)

_lock = threading.RLock()
_cache: Dict[str, Dict[str, Any]] = {}
_worker_started = False

# v0.4.0 cockpit telemetry is deliberately read-only. It observes the aggregate
# snapshots already fetched by the Hub; it never writes to producer services.
_telemetry_lock = threading.RLock()
_previous_material_state: Dict[str, Dict[str, Any]] = {}
_recent_activity = []
_portfolio_nav_high_water: Optional[float] = None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def safe_float(v: Any) -> Optional[float]:
    try:
        if v is None or v == "":
            return None
        return float(v)
    except Exception:
        return None


def safe_int(v: Any) -> Optional[int]:
    try:
        if v is None or v == "":
            return None
        return int(v)
    except Exception:
        return None


def iso_age_seconds(ts: Any) -> Optional[float]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds())
    except Exception:
        return None


def validate_summary(key: str, payload: Any) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("summary payload must be an object")
    schema = safe_int(payload.get("schema_version"))
    if schema != REQUIRED_SOURCE_SCHEMA_VERSION:
        raise ValueError(
            f"schema_version must be {REQUIRED_SOURCE_SCHEMA_VERSION}; received {schema}"
        )
    strategy = str(payload.get("strategy") or "").strip().lower()
    if strategy != key:
        raise ValueError(f"strategy must be '{key}'")

    basket = payload.get("basket")
    if not isinstance(basket, dict):
        raise ValueError("basket must be an object")
    accounting = payload.get("accounting") or {}
    health = payload.get("health") or {}
    exit_management = payload.get("exit_management") or {}
    if (
        not isinstance(accounting, dict)
        or not isinstance(health, dict)
        or not isinstance(exit_management, dict)
    ):
        raise ValueError("accounting, health and exit_management must be objects")

    updated_at = payload.get("updated_at_utc") or payload.get("updated_at")
    if not updated_at:
        raise ValueError("updated_at_utc is required")

    return {
        "schema_version": SCHEMA_VERSION,
        "strategy": strategy,
        "label": str(payload.get("label") or SOURCES[key]["label"]),
        "mode": str(payload.get("mode") or "unknown").lower(),
        "status": str(payload.get("status") or "unknown").upper(),
        "updated_at_utc": str(updated_at),
        "nav_gbp": safe_float(payload.get("nav_gbp")),
        "risk_per_trade_gbp": safe_float(payload.get("risk_per_trade_gbp")),
        "basket": {
            "direction": str(basket.get("direction") or "").upper(),
            "open_trades": safe_int(basket.get("open_trades")),
            "last_trade_opened_at_utc": basket.get("last_trade_opened_at_utc"),
            "pnl_gbp": safe_float(basket.get("pnl_gbp")),
            "pnl_r": safe_float(basket.get("pnl_r")),
            "high_water_gbp": safe_float(basket.get("high_water_gbp")),
            "high_water_r": safe_float(basket.get("high_water_r")),
            "high_water_at_utc": basket.get("high_water_at_utc"),
            "high_water_gbp_source": str(basket.get("high_water_gbp_source") or ""),
            "high_water_gbp_snapshot_at_utc": basket.get("high_water_gbp_snapshot_at_utc"),
            "giveback_gbp": safe_float(basket.get("giveback_gbp")),
            "giveback_r": safe_float(basket.get("giveback_r")),
        },
        "exit_management": {
            "current_manager": str(exit_management.get("current_manager") or ""),
            "next_cycle_manager": str(exit_management.get("next_cycle_manager") or ""),
            "cycle_id": exit_management.get("cycle_id"),
            "live_cutover_ready": bool(exit_management.get("live_cutover_ready")),
            "live_cutover_status": str(exit_management.get("live_cutover_status") or ""),
            "pending_broker_actions": safe_int(exit_management.get("pending_broker_actions")),
        },
        "accounting": {
            "realised_today_gbp": safe_float(accounting.get("realised_today_gbp")),
            "realised_week_gbp": safe_float(accounting.get("realised_week_gbp")),
            "realised_month_gbp": safe_float(accounting.get("realised_month_gbp")),
            "realised_all_time_gbp": safe_float(accounting.get("realised_all_time_gbp")),
        },
        "health": {
            "broker_ok": health.get("broker_ok"),
            "database_ok": health.get("database_ok"),
            "worker_ok": health.get("worker_ok"),
            "last_signal_at_utc": health.get("last_signal_at_utc"),
            "note": str(health.get("note") or ""),
        },
        "source_build": str(payload.get("source_build") or payload.get("version") or ""),
    }


def fetch_metals_authoritative_reporting(base: str, headers: Dict[str, str]) -> Dict[str, Any]:
    """Strictly versioned and timestamped consolidated reporting contract."""
    req = urllib.request.Request(
        base + "/api/live-metals-reporting-snapshot", headers=headers, method="GET"
    )
    with urllib.request.urlopen(req, timeout=SOURCE_TIMEOUT_SECONDS) as resp:
        if int(getattr(resp, "status", 200)) != 200:
            raise RuntimeError("LIVE Metals reporting snapshot HTTP error")
        payload = json.loads(resp.read().decode("utf-8"))
    if (not isinstance(payload, dict)
            or payload.get("version") != "metals_reporting_snapshot_v1_20261118"
            or payload.get("scope") != metals_live.EXPECTED_SCOPE
            or payload.get("read_only") is not True
            or payload.get("execution_authority") is not False
            or not all(isinstance(payload.get(k), dict)
                       for k in ("positions", "combined", "cash", "risk"))):
        raise ValueError("Canonical Metals reporting snapshot contract invalid")
    age = iso_age_seconds(payload.get("generated_at_utc"))
    try:
        check = datetime.fromisoformat(str(payload.get("generated_at_utc")).replace("Z", "+00:00"))
        if check.tzinfo is None:
            raise ValueError("Timestamp missing timezone")
        ahead = (check.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("Metals reporting snapshot timestamp invalid") from exc
    if age is None or age > STALE_AFTER_SECONDS or ahead > 10:
        raise ValueError("Canonical Metals reporting snapshot stale or future")
    return payload


def fetch_metals_live_positions(base: str, headers: Dict[str, str]) -> Dict[str, Any]:
    """Fetch current LIVE broker-backed XAU+XAG, not demo or historical estimates."""
    req = urllib.request.Request(base + "/api/live-metals-open-positions", headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=SOURCE_TIMEOUT_SECONDS) as resp:
        if int(getattr(resp, "status", 200)) != 200:
            raise RuntimeError("LIVE Metals open positions HTTP error")
        payload = json.loads(resp.read().decode("utf-8"))
    return metals_live.verify(payload, max_age_seconds=STALE_AFTER_SECONDS)


def fetch_metals_combined_high_water(base: str, headers: Dict[str, str]) -> Dict[str, Any]:
    """Read the separate producer-persisted peak of combined LIVE open P&L."""
    req = urllib.request.Request(base + "/api/live-metals-open-pnl", headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=SOURCE_TIMEOUT_SECONDS) as resp:
        if int(getattr(resp,"status",200)) != 200:
            raise RuntimeError("LIVE Metals combined peak HTTP error")
        payload=json.loads(resp.read().decode("utf-8"))
    if not isinstance(payload,dict):
        raise ValueError("LIVE Metals combined high-water payload invalid")
    return payload


def fetch_metals_lane_accounting(base: str, headers: Dict[str, str]) -> Dict[str, Any]:
    """Optional, read-only producer probe; never promote unverified P&L."""
    req = urllib.request.Request(base + "/api/live-metals-lane-accounting", headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=SOURCE_TIMEOUT_SECONDS) as resp:
        if int(getattr(resp, "status", 200)) != 200:
            raise RuntimeError("Metals lane accounting HTTP error")
        payload = json.loads(resp.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Metals lane accounting must be an object")
    return payload



def fetch_metals_position_witness(base: str, headers: Dict[str, str], proof: Dict[str, Any]) -> Dict[str, Any]:
    """Retry a transient cross-endpoint broker-population mismatch; no writes.

    The XAU/XAG position and stop-risk endpoints independently read the broker.
    An out-of-sync pair must never be reported as 40/2 'missing stops' or as
    genuine flatten/reopen activity. An unavailable risk witness does not
    invalidate separately verified position P&L.
    """
    from hub_metals_snapshot_coherence import population_consistent
    def read_risk():
        req = urllib.request.Request(
            base + "/api/portfolio-risk", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=SOURCE_TIMEOUT_SECONDS) as res:
            return json.loads(res.read().decode("utf-8"))
    try:
        risk = read_risk()
    except Exception:
        return proof  # The independent stop-floor guard still reports risk failure.
    match = population_consistent(proof, risk)
    for _ in range(2):
        if match is not False:
            break
        time.sleep(0.2)
        proof = fetch_metals_live_positions(base, headers)
        try:
            risk = read_risk()
        except Exception:
            return proof
        match = population_consistent(proof, risk)
    if match is False:
        raise ValueError(
            "LIVE Metals broker position/risk snapshot mismatch after retry; "
            "positions treated as unknown (not flat); no missing-stop inference"
        )
    return proof


def fetch_source(key: str) -> Dict[str, Any]:
    base = SOURCES[key]["url"]
    if not base:
        raise ValueError(f"{key} service URL is not configured")
    headers = {"Accept": "application/json", "User-Agent": f"ProjectExitPlanAggregate/{APP_VERSION}"}
    if SOURCE_SECRET:
        headers["X-Aggregate-Secret"] = SOURCE_SECRET
    req = urllib.request.Request(base + SUMMARY_PATH, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=SOURCE_TIMEOUT_SECONDS) as resp:
        raw = resp.read()
        if int(getattr(resp, "status", 200)) != 200:
            raise RuntimeError(f"HTTP {getattr(resp, 'status', 'error')}")
    validated = validate_summary(key, json.loads(raw.decode("utf-8")))
    if key == "bco":
        # The production BCO new-entry pause is independent of service health.
        try:
            from hub_bco_pause_contract import verify_bco_pause
            request_pause = urllib.request.Request(
                base + "/bco-live-entry-pause-v2", headers=headers, method="GET")
            with urllib.request.urlopen(request_pause, timeout=min(SOURCE_TIMEOUT_SECONDS, 2.0)) as reply_pause:
                result_pause = json.loads(reply_pause.read().decode("utf-8"))
            validated["entry_pause"] = verify_bco_pause(result_pause)
        except Exception as exc:
            validated["entry_pause"] = {
                "ok": False, "paused": None,
                "error": f"{type(exc).__name__}: {exc}"[:160],
            }
    if key == "metals":
        # One producer-owned broker sample replaces four independently timed
        # calls; each financial proof remains independently fail-closed.
        try:
            report = fetch_metals_authoritative_reporting(base, headers)
        except Exception as exc:
            report = {"positions": None, "combined": None, "cash": None,
                      "risk": None, "error": f"{type(exc).__name__}: {exc}"[:160]}
        validated["live_metals_report"] = {
            "version": report.get("version"),
            "generated_at_utc": report.get("generated_at_utc"),
            "error": report.get("error"),
        }
        # Preserve broker-account XAU proof without relabelling it as strategy P&L.
        xau_account_cash = report.get("xau_account_cash") or {}
        accounting = validated.setdefault("accounting", {})
        # Lane accounting is an independent read-only producer contract. Keep it
        # separate from aggregate cash so a partial XAG proof cannot relabel XAU.
        try:
            lane_report = fetch_metals_lane_accounting(base, headers)
            lane_time = lane_report.get("time_utc")
            lane_age = iso_age_seconds(lane_time)
            lane_records = lane_report.get("live_lanes")
            if lane_age is None or lane_age > STALE_AFTER_SECONDS:
                raise ValueError("Metals lane accounting is stale or has no timestamp")
            if not isinstance(lane_records, dict):
                raise ValueError("Metals lane accounting has no lane records")
            accounting["live_lane_accounting"] = {
                "time_utc": lane_time,
                "reconciled": lane_report.get("reconciled") is True,
                "coverage_verified": lane_report.get("coverage_verified") is True,
                "xag_short_net_gbp_verified": lane_report.get("xag_short_net_gbp_verified") is True,
                "live_lanes": lane_records,
            }
        except Exception as exc:
            accounting["live_lane_accounting"] = {
                "status": "unavailable",
                "error": f"{type(exc).__name__}: {exc}"[:160],
            }
        if (xau_account_cash.get("ok") is True
                and xau_account_cash.get("scope") == "OANDA_ACCOUNT_ALL_XAU_NOT_STRATEGY_OWNERSHIP"
                and xau_account_cash.get("status") == "BROKER_ACCOUNT_VERIFIED_NOT_STRATEGY_ATTRIBUTED"):
            accounting["xau_broker_account_cash"] = {
                "status": "BROKER_ACCOUNT_VERIFIED_NOT_STRATEGY_ATTRIBUTED",
                "scope": xau_account_cash["scope"],
                "directions": xau_account_cash.get("directions"),
                "trade_counts": xau_account_cash.get("trade_counts"),
                "account_currency": xau_account_cash.get("account_currency"),
            }
        else:
            accounting["xau_broker_account_cash"] = {
                "status": "UNVERIFIED", "directions": None,
            }

        cash = report.get("cash") or {}
        if cash.get("ok") is True and isinstance(cash.get("proof"), dict):
            try:
                from hub_metals_xag_cash_proof import combine_xau_xag
                combine_xau_xag(validated, {
                    "reconciled": False, "xag_short_net_gbp_verified": True,
                    "xag_short_verified_realised": cash["proof"],
                })
            except Exception:
                cash = dict(cash, ok=False, status="UNVERIFIED",
                            reason_type="CashScopeValidationFailed")
        if accounting.get("xag_short_broker_net_verified") is not True:
            for field in ("realised_today_gbp", "realised_week_gbp",
                          "realised_month_gbp", "realised_all_time_gbp"):
                accounting.setdefault("xau_only_" + field, accounting.get(field))
                accounting[field] = None
            accounting["realised_scope"] = "COMBINED_METALS_CASH_UNVERIFIED"
            accounting["lane_reporting_status"] = (
                "audit_refreshing" if cash.get("status") == "REFRESHING"
                else "awaiting_reconciliation"
            )
        validated["live_metals_report"]["cash_status"] = (
            "BROKER_VERIFIED" if accounting.get("xag_short_broker_net_verified")
            else str(cash.get("status") or "UNVERIFIED")
        )

        proof = None
        try:
            proof = metals_live.verify(report.get("positions"),
                                       max_age_seconds=STALE_AFTER_SECONDS)
            metals_live.apply(validated, proof)
        except Exception as exc:
            metals_live.mark_incomplete(validated, f"{type(exc).__name__}: {exc}")
        if proof is not None:
            try:
                observed = metals_hwm.verify(report.get("combined"), proof,
                                             max_age_seconds=STALE_AFTER_SECONDS)
                metals_hwm.apply(validated, observed)
            except Exception as exc:
                metals_hwm.mark_unavailable(validated, f"{type(exc).__name__}: {exc}")
        else:
            metals_hwm.mark_unavailable(validated, "LIVE combined broker positions unverified")

        # XAG R is its own per-trade initial-risk multiple. Never substitute
        # XAU R, or values sampled against another broker position population.
        try:
            metals_lane_r.apply(validated, report.get("xag_short_open_basket"), proof)
        except Exception as exc:
            metals_lane_r.mark_unavailable(validated, f"{type(exc).__name__}: {exc}")

        risk_section = report.get("risk") or {}
        risk = risk_section.get("data")
        matched = False
        if proof is not None and risk_section.get("ok") is True and isinstance(risk, dict):
            from hub_metals_snapshot_coherence import population_consistent
            matched = population_consistent(report.get("positions"), risk) is True
        validated["live_metals_report_risk"] = (
            dict(risk) if matched else {
                "ok": False, "scope": "metals",
                "error": "Risk not matched to authoritative Metals position sample",
            }
        )
        validated["live_metals_report"]["risk_status"] = (
            "BROKER_POPULATION_MATCHED" if matched else
            str(risk_section.get("status") or "UNVERIFIED")
        )
    return validated


def refresh_one(key: str) -> None:
    checked = now_iso()
    try:
        data = fetch_source(key)
        with _lock:
            _cache[key] = {
                "ok": True,
                "checked_at_utc": checked,
                "error": None,
                "data": data,
                "last_good_at_utc": checked,
            }
    except Exception as exc:
        with _lock:
            previous = _cache.get(key, {})
            _cache[key] = {
                "ok": False,
                "checked_at_utc": checked,
                "error": f"{type(exc).__name__}: {exc}",
                "data": previous.get("data"),
                "last_good_at_utc": previous.get("last_good_at_utc"),
            }


def fetch_metals_research_review(limit: int = 250) -> Dict[str, Any]:
    """Read-only full-history Metals practice performance bridge."""
    base = SOURCES["metals"]["url"]
    if not base:
        return {"status": "error", "error": "metals service URL not configured", "data": {}}
    headers = {"Accept": "application/json", "User-Agent": f"ProjectExitPlanAggregate/{APP_VERSION}"}
    if SOURCE_SECRET:
        headers["X-Aggregate-Secret"] = SOURCE_SECRET
    try:
        req = urllib.request.Request(base + "/analysis/practice-performance", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=SOURCE_TIMEOUT_SECONDS) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return {"status": payload.get("status", "ok"), "time_utc": payload.get("time_utc", now_iso()),
                "read_only_interface": True, "execution_authority": False,
                "source": "metals:/analysis/practice-performance", "data": payload}
    except Exception as exc:
        return {"status": "error", "time_utc": now_iso(), "read_only_interface": True,
                "execution_authority": False, "error": f"{type(exc).__name__}: {exc}", "data": {}}


def fetch_short_research_review(key: str) -> Dict[str, Any]:
    """Read-only SHORT promotion evidence from existing prospective research."""
    path = "/index-directional-intelligence" if key == "indices" else "/analysis/short-lane-performance"
    base = SOURCES[key]["url"]
    headers={"Accept":"application/json","User-Agent":f"ProjectExitPlanAggregate/{APP_VERSION}"}
    if SOURCE_SECRET: headers["X-Aggregate-Secret"]=SOURCE_SECRET
    try:
        req=urllib.request.Request(base+path,headers=headers,method="GET")
        with urllib.request.urlopen(req,timeout=SOURCE_TIMEOUT_SECONDS) as resp:
            payload=json.loads(resp.read().decode("utf-8"))
        shorts = ([payload] if key == "bco" and payload.get("lane") == "SHORT" else [g for g in (payload.get("groups") or []) if str(g.get("direction") or "").upper()=="SHORT"])
        return {"status":"ok","time_utc":payload.get("time_utc",now_iso()),"read_only_interface":True,
                "execution_authority":False,"accounting_basis":payload.get("accounting_basis"),
                "source":key+":"+path,"short_lanes":shorts}
    except Exception as exc:
        return {"status":"error","time_utc":now_iso(),"read_only_interface":True,
                "execution_authority":False,"error":f"{type(exc).__name__}: {exc}","short_lanes":[]}

@app.get("/api/research/short-lanes")
def short_lane_review() -> Dict[str, Any]:
    return {"indices":fetch_short_research_review("indices"),"bco":fetch_short_research_review("bco"),
            "metals":fetch_metals_research_review(250)}

def metals_practice_sample() -> Dict[str, Any]:
    base=SOURCES["metals"]["url"]; headers={"Accept":"application/json","User-Agent":f"ProjectExitPlanAggregate/{APP_VERSION}"}
    if SOURCE_SECRET: headers["X-Aggregate-Secret"]=SOURCE_SECRET
    try:
        req=urllib.request.Request(base+"/analysis/practice-accounting-sample",headers=headers,method="GET")
        with urllib.request.urlopen(req,timeout=SOURCE_TIMEOUT_SECONDS) as resp: return json.loads(resp.read().decode("utf-8"))
    except Exception as exc: return {"status":"error","error":f"{type(exc).__name__}: {exc}"}

def metals_history_probe() -> Dict[str, Any]:
    base = SOURCES["metals"]["url"]
    headers = {"Accept":"application/json","User-Agent":f"ProjectExitPlanAggregate/{APP_VERSION}"}
    req = urllib.request.Request(base+"/analysis/practice-history-sample",headers=headers,method="GET")
    try:
        with urllib.request.urlopen(req,timeout=SOURCE_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"status":"error","error":str(exc)}

@app.get("/api/research/metals-practice-schema")
def metals_practice_schema() -> Dict[str, Any]:
    base = SOURCES["metals"]["url"]
    headers = {"Accept":"application/json","User-Agent":f"ProjectExitPlanAggregate/{APP_VERSION}"}
    if SOURCE_SECRET: headers["X-Aggregate-Secret"] = SOURCE_SECRET
    try:
        req=urllib.request.Request(base+"/analysis/practice-accounting-schema",headers=headers,method="GET")
        with urllib.request.urlopen(req,timeout=SOURCE_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"status":"error","error":f"{type(exc).__name__}: {exc}"}

@app.get("/api/research/metals-practice")
def metals_practice_review(limit: int = 250) -> Dict[str, Any]:
    return fetch_metals_research_review(limit)


def refresh_all() -> None:
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(refresh_one, k) for k in SOURCES]
        for f in as_completed(futures):
            try:
                f.result()
            except Exception:
                pass


def _worker() -> None:
    while True:
        refresh_all()
        try:
            print(financial_review_line(aggregate_snapshot()), flush=True)
        except Exception as exc:
            print('PEP_FINANCIAL_REVIEW_ERROR ' + str(exc), flush=True)
        try:
            research = fetch_metals_research_review(250)
            compact = json.dumps(research, separators=(",", ":"), default=str)
            print("PEP_METALS_RESEARCH_REVIEW " + compact, flush=True)
        except Exception as exc:
            print("PEP_METALS_RESEARCH_REVIEW_ERROR " + str(exc), flush=True)
        try:
            shorts={"indices":fetch_short_research_review("indices"),"bco":fetch_short_research_review("bco")}
            print("PEP_SHORT_LANES_REVIEW "+json.dumps(shorts,separators=(",",":"),default=str),flush=True)
        except Exception as exc:
            print("PEP_SHORT_LANES_REVIEW_ERROR "+str(exc),flush=True)
        time.sleep(POLL_SECONDS)


@app.on_event("startup")
def startup() -> None:
    global _worker_started
    if not _worker_started:
        _worker_started = True
        threading.Thread(target=_worker, daemon=True, name="aggregate-poller").start()


def source_view(key: str) -> Dict[str, Any]:
    with _lock:
        state = dict(_cache.get(key, {}))
    data = state.get("data")
    age = iso_age_seconds(data.get("updated_at_utc")) if isinstance(data, dict) else None
    state["data_age_seconds"] = age
    state["stale"] = bool(age is None or age > STALE_AFTER_SECONDS)
    state["configured"] = bool(SOURCES[key]["url"])
    # A successful fetch/validation proves the producer speaks the required
    # schema. Build/version remains informational for display and audit only.
    reported_build = str(data.get("source_build") or "") if isinstance(data, dict) else ""
    state["reported_build"] = reported_build
    state["required_schema_version"] = REQUIRED_SOURCE_SCHEMA_VERSION
    state["reported_schema_version"] = (
        safe_int(data.get("schema_version")) if isinstance(data, dict) else None
    )
    state["contract_match"] = bool(
        isinstance(data, dict)
        and state["reported_schema_version"] == REQUIRED_SOURCE_SCHEMA_VERSION
    )
    health = data.get("health") if isinstance(data, dict) else {}
    last_signal_at_utc = (health or {}).get("last_signal_at_utc") if isinstance(health, dict) else None
    state["signal"] = signal_health_state(last_signal_at_utc)
    return state



def _next_month_end_utc() -> str:
    now = datetime.now(timezone.utc)
    if now.month == 12:
        first_next = datetime(now.year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        first_next = datetime(now.year, now.month + 1, 1, tzinfo=timezone.utc)
    return (first_next - timedelta(seconds=1)).isoformat()


def _append_activity(kind: str, strategy: str, message: str, tone: str = "info") -> None:
    _recent_activity.insert(0, {
        "at_utc": now_iso(),
        "kind": kind,
        "strategy": strategy,
        "label": SOURCES.get(strategy, {}).get("label", strategy.title()),
        "message": message,
        "tone": tone,
    })
    del _recent_activity[40:]


def _record_material_state(views: Dict[str, Dict[str, Any]]) -> None:
    with _telemetry_lock:
        for key, view in views.items():
            data = view.get("data") if isinstance(view, dict) else None
            if not isinstance(data, dict):
                continue
            basket = data.get("basket") or {}
            exit_mgmt = data.get("exit_management") or {}
            accounting = data.get("accounting") or {}
            signal = view.get("signal") or {}
            current = {
                "mode": str(data.get("mode") or "unknown").lower(),
                "open_trades": safe_int(basket.get("open_trades")) or 0,
                "realised_all_time_gbp": safe_float(accounting.get("realised_all_time_gbp")),
                "realised_scope": str(accounting.get("realised_scope") or ""),
                "xag_broker_net_verified": accounting.get("xag_short_broker_net_verified") is True,
                "high_water_gbp": safe_float(basket.get("high_water_gbp")),
                "manager": str(exit_mgmt.get("current_manager") or ""),
                "pending": safe_int(exit_mgmt.get("pending_broker_actions")) or 0,
                "risk_per_trade_gbp": safe_float(data.get("risk_per_trade_gbp")),
                "signal": str(signal.get("status") or "UNKNOWN").upper(),
                "stale": bool(view.get("stale")),
                "ok": bool(view.get("ok")),
            }
            # Position-feed failures are unknown, never zero trades.
            # Require broker-verified Metals trade identities before making
            # claims about physical basket openings or flattening.
            observed_count, observed_verified = position_observation(key, view)
            current["open_trades"] = observed_count
            current["position_verified"] = observed_verified
            previous = _previous_material_state.get(key)
            if previous:
                for kind, message, tone in transition_events(key, previous, current):
                    _append_activity(kind, key, message, tone)

                prev_realised = safe_float(previous.get("realised_all_time_gbp"))
                cur_realised = safe_float(current.get("realised_all_time_gbp"))
                # Only compare like-for-like broker-verified Metals cash scopes.
                # A temporary XAG audit gap must not look like banked profit,
                # a reversal or a broker trade closure in the activity feed.
                cash_comparable = (key != "metals" or (
                    previous.get("xag_broker_net_verified") is True
                    and current.get("xag_broker_net_verified") is True
                    and previous.get("realised_scope") == current.get("realised_scope")
                    and current.get("realised_scope") == "XAU_LEGACY_PLUS_XAG_SHORT_NET_BROKER_VERIFIED"))
                if cash_comparable and prev_realised is not None and cur_realised is not None:
                    delta = cur_realised - prev_realised
                    if abs(delta) >= 0.01:
                        sign = "+" if delta > 0 else ""
                        # A difference between reported realised snapshots
                        # can be ledger backfill/re-attribution, not a trade.
                        # Never describe this as a verified broker closure.
                        _append_activity(
                            "realised_report_revision" if key == "metals" else "realised",
                            key,
                            (f"Reported realised P&L revised {sign}GBP {delta:.2f}"
                             " (snapshot comparison; not a confirmed trade closure)"
                             if key == "metals" else
                             f"Realised P&L changed {sign}GBP {delta:.2f}"),
                            "info" if key == "metals" else ("good" if delta > 0 else "bad"),
                        )

                prev_hwm = safe_float(previous.get("high_water_gbp"))
                cur_hwm = safe_float(current.get("high_water_gbp"))
                # A tiny downward change in sampled HWM is not proof that
                # an actual basket high-water reset was executed.
                if (current.get("position_verified") is True
                        and previous.get("position_verified") is True
                        and (current.get("open_trades") or 0) > 0
                        and prev_hwm is not None and cur_hwm is not None
                        and cur_hwm < prev_hwm - max(0.50, abs(prev_hwm) * 0.01)):
                    _append_activity(
                        "high_water_decrease_observed", key,
                        f"Reported high-water declined GBP {prev_hwm:.2f} -> GBP {cur_hwm:.2f}; reset not broker-confirmed",
                        "warn",
                    )

                if current["manager"] and previous.get("manager") and current["manager"] != previous.get("manager"):
                    _append_activity("manager_change", key, f"Exit manager {previous.get('manager')} -> {current['manager']}", "info")

                if current["mode"] != previous.get("mode"):
                    _append_activity("mode_change", key, f"Mode changed {str(previous.get('mode')).upper()} -> {current['mode'].upper()}", "info")

                prev_risk = safe_float(previous.get("risk_per_trade_gbp"))
                cur_risk = safe_float(current.get("risk_per_trade_gbp"))
                if prev_risk is not None and cur_risk is not None and abs(cur_risk - prev_risk) >= 0.005:
                    _append_activity(
                        "risk_change", key,
                        f"New-trade risk changed GBP {prev_risk:.2f} -> GBP {cur_risk:.2f}",
                        "warn" if cur_risk > prev_risk else "info",
                    )

                if current["pending"] > 0 and int(previous.get("pending") or 0) == 0:
                    _append_activity("pending_broker_action", key, f"{current['pending']} pending broker action(s)", "warn")

                if current["signal"] != previous.get("signal"):
                    if current["signal"] in {"STALE", "UNKNOWN"}:
                        _append_activity("signal_health", key, f"Signal feed {current['signal']}", "bad")
                    elif previous.get("signal") in {"STALE", "UNKNOWN", "LATE"} and current["signal"] == "OK":
                        _append_activity("signal_health", key, "Signal feed recovered", "good")
            _previous_material_state[key] = current



def aggregate_snapshot() -> Dict[str, Any]:
    global _portfolio_nav_high_water
    views = {k: source_view(k) for k in SOURCES}

    live_rows = []
    portfolio_warnings = []
    for key in LIVE_PORTFOLIO_STRATEGIES:
        view = views.get(key) or {}
        data = view.get("data")
        if not isinstance(data, dict):
            portfolio_warnings.append(f"{key}: unavailable")
            continue
        if str(data.get("mode") or "").lower() != "live":
            portfolio_warnings.append(f"{key}: mode={data.get('mode') or 'unknown'}")
            continue
        if view.get("stale"):
            portfolio_warnings.append(f"{key}: stale")
        live_rows.append((key, data, view))

    live_values = [row[1] for row in live_rows]

    nav_candidates = []
    for key, data, view in live_rows:
        nav_value = data.get("nav_gbp")
        if nav_value is None:
            continue
        updated_raw = data.get("updated_at_utc") or ""
        try:
            updated_dt = datetime.fromisoformat(str(updated_raw).replace("Z", "+00:00"))
            if updated_dt.tzinfo is None:
                updated_dt = updated_dt.replace(tzinfo=timezone.utc)
            updated_ts = updated_dt.timestamp()
        except Exception:
            updated_ts = 0.0
        nav_candidates.append((updated_ts, key, float(nav_value)))

    nav_candidates.sort(reverse=True)
    nav = nav_candidates[0][2] if nav_candidates else None
    nav_source = nav_candidates[0][1] if nav_candidates else None
    nav_values = [row[2] for row in nav_candidates]
    nav_spread_gbp = max(nav_values) - min(nav_values) if len(nav_values) > 1 else 0.0
    nav_reference = sum(nav_values) / len(nav_values) if nav_values else 0.0
    nav_tolerance_gbp = max(NAV_MISMATCH_ABS_GBP, abs(nav_reference) * NAV_MISMATCH_PCT)
    nav_disagreement = bool(len(nav_values) > 1 and nav_spread_gbp > nav_tolerance_gbp)
    if nav_disagreement:
        portfolio_warnings.append("live NAV mismatch")

    with _telemetry_lock:
        if nav is not None and (_portfolio_nav_high_water is None or nav > _portfolio_nav_high_water):
            _portfolio_nav_high_water = nav
        nav_hwm = _portfolio_nav_high_water
    drawdown = (nav_hwm - nav) if nav is not None and nav_hwm is not None else None

    pnl_values = [
        d.get("basket", {}).get("pnl_gbp")
        for d in live_values
    ]
    open_pnl_complete = bool(live_values) and all(v is not None for v in pnl_values)
    total_unrealised = sum(pnl_values) if open_pnl_complete else None
    if not open_pnl_complete:
        portfolio_warnings.append("live open P&L unavailable for one or more strategies")

    def sum_accounting(field: str) -> Optional[float]:
        # Never label a partial sum as entire LIVE portfolio realised cash.
        # Most importantly, a missing XAG audit must NOT silently substitute
        # the XAU-only number nor the sum of the other strategies.
        if len(live_rows) != len(LIVE_PORTFOLIO_STRATEGIES):
            return None
        values = [safe_float((d.get("accounting") or {}).get(field)) for d in live_values]
        return sum(values) if values and all(v is not None for v in values) else None

    realised_today = sum_accounting("realised_today_gbp")
    realised_week = sum_accounting("realised_week_gbp")
    realised_month = sum_accounting("realised_month_gbp")
    realised_all_time = sum_accounting("realised_all_time_gbp")
    if any(v is None for v in (realised_week,realised_month,realised_all_time)):
        portfolio_warnings.append("live realised P&L incomplete; at least one strategy not broker-verified")
    month_total = (
        realised_month + total_unrealised
        if realised_month is not None and total_unrealised is not None
        else None
    )

    open_risk_values = []
    risk_scope_warnings = []
    for key, d, _view in live_rows:
        basket = d.get("basket", {})
        count = basket.get("open_trades")
        risk = d.get("risk_per_trade_gbp")
        if key == "metals":
            # The fixed Metals risk value is XAU's base request, not XAG's
            # separately sized one-unit pilot. Never multiply XAG positions
            # by XAU per-trade risk; show a partial estimate explicitly.
            count = basket.get("xau_only_open_trades")
            if (basket.get("live_xag_short_open_count") or 0) > 0:
                risk_scope_warnings.append("Metals XAG Short pilot risk excluded")
        if count is not None and risk is not None:
            open_risk_values.append(max(0, count) * max(0.0, risk))
    open_risk = sum(open_risk_values) if open_risk_values else None

    signal_alerts = []
    attention = []
    for key, view in views.items():
        data = view.get("data") if isinstance(view, dict) else None
        sig = view.get("signal") or {}
        status = str(sig.get("status") or "UNKNOWN").upper()
        mode = ((data or {}).get("mode") if isinstance(data, dict) else None)
        if status in ("STALE", "UNKNOWN") and sig.get("expected_now"):
            signal_alerts.append({
                "strategy": key, "label": SOURCES[key]["label"], "status": status,
                "last_signal_at_utc": sig.get("last_signal_at_utc"),
                "age_seconds": sig.get("age_seconds"), "mode": mode,
            })
        if not view.get("configured"):
            attention.append({"strategy": key, "severity": "bad", "message": "Source not configured"})
        elif not isinstance(data, dict):
            attention.append({"strategy": key, "severity": "bad", "message": "Source unavailable"})
        else:
            if view.get("stale"):
                attention.append({"strategy": key, "severity": "warn", "message": "Producer data stale"})
            if view.get("contract_match") is False:
                attention.append({"strategy": key, "severity": "bad", "message": "Schema mismatch"})
            health = data.get("health") or {}
            for health_key, label in (("broker_ok", "Broker"), ("database_ok", "Database"), ("worker_ok", "Worker")):
                if health.get(health_key) is False:
                    attention.append({"strategy": key, "severity": "bad", "message": f"{label} health failed"})
            pending = safe_int((data.get("exit_management") or {}).get("pending_broker_actions"))
            if pending:
                attention.append({"strategy": key, "severity": "warn", "message": f"{pending} pending broker action(s)"})
            if status in {"STALE", "UNKNOWN"} and sig.get("expected_now"):
                attention.append({"strategy": key, "severity": "bad", "message": f"Signal feed {status}"})
            elif status == "LATE":
                attention.append({"strategy": key, "severity": "warn", "message": "Signal feed late"})
    if nav_disagreement:
        attention.append({"strategy": "portfolio", "severity": "warn", "message": "Live NAV sources disagree materially"})

    # Operational health (workers, candles, broker connectivity) is not the
    # same as financial-reporting health. Never show "All systems healthy"
    # while a live basket's P&L is unknown or Metals reconciliation is pending.
    for key, data, _view in live_rows:
        basket = data.get("basket") or {}
        accounting = data.get("accounting") or {}
        if key == "metals":
            reporting_issues = []
            if safe_float(basket.get("pnl_gbp")) is None:
                reporting_issues.append("XAU + XAG SHORT broker P&L unverified")
            if basket.get("combined_high_water_status") != "OBSERVED_COMBINED_LIVE":
                reporting_issues.append("combined high-water unavailable")
            if basket.get("live_xag_short_r_status") != "BROKER_LEDGER_VERIFIED":
                reporting_issues.append("XAG SHORT open R unverified")
            lane_status = str(accounting.get("lane_reporting_status") or "")
            if lane_status and lane_status != "available":
                reporting_issues.append("lane accounting " + lane_status.replace("_", " "))
            if reporting_issues:
                attention.append({
                    "strategy": key,
                    "severity": "warn",
                    "message": "Metals reporting: " + "; ".join(reporting_issues),
                })
        elif safe_float(basket.get("pnl_gbp")) is None:
            attention.append({
                "strategy": key,
                "severity": "warn",
                "message": "Live open P&L unverified",
            })

    _record_material_state(views)

    portfolio_row = {
        "scope": list(LIVE_PORTFOLIO_STRATEGIES),
        "complete": len(portfolio_warnings) == 0,
        "warnings": portfolio_warnings,
        "nav_gbp": nav,
        "nav_source": nav_source,
        "nav_spread_gbp": nav_spread_gbp,
        "nav_tolerance_gbp": nav_tolerance_gbp,
        "nav_disagreement": nav_disagreement,
        "unrealised_pnl_gbp": total_unrealised,
        "unrealised_pnl_complete": open_pnl_complete,
        "metals_realised_scope": next(
            (str((d.get("accounting") or {}).get("realised_scope") or "XAU_ONLY_XAG_SHORT_LEDGER_PENDING")
             for key,d,_view in live_rows if key=="metals"),
            "XAU_ONLY_XAG_SHORT_LEDGER_PENDING"),
        "realised_today_gbp": realised_today,
        "realised_week_gbp": realised_week,
        "realised_month_gbp": realised_month,
        "realised_all_time_gbp": realised_all_time,
        "month_total_gbp": month_total,
        "open_risk_estimate_gbp": open_risk,
        "open_risk_estimate_complete": not bool(risk_scope_warnings),
        "open_risk_estimate_warnings": risk_scope_warnings,
        "nav_high_water_gbp": nav_hwm,
        "drawdown_gbp": drawdown,
        "drawdown_scope": "hub_observed_since_process_start",
    }

    risk_review = []
    for key, data, _view in live_rows:
        risk = safe_float(data.get("risk_per_trade_gbp"))
        source_nav = safe_float(data.get("nav_gbp")) or nav
        pct_nav = (risk / source_nav * 100.0) if risk is not None and source_nav else None
        fixed_pct = safe_float(FIXED_RISK_PCT_OF_NAV.get(key))
        calculated_target = (
            source_nav * fixed_pct / 100.0
            if source_nav is not None and fixed_pct is not None
            else None
        )
        risk_review.append({
            "strategy": key, "label": SOURCES[key]["label"],
            "risk_per_trade_gbp": risk, "nav_gbp": source_nav,
            "risk_pct_nav": pct_nav,
            "fixed_risk_pct_of_nav": fixed_pct,
            "calculated_target_gbp": calculated_target,
            "approval_status": "MANUAL_FIXED_PERCENT",
            "applies_to_existing_positions": False,
            "minimum_position_size_rule": True,
        })

    with _telemetry_lock:
        recent_activity = list(_recent_activity[:12])

    return {
        "app": APP_NAME, "version": APP_VERSION, "generated_at_utc": now_iso(),
        "sources": views, "strategy_lane_notes": STRATEGY_LANE_NOTES,
        "signal_feed": {
            "status": "ALERT" if signal_alerts else "OK", "alerts": signal_alerts,
            "expected_now": signal_expected_now(), "warn_after_seconds": SIGNAL_WARN_AFTER_SECONDS,
            "stale_after_seconds": SIGNAL_STALE_AFTER_SECONDS,
        },
        "portfolio": portfolio_row,
        "attention": {
            "status": "ACTION_REQUIRED" if any(x.get("severity") == "bad" for x in attention) else ("REVIEW" if attention else "OK"),
            "items": attention,
        },
        "recent_activity": recent_activity,
        "risk_review": {
            "review_due_at_utc": _next_month_end_utc(), "approval_mode": "MANUAL_ONLY",
            "existing_positions_never_resized": True, "strategies": risk_review,
        },
    }




@app.get("/health")
def health() -> Dict[str, Any]:
    snap = aggregate_snapshot()
    return {
        "status": "ok",
        "version": APP_VERSION,
        "configured_sources": {k: bool(v["url"]) for k, v in SOURCES.items()},
        "required_source_schema_version": REQUIRED_SOURCE_SCHEMA_VERSION,
        "live_portfolio_strategies": LIVE_PORTFOLIO_STRATEGIES,
        "source_state": {
            k: {
                "ok": v.get("ok"),
                "stale": v.get("stale"),
                "checked_at_utc": v.get("checked_at_utc"),
                "last_good_at_utc": v.get("last_good_at_utc"),
                "reported_build": v.get("reported_build"),
                "required_schema_version": v.get("required_schema_version"),
                "reported_schema_version": v.get("reported_schema_version"),
                "contract_match": v.get("contract_match"),
                "signal": v.get("signal"),
                "error": v.get("error"),
            }
            for k, v in snap["sources"].items()
        },
        "time_utc": now_iso(),
    }


@app.get("/api/aggregate")
def api_aggregate() -> Dict[str, Any]:
    return aggregate_snapshot()


@app.get("/", response_class=HTMLResponse)
@app.get("/dashboard", response_class=HTMLResponse)
def dashboard() -> str:
    return '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Project Exit Plan - Portfolio Hub</title>
<style>
:root{--bg:#0b0f14;--panel:#141a21;--panel2:#0f151c;--border:#29313a;--text:#f4f6f8;--muted:#98a4b1;--green:#5fd99a;--amber:#f0c45b;--red:#ff7b72;--blue:#7db7ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font-family:Arial,Helvetica,sans-serif;padding:12px}.page{max-width:1280px;margin:0 auto}
h1{margin:2px 0 3px;font-size:28px}.sub{color:var(--muted);font-size:11px;margin-bottom:10px}.section-title{font-size:16px;font-weight:800;margin:16px 0 7px}
.grid{display:grid;gap:7px}.headline{grid-template-columns:repeat(4,minmax(0,1fr))}.cards{grid-template-columns:repeat(4,minmax(0,1fr));padding:8px}
.strategy{background:var(--panel);border:1px solid var(--border);border-radius:12px;margin:8px 0;overflow:hidden}.strategy-head{display:flex;justify-content:space-between;gap:8px;align-items:flex-start;padding:10px 11px;border-bottom:1px solid var(--border)}.strategy-title{font-weight:900;font-size:17px}.lane{color:var(--muted);font-size:10px;margin-top:3px}.badges{display:flex;gap:5px;align-items:center;justify-content:flex-end;flex-wrap:wrap}.badge,.pill{font-size:9px;font-weight:800;border:1px solid var(--border);border-radius:999px;padding:3px 6px}.green{color:var(--green)}.amber{color:var(--amber)}.red{color:var(--red)}.muted{color:var(--muted)}
.card{background:var(--panel2);border:1px solid var(--border);border-radius:9px;padding:9px;min-height:72px}.label{color:var(--muted);font-size:9px;text-transform:uppercase;letter-spacing:.05em}.value{font-size:21px;font-weight:900;margin-top:5px}.small{font-size:10px;color:var(--muted);margin-top:4px;line-height:1.35}.top-status{font-size:10px;color:var(--muted);margin:6px 0}
.healthbar,.okbar,.warnbar,.badbar{border-radius:9px;padding:8px 10px;font-size:11px;font-weight:800;margin:7px 0}.healthbar,.okbar{border:1px solid #275e42;background:#0e2118;color:var(--green)}.warnbar{border:1px solid #6d5b28;background:#241d0d;color:var(--amber)}.badbar{border:1px solid #713334;background:#291417;color:var(--red)}
.attention{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:7px}.attention-item{background:var(--panel);border:1px solid var(--border);border-radius:9px;padding:9px;font-size:11px}.attention-item.bad{border-color:#713334}.attention-item.warn{border-color:#6d5b28}
.split{display:grid;grid-template-columns:1.25fr .75fr;gap:8px}.panel{background:var(--panel);border:1px solid var(--border);border-radius:11px;padding:10px}.activity-row,.research-row,.risk-row{display:grid;grid-template-columns:110px 1fr auto;gap:8px;align-items:center;padding:7px 0;border-bottom:1px solid var(--border);font-size:11px}.activity-row:last-child,.research-row:last-child,.risk-row:last-child{border-bottom:0}.time{color:var(--muted);font-size:9px}
details{background:var(--panel);border:1px solid var(--border);border-radius:10px;margin:8px 0}summary{cursor:pointer;padding:10px;font-weight:800;font-size:12px}.body{border-top:1px solid var(--border);padding:10px;color:var(--muted);font-size:11px;line-height:1.5}
@media(max-width:900px){.headline,.cards{grid-template-columns:repeat(2,minmax(0,1fr))}.split{grid-template-columns:1fr}.attention{grid-template-columns:1fr 1fr}}
@media(max-width:560px){body{padding:7px}h1{font-size:23px}.attention{grid-template-columns:1fr}.value{font-size:18px}.strategy-head{display:block}.badges{justify-content:flex-start;margin-top:7px}.activity-row,.research-row,.risk-row{grid-template-columns:78px 1fr}.activity-row>*:last-child,.research-row>*:last-child,.risk-row>*:last-child{grid-column:2}}
</style></head>
<body><div class="page">
<h1>Project Exit Plan - Portfolio Hub</h1>
<div class="sub">v0.6.1 &middot; portfolio cockpit &middot; live-money first &middot; fixed-% manual risk control</div>
<div class="section-title">Portfolio</div><div id="portfolioScope" class="top-status">Loading...</div><div id="headline" class="grid headline"></div><div id="healthBar" class="healthbar">Checking health...</div>
<div class="section-title">Live Strategies</div><div id="strategies"></div>
<div class="section-title">Needs Attention</div><div id="attention"></div>
<div class="section-title">Recent Activity</div><div id="recentActivity" class="panel"></div>
<div class="section-title">Research &amp; Challengers</div><div id="research" class="panel"><div class="small">Loading research status...</div></div>
<div class="section-title">Archive Health</div><div id="archiveHealth" class="panel"><div class="small">Checking archive health...</div></div>
<div class="section-title">Monthly Risk Review / Fixed % Risk</div><div id="riskReview" class="panel"></div>
<details><summary>Accounting detail</summary><div class="body" id="accounting"></div></details>
<details><summary>Exposure detail</summary><div class="body" id="exposure"></div></details>
<details><summary>System Health</summary><div class="body" id="health"></div></details>
<div id="topStatus" class="top-status"></div></div>
<script>
var ORDER=['indices','metals','bco']; var NAMES={indices:'Indices',metals:'Metals',bco:'BCO',portfolio:'Portfolio'};
function num(v){if(v===null||v===undefined||v==='')return null;var n=Number(v);return Number.isFinite(n)?n:null}
function money(v){var n=num(v);if(n===null)return '-';return (n<0?'-':'')+'&pound;'+Math.abs(n).toLocaleString('en-GB',{minimumFractionDigits:2,maximumFractionDigits:2})}
function rr(v){var n=num(v);if(n===null)return '-';return (n>0?'+':'')+n.toFixed(1)+'R'}
function pct(v){var n=num(v);return n===null?'-':n.toFixed(3)+'%'}
function intval(v){var n=num(v);return n===null?'-':String(Math.round(n))}
function cls(v){var n=num(v);return n===null?'':(n>0?'green':n<0?'red':'')}
function when(v){if(!v)return '-';try{return new Date(v).toLocaleString('en-GB',{timeZone:'Europe/London',day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit'})}catch(e){return String(v)}}
function stateBadge(s){if(!s.configured)return '<span class="badge red">NOT CONFIGURED</span>';if(!s.data)return '<span class="badge red">UNAVAILABLE</span>';if(s.contract_match===false)return '<span class="badge red">SCHEMA MISMATCH</span>';if(s.stale)return '<span class="badge amber">STALE</span>';if(s.ok)return '<span class="badge green">HEALTHY</span>';return '<span class="badge amber">LAST GOOD</span>'}
function card(label,val,sub){return '<div class="card"><div class="label">'+label+'</div><div class="value">'+val+'</div><div class="small">'+(sub||'')+'</div></div>'}
function strategyHtml(key,s,notes){
 var d=s.data||{}, b=d.basket||{}, a=d.accounting||{}, em=d.exit_management||{};
 var mode=(d.mode||'unknown').toUpperCase(), status=(d.status||'UNKNOWN').toUpperCase(), dir=(b.direction||'').toUpperCase();
 var bcoPause=key==='bco'?(d.entry_pause||{}):null;
 var pauseVerified=key==='bco'&&bcoPause&&bcoPause.ok===true&&typeof bcoPause.paused==='boolean';
 var entryBadge=key==='bco'?(pauseVerified?(bcoPause.paused?'NEW ENTRIES PAUSED':status+(dir?' / '+dir:'')):'ENTRY PAUSE UNKNOWN'):(status+(dir?' / '+dir:''));
 var lane=(notes||{})[key]||'', isMetals=key==='metals', liveMetals=isMetals&&b.live_positions_status==='BROKER_VERIFIED';
 if(key==='bco'&&pauseVerified&&bcoPause.paused)lane+=' · New live entries blocked; research and existing-position management continue';
 var riskPct=(num(d.risk_per_trade_gbp)!==null&&num(d.nav_gbp))?pct(num(d.risk_per_trade_gbp)/num(d.nav_gbp)*100):'-';
 var next=(em.next_cycle_manager&&em.next_cycle_manager!==em.current_manager)?' / next '+em.next_cycle_manager:'';
 var pnlNote=isMetals?(liveMetals?'Broker-verified LIVE XAU + XAG SHORT':'LIVE Metals broker data unavailable'):rr(b.pnl_r);
 var combinedPeak=isMetals&&b.combined_high_water_status==='OBSERVED_COMBINED_LIVE';
 var peakNote=isMetals?(combinedPeak?'Observed since '+when(b.high_water_tracking_started_at_utc)+' · peaked '+when(b.high_water_at_utc)+' · XAU protection separate':'Combined peak not yet available'):rr(b.high_water_r)+' / '+when(b.high_water_at_utc);
 var giveNote=isMetals?(combinedPeak?'From combined observed peak'+(num(b.giveback_pct)===null?'':' · '+num(b.giveback_pct).toFixed(1)+'%'):'Combined giveback not yet available'):rr(b.giveback_r);
 var countNote=isMetals?(liveMetals?'LIVE XAU '+intval(b.live_xau_open_count)+' · LIVE XAG SHORT '+intval(b.live_xag_short_open_count)+' · Last opened '+when(b.last_trade_opened_at_utc):'LIVE Metals broker count unavailable'):'Last opened '+when(b.last_trade_opened_at_utc);
 return '<div class="strategy"><div class="strategy-head"><div><div class="strategy-title">'+NAMES[key]+'</div><div class="lane">'+lane+
 '</div></div><div class="badges"><span class="badge">'+mode+'</span><span class="badge'+(key==='bco'&&(!pauseVerified||bcoPause.paused)?' amber':'')+'">'+entryBadge+'</span>'+(isMetals&&(num(b.pnl_gbp)===null||b.combined_high_water_status!=='OBSERVED_COMBINED_LIVE'||b.live_xag_short_r_status!=='BROKER_LEDGER_VERIFIED')?'<span class="badge amber">REPORTING INCOMPLETE</span>':stateBadge(s))+'</div></div><div class="grid cards">'+
 card(isMetals?'Broker P&L · LIVE XAU + XAG SHORT':'Open P&L','<span class="'+cls(b.pnl_gbp)+'">'+money(b.pnl_gbp)+'</span>',pnlNote)+
  (isMetals?card('Open basket · R / P&L',
    '<div style="font-size:14px;line-height:1.7;text-align:left">XAU <strong class="'+cls(b.xau_only_pnl_r)+'">'+rr(b.xau_only_pnl_r)+'</strong> · '+money(b.live_xau_open_pnl_gbp)+
    '<br>XAG SHORT <strong class="'+cls(b.live_xag_short_open_r)+'">'+rr(b.live_xag_short_open_r)+'</strong> · '+money(b.live_xag_short_open_pnl_gbp)+'</div>',
    'Live open positions · XAG R uses individual initial GBP risk'+(b.live_xag_short_r_status==='BROKER_LEDGER_VERIFIED'?'':' · XAG R unverified')):'')+
 card('Realised W / M',money(a.realised_week_gbp),'Month '+money(a.realised_month_gbp)+(isMetals?(a.xag_short_broker_net_verified?' · XAU + XAG SHORT net GBP verified':' · XAU-only; XAG ledger pending'):''))+
 card('All-time realised',money(a.realised_all_time_gbp),'Today '+money(a.realised_today_gbp)+(isMetals?(a.xag_short_broker_net_verified?' · XAU + XAG SHORT net GBP verified':' · XAU only'):''))+
 card(isMetals?'High water · LIVE XAU + XAG SHORT':'High water',money(b.high_water_gbp),peakNote)+
 (isMetals?card('XAU high-water R','<span class="'+cls(b.xau_only_high_water_r)+'">'+rr(b.xau_only_high_water_r)+'</span>','Gold only · XAG Short excluded · peak '+when(b.xau_only_high_water_at_utc)):'')+
 card(isMetals?'Giveback · LIVE XAU + XAG SHORT':'Giveback',money(b.giveback_gbp),giveNote)+
 card('Open trades',intval(b.open_trades),countNote)+
 card('Approved risk / trade',money(d.risk_per_trade_gbp),riskPct+' of NAV'+(isMetals?' · XAU base; XAG pilot separate':''))+
 card('Manager',em.current_manager||'-',next+(em.pending_broker_actions?' / '+em.pending_broker_actions+' pending':''))+
 '</div></div>';
}
function renderAttention(att){var box=document.getElementById('attention'),items=(att||{}).items||[];if(!items.length){box.innerHTML='<div class="okbar">&#10003; No action required</div>';return}box.innerHTML='<div class="attention">'+items.map(function(x){return '<div class="attention-item '+(x.severity||'')+'"><strong>'+(NAMES[x.strategy]||x.strategy)+'</strong><div class="'+(x.severity==='bad'?'red':x.severity==='warn'?'amber':'')+'" style="margin-top:4px">'+x.message+'</div></div>'}).join('')+'</div>'}
function renderActivity(items){var box=document.getElementById('recentActivity');if(!items||!items.length){box.innerHTML='<div class="small">No material events captured since this Hub process started.</div>';return}box.innerHTML=items.map(function(x){return '<div class="activity-row"><div class="time">'+when(x.at_utc)+'</div><div><strong>'+(NAMES[x.strategy]||x.label||x.strategy)+'</strong><br>'+x.message+'</div><span class="pill '+(x.tone==='good'?'green':x.tone==='bad'?'red':x.tone==='warn'?'amber':'muted')+'">'+String(x.kind||'event').replaceAll('_',' ')+'</span></div>'}).join('')}
function renderRisk(risk){var rows=(risk||{}).strategies||[],due=when((risk||{}).review_due_at_utc);document.getElementById('riskReview').innerHTML='<div class="small">Agreed fixed percentages · button recalculates from fresh live NAV · NEW trades only · broker minimum position size is used automatically when the calculated size is too small · existing positions are never resized · next formal review due '+due+'</div>'+(rows.length?rows.map(function(r){var lane=r.strategy==='metals'?'XAU LONG live':(r.strategy==='indices'?'NAS100 + US500 live':'BCO live');var fixed=num(r.fixed_risk_pct_of_nav),target=num(r.calculated_target_gbp);return '<div class="risk-row"><strong>'+(r.label||NAMES[r.strategy])+'</strong><div>'+lane+'<div class="small">Fixed risk <strong>'+((fixed===null)?'-':fixed.toFixed(3)+'%')+'</strong> of NAV · Current '+money(r.risk_per_trade_gbp)+' / trade</div><div class="small">NAV '+money(r.nav_gbp)+' · Calculated target now <strong>'+money(target)+'</strong></div><div class="small">If broker minimum size implies more cash risk than the target, the producer keeps the minimum-size execution rule and records the effective risk.</div><div id="risk-result-'+r.strategy+'" class="small"></div></div><button data-strategy="'+r.strategy+'" onclick="applyRisk(this.dataset.strategy,'+(fixed===null?'null':fixed)+')" style="cursor:pointer;background:#10263b;color:#d8ecff;border:1px solid #1f4e73;border-radius:7px;padding:7px 10px;font-weight:800">Apply '+((fixed===null)?'fixed %':fixed.toFixed(3)+'%')+'</button></div>'}).join(''):'<div class="small">No live strategy risk rows available.</div>')}

async function applyRisk(strategy,fixedPct){var box=document.getElementById('risk-result-'+strategy);if(fixedPct===null||!Number.isFinite(Number(fixedPct))){if(box)box.textContent='Fixed risk profile unavailable.';return}var ok=window.confirm('Recalculate '+(NAMES[strategy]||strategy)+' NEW-trade risk from fresh NAV at '+Number(fixedPct).toFixed(3)+'%? Existing positions will not be resized.');if(!ok){if(box)box.textContent='Cancelled.';return}var secret=window.prompt('Enter the control secret for '+(NAMES[strategy]||strategy)+' (WEBHOOK_SECRET; BCO also accepts ADMIN_SECRET)');if(!secret){if(box)box.textContent='Cancelled: no control secret entered.';return}if(box)box.textContent='Reading fresh NAV and applying fixed percentage...';try{var resp=await fetch('/api/risk-control/'+encodeURIComponent(strategy),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirm:'APPLY_FIXED_RISK_PCT',control_secret:secret})});var data=await resp.json();if(!resp.ok||data.status!=='ok')throw new Error(data.detail||data.error||('HTTP '+resp.status));var minText='';var sp=data.sizing_preview||{};if(sp.used_minimum_trade_size||sp.minimum_units_used)minText=' · broker minimum size in use';if(sp.effective_risk_gbp!==undefined&&sp.effective_risk_gbp!==null)minText+=' · effective preview '+money(sp.effective_risk_gbp);if(box)box.innerHTML='<span class="green">Applied '+Number(data.fixed_risk_pct_of_nav||fixedPct).toFixed(3)+'% of NAV '+money(data.nav_gbp)+' → target '+money(data.current_risk_per_trade_gbp)+' / new trade'+minText+'.</span>';window.setTimeout(load,2500)}catch(e){if(box)box.innerHTML='<span class="red">Risk update failed: '+String(e.message||e)+'</span>'}}
async function loadResearch(){try{var r=await fetch('/api/research-summary',{cache:'no-store'}),x=await r.json(),rows=x.sources||{};document.getElementById('research').innerHTML=ORDER.map(function(k){var d=rows[k]||{},main=d.main_challenger||{},sample=(main.sample!==null&&main.sample!==undefined)?' / sample '+main.sample:'';return '<div class="research-row"><strong>'+NAMES[k]+'</strong><div>Current '+(d.current_manager||'-')+' / Main challenger '+(main.label||'collecting')+sample+'<div class="small">'+(main.status||d.status||'research-only')+(main.updated_at_utc?' / last '+when(main.updated_at_utc):'')+'</div></div><span class="pill '+(d.ok?'green':'amber')+'">'+(d.ok?'COLLECTING':'DEGRADED')+'</span></div>'}).join('')}catch(e){document.getElementById('research').innerHTML='<div class="small">Research summary unavailable; producer research collection is independent of this dashboard.</div>'}}
async function load(){try{var res=await fetch('/api/aggregate',{cache:'no-store'}),x=await res.json(),p=x.portfolio||{},scope=(p.scope||[]).map(function(k){return NAMES[k]||k}).join(' + ');document.getElementById('portfolioScope').innerHTML='LIVE scope: <strong>'+(scope||'none')+'</strong> / open risk '+money(p.open_risk_estimate_gbp)+' / refreshed '+when(x.generated_at_utc);document.getElementById('headline').innerHTML=[card('Portfolio NAV',money(p.nav_gbp),'Freshest '+(NAMES[p.nav_source]||p.nav_source||'source')),card('Open P&L','<span class="'+cls(p.unrealised_pnl_gbp)+'">'+money(p.unrealised_pnl_gbp)+'</span>',p.unrealised_pnl_complete?'All live open positions, including XAG SHORT':'Incomplete broker snapshots — not a total'),card('Today realised','<span class="'+cls(p.realised_today_gbp)+'">'+money(p.realised_today_gbp)+'</span>',(p.metals_realised_scope==='XAU_LEGACY_PLUS_XAG_SHORT_NET_BROKER_VERIFIED'?'Known realised · XAU + XAG SHORT net GBP verified':'Known realised · XAG SHORT ledger pending')),card('Week realised','<span class="'+cls(p.realised_week_gbp)+'">'+money(p.realised_week_gbp)+'</span>','Live strategies only'),card('Month total','<span class="'+cls(p.month_total_gbp)+'">'+money(p.month_total_gbp)+'</span>','Realised '+money(p.realised_month_gbp)+' + open '+money(p.unrealised_pnl_gbp)),card('All-time realised','<span class="'+cls(p.realised_all_time_gbp)+'">'+money(p.realised_all_time_gbp)+'</span>',(p.metals_realised_scope==='XAU_LEGACY_PLUS_XAG_SHORT_NET_BROKER_VERIFIED'?'Known realised · XAU + XAG SHORT net GBP verified':'Known realised · XAG SHORT ledger pending')),card('Observed drawdown',money(p.drawdown_gbp),'NAV HWM '+money(p.nav_high_water_gbp)+' / since Hub process start'),card('Open risk estimate',money(p.open_risk_estimate_gbp),p.open_risk_estimate_complete?'Open trades x approved risk':'Partial estimate · XAG SHORT pilot risk excluded')].join('');document.getElementById('strategies').innerHTML=ORDER.map(function(k){return strategyHtml(k,x.sources[k]||{},x.strategy_lane_notes||{})}).join('');renderAttention(x.attention);renderActivity(x.recent_activity);renderRisk(x.risk_review);var att=(x.attention||{}).items||[];var hb=document.getElementById('healthBar');hb.className=att.some(function(a){return a.severity==='bad'})?'badbar':att.length?'warnbar':'healthbar';hb.innerHTML=att.length?(att.length+' item(s) need review - expand System Health for detail'):'&#10003; All systems healthy - signals current - no pending actions';document.getElementById('accounting').innerHTML=ORDER.map(function(k){var a=((x.sources[k]||{}).data||{}).accounting||{};return '<strong>'+NAMES[k]+'</strong> - Today '+money(a.realised_today_gbp)+' / Week '+money(a.realised_week_gbp)+' / Month '+money(a.realised_month_gbp)+' / All time '+money(a.realised_all_time_gbp)+(k==='metals'?(a.xag_short_broker_net_verified?' (XAU aggregate + broker-verified XAG Short net cash)':' (XAU only; XAG Short ledger pending)'):'')}).join('<br>');document.getElementById('exposure').innerHTML=ORDER.map(function(k){var d=((x.sources[k]||{}).data||{}),b=d.basket||{};return '<strong>'+NAMES[k]+'</strong> - '+intval(b.open_trades)+' open'+(k==='metals'?' (XAU '+intval(b.live_xau_open_count)+' + XAG SHORT '+intval(b.live_xag_short_open_count)+')':'')+' / risk '+money(d.risk_per_trade_gbp)+(k==='metals'?' (XAU base only)':'')+' / basket '+money(b.pnl_gbp)+' / HWM '+money(b.high_water_gbp)+(k==='metals'?' (combined XAU + XAG SHORT observed)':'')+' / giveback '+money(b.giveback_gbp)+(k==='metals'?' (combined XAU + XAG SHORT observed)':'')}).join('<br>');document.getElementById('health').innerHTML=ORDER.map(function(k){var s=x.sources[k]||{},d=s.data||{},h=d.health||{},sig=s.signal||{},err=s.error?(' / '+s.error):'';return '<strong>'+NAMES[k]+'</strong> - service '+(s.ok&&!s.stale&&s.contract_match!==false?'OK':s.contract_match===false?'SCHEMA MISMATCH':s.stale?'STALE':'DEGRADED')+' / broker '+(h.broker_ok===false?'FAIL':'OK')+' / DB '+(h.database_ok===false?'FAIL':'OK')+' / worker '+(h.worker_ok===false?'FAIL':'OK')+' / signal '+(sig.status||'UNKNOWN')+' / build '+(s.reported_build||'-')+' / schema '+(s.reported_schema_version??'-')+'/'+(s.required_schema_version??'-')+' / last good '+when(s.last_good_at_utc)+err}).join('<br>');document.getElementById('topStatus').textContent='Portfolio Hub v'+(x.version||'0.6.1')+' / last refresh '+when(x.generated_at_utc)+' / auto-refresh 20s'}catch(e){document.getElementById('topStatus').textContent='Portfolio Hub API unavailable: '+e}}

load();loadResearch();setInterval(load,20000);setInterval(loadResearch,60000);
async function loadArchiveHealth(){var el=document.getElementById('archiveHealth');if(!el)return;try{var resp=await fetch('/api/archive-health',{cache:'no-store',signal:AbortSignal.timeout(20000)});if(!resp.ok)throw Error('unavailable');var x=await resp.json();el.replaceChildren();var label=document.createElement('strong');label.textContent='Archive '+(x.status||'UNAVAILABLE');label.className=x.status==='HEALTHY'?'green':'amber';el.appendChild(label);['indices','metals'].forEach(function(k){var d=(x.assets||{})[k]||{};var row=document.createElement('div');row.className='research-row';var name=document.createElement('strong');name.textContent=k==='indices'?'Indices':'Metals';row.appendChild(name);var detail=document.createElement('div');detail.textContent=(d.backup_ok?'Verified backup':'Backup unverified')+(d.archive_bytes!=null?' · '+(d.archive_bytes/1000000).toFixed(1)+' MB':'')+(d.backup_verified_utc?' · '+when(d.backup_verified_utc):'');var sub=document.createElement('div');sub.className='small';sub.textContent=(d.restore_ok?'Restore verified':'Restore pending or stale')+(d.restored_rows!=null?' · '+Number(d.restored_rows).toLocaleString('en-GB')+' rows':'')+(d.restore_verified_utc?' · '+when(d.restore_verified_utc):'');detail.appendChild(sub);row.appendChild(detail);var badge=document.createElement('span');badge.className='pill '+(d.backup_ok&&d.restore_ok?'green':'amber');badge.textContent=d.backup_ok&&d.restore_ok?'OK':'REVIEW';row.appendChild(badge);el.appendChild(row)});var footer=document.createElement('div');footer.className='small';footer.textContent='Nightly backup · monthly restore rehearsal · full snapshot retention '+(x.retention_mode==='PLAN_ONLY'?'review only (no deletion)':'not yet verified');el.appendChild(footer)}catch(e){el.textContent='Archive health unavailable — no verified status.';}}
loadArchiveHealth();setInterval(loadArchiveHealth,300000);

</script>
</body></html>'''

