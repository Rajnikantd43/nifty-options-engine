"""Read-only GIFT quote/candle check. No AI calls, emails or orders."""
import argparse
from datetime import date
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config.settings import load_settings
from app.market_data.gift_nifty import GiftNiftyService
from app.utils.runtime_status import write_status
from app.utils.time_utils import now_ist


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reference-day", type=date.fromisoformat,
                        help="Verified previous Indian session YYYY-MM-DD; omit to test without baseline")
    args = parser.parse_args()
    settings = load_settings()
    service = GiftNiftyService(settings)
    try:
        service.set_reference_day(args.reference_day)
        service.refresh()
        result = service.snapshot(now_ist())
        path = settings.storage.data_path() / "api_checks" / "gift_nifty_integration.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        write_status(path, result)
        print(json.dumps(result, indent=2))
        return 0 if result["status"] == "AVAILABLE" else 1
    finally:
        service.close()


if __name__ == "__main__":
    raise SystemExit(main())
