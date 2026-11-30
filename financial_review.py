import json


def _sum_present(values):
    # The financial review is a whole-portfolio scorecard. Do not pass off a
    # partial sum as a complete one when one live strategy is unverified.
    values=list(values)
    return sum(values) if values and all(v is not None for v in values) else None


def financial_review_payload(snapshot):
    sources = snapshot.get('sources') or {}
    portfolio = snapshot.get('portfolio') or {}
    out = {'generated_at_utc': snapshot.get('generated_at_utc'), 'strategies': {}}
    for key in ('indices', 'metals', 'bco'):
        data = ((sources.get(key) or {}).get('data') or {})
        accounting = data.get('accounting') or {}
        basket = data.get('basket') or {}
        out['strategies'][key] = {
            'mode': data.get('mode'),
            'nav_gbp': data.get('nav_gbp'),
            'realised_week_gbp': accounting.get('realised_week_gbp'),
            'realised_month_gbp': accounting.get('realised_month_gbp'),
            'realised_all_time_gbp': accounting.get('realised_all_time_gbp'),
            'unrealised_gbp': basket.get('pnl_gbp'),
            'basket_r': basket.get('pnl_r'),
            'open_trades': basket.get('open_trades'),
        }
    # Explicitly expose the three approved live Metals lanes. Missing producer
    # accounting must remain unknown, never silently become a zero P&L.
    metals_data = ((sources.get('metals') or {}).get('data') or {})
    metals_accounting = metals_data.get('accounting') or {}
    lane_accounting = metals_accounting.get('live_lane_accounting') or {}
    lane_source = (
        lane_accounting if isinstance(lane_accounting.get('live_lanes'), dict)
        else metals_accounting
    )
    producer_lanes = (lane_source.get('live_lanes') or lane_source.get('lanes') or {})
    producer_verified = (
        lane_source.get('reconciled') is True and
        lane_source.get('coverage_verified') is True
    )
    xag_short_net_gbp_verified = (
        lane_source.get('xag_short_net_gbp_verified') is True or
        metals_accounting.get('xag_short_net_gbp_verified') is True
    )
    lane_aliases = {
        'xau_long': ('xau_long', 'XAU_LONG', 'XAUUSD_LONG'),
        'xau_short': ('xau_short', 'XAU_SHORT', 'XAUUSD_SHORT'),
        'xag_short': ('xag_short', 'XAG_SHORT', 'XAGUSD_SHORT'),
    }
    out['metals_live_lanes'] = {}
    for lane, aliases in lane_aliases.items():
        record = next((producer_lanes[a] for a in aliases
                       if isinstance(producer_lanes, dict) and isinstance(producer_lanes.get(a), dict)), None)
        fields = ('realised_week_gbp', 'realised_month_gbp',
                  'realised_all_time_gbp', 'unrealised_gbp', 'open_trades')
        values = {k: None for k in fields}
        status = 'awaiting_reconciliation'
        if producer_verified and record is not None:
            values = {k: record.get(k) for k in fields}
            if all(values[k] is not None for k in fields):
                status = 'available'
        elif (
            lane == 'xag_short' and
            xag_short_net_gbp_verified and
            isinstance(record, dict) and
            record.get('reporting_status') == 'broker_verified_realised_only' and
            all(record.get(k) is not None for k in
                ('realised_week_gbp', 'realised_month_gbp', 'realised_all_time_gbp'))
        ):
            for field in ('realised_week_gbp', 'realised_month_gbp',
                          'realised_all_time_gbp'):
                values[field] = record[field]
            # Open P&L and count come from a separate current OANDA-position
            # proof. Do not infer either from the realised-cash audit.
            metals_basket = ((metals_data.get('basket') or {})
                             if isinstance(metals_data.get('basket'), dict) else {})
            if (
                metals_basket.get('live_positions_status') == 'BROKER_VERIFIED' and
                metals_basket.get('live_xag_short_open_count') is not None and
                metals_basket.get('live_xag_short_open_pnl_gbp') is not None
            ):
                values['open_trades'] = metals_basket['live_xag_short_open_count']
                values['unrealised_gbp'] = metals_basket['live_xag_short_open_pnl_gbp']
                status = 'available'
            else:
                status = 'broker_verified_realised_only'
        out['metals_live_lanes'][lane] = {
            'reporting_status': status,
            **values,
        }
    # Legacy Metals summary can be XAU-only. Never compare it with a
    # three-lane total or claim reconciliation from mismatched scopes.
    # Reconciliation is asserted by the broker-verified producer contract.
    out['metals_lane_reconciled'] = (
        producer_verified and
        all(v['reporting_status'] == 'available'
            for v in out['metals_live_lanes'].values())
    )
    # Use the same live scope as the aggregate snapshot and still require the
    # producer itself to report mode=live before it contributes to totals.
    configured_scope = tuple(portfolio.get('scope') or ('indices', 'metals', 'bco'))
    live = tuple(
        k for k in configured_scope
        if k in out['strategies'] and str(out['strategies'][k].get('mode') or '').lower() == 'live'
    )
    out['live_scope'] = list(live)
    complete_live_scope = len(live) == len(configured_scope)
    def complete_sum(field):
        return (_sum_present([out['strategies'][k][field] for k in live])
                if complete_live_scope else None)
    out['overall_balance_gbp'] = portfolio.get('nav_gbp')
    out['portfolio_nav_high_water_gbp'] = portfolio.get('nav_high_water_gbp')
    out['portfolio_drawdown_gbp'] = portfolio.get('drawdown_gbp')
    out['open_risk_estimate_gbp'] = portfolio.get('open_risk_estimate_gbp')
    out['balance_source'] = portfolio.get('nav_source')
    out['balance_source_spread_gbp'] = portfolio.get('nav_spread_gbp')
    out['balance_source_disagreement'] = portfolio.get('nav_disagreement')
    out['combined_live_realised_today_gbp'] = portfolio.get('realised_today_gbp')
    out['combined_live_realised_week_gbp'] = complete_sum('realised_week_gbp')
    out['combined_live_realised_month_gbp'] = complete_sum('realised_month_gbp')
    out['combined_live_month_total_gbp'] = portfolio.get('month_total_gbp')
    out['combined_live_realised_all_time_gbp'] = complete_sum('realised_all_time_gbp')
    out['combined_live_unrealised_gbp'] = complete_sum('unrealised_gbp')
    return out


def financial_review_line(snapshot):
    return 'PEP_FINANCIAL_REVIEW ' + json.dumps(financial_review_payload(snapshot), separators=(',', ':'), default=str)
