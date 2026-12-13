"""READ-ONLY: account funds and ATM CALL/PUT affordability for the expiry the engine uses.

    .\.venv\Scripts\python.exe scripts\check_affordability.py

Makes three read-only requests (contracts, option chain, funds). Places no order.
The balance is printed to this terminal only; it is never logged or saved.
"""

import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    logging.disable(logging.CRITICAL)                 # nothing about the account reaches log files
    from app.broker.upstox import BrokerError, UpstoxClient
    from app.config.settings import load_settings
    from app.options.contracts import ContractRegistry
    from app.options.option_chain import OptionChainService
    from app.reports.affordability import compute

    settings = load_settings()
    client = UpstoxClient(settings)
    try:
        registry = ContractRegistry(settings, client)
        expiry = registry.refresh()
        if len(sys.argv) > 2 and sys.argv[1] == "--expiry":
            if sys.argv[2] not in registry.all_expiries:
                print(f"{sys.argv[2]} is not a listed expiry: {registry.all_expiries[:6]}", file=sys.stderr)
                return 2
            expiry = sys.argv[2]
        chain = OptionChainService(settings, client).fetch(expiry)
        funds = client.funds()
    except BrokerError as error:
        print(f"Could not read from Upstox: {error}", file=sys.stderr)
        return 1
    finally:
        client.session.close()
    available = funds.get("available_margin")
    available = float(available) if isinstance(available, (int, float)) else None
    lot = registry_lot = settings.risk.lot_size
    info, sides = compute(chain, available, settings.risk.max_risk_per_trade_percent, registry_lot)
    print("READ-ONLY AFFORDABILITY (information only - no order placed or approved)")
    print(f"Expiry priced: {expiry}  (the engine skips a same-day expiry: MIN_DAYS_TO_EXPIRY="
          f"{settings.instruments.min_days_to_expiry}; run with --expiry YYYY-MM-DD to choose)")
    print(f"All listed expiries: {', '.join(registry.all_expiries[:4])} ...")
    if info is None:
        print("No usable chain/spot.")
        return 1
    print(f"Spot {info['spot']}  ATM strike {info['atm_strike']}  lot {lot}")
    print(f"Available funds (equity segment): Rs {available:,.2f}" if available is not None
          else "Available funds: unavailable")
    print(f"Used margin: Rs {funds.get('used_margin')}")
    print(f"Per-trade risk budget: {info['risk_percent']}% of available = Rs {info['risk_budget']:,.2f}"
          f"   (paper engine currently assumes PAPER_CAPITAL Rs {settings.risk.paper_capital:,.0f})")
    for s in sides:
        print(f"\n{s.side} {s.strike:.0f}  ask {s.ask}  ltp {s.ltp}  -> cost per lot Rs {s.cost_per_lot}")
        print(f"   lots funds can pay for: {s.lots_by_funds}")
        print(f"   lots within risk budget if premium goes to zero: {s.lots_by_risk_full_premium}")
        print(f"   lots within risk budget with a ~{int(info['stop_fraction']*100)}% premium stop: {s.lots_by_risk_with_stop}")
        print(f"   binding limit: {s.binding_lots} lot(s)   [{s.note}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
