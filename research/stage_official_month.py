"""Stage official NIFTY / India VIX 5m bars for whole months (post-session job).

Staging only: each download is written as a new immutable, hashed file under
history/staging/index (research.download_history.stage_index). Canonical history
files are never created, extended or replaced here.

Why not `download_history --only index --from <month>` (21 Oct 2026):
* the broker's historical endpoint does not include the current session yet, so a
  day's bars arrive with the next session's download; and
* download_history skips a completed month whose file exists, so the last session of
  a month would never be staged. This job stages the previous month too during the
  first week of a new month.

    python -m research.stage_official_month --month 2026-10 [--month 2026-11]

Exit codes: 0 staged, 2 token rejected (renew with `python main.py login`).
Two read-only candle requests per month.
"""

import argparse
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.broker.upstox import BrokerAuthError, UpstoxClient  # noqa: E402
from app.config.settings import load_settings  # noqa: E402
from research.download_history import NIFTY, PACE_SECONDS, stage_index  # noqa: E402


def months_to_stage(today: date, lookback_days: int = 7) -> list[str]:
    """The current month, plus the previous one while its last sessions may be unstaged."""
    return sorted({today.strftime("%Y-%m"), (today - timedelta(days=lookback_days)).strftime("%Y-%m")})


def stage_month(client, month: str, vix_key: str, today: date) -> list[str]:
    first = date.fromisoformat(month + "-01")
    following = date(first.year + first.month // 12, first.month % 12 + 1, 1)
    last = min(following - timedelta(days=1), today)
    out = []
    for key, name in ((NIFTY, "NIFTY"), (vix_key, "VIX")):
        rows = client.historical_candles(key, "minutes", 5, last, first)
        time.sleep(PACE_SECONDS)
        rows = sorted((r[0], r[1], r[2], r[3], r[4]) for r in rows)
        path = stage_index(name, month, rows, datetime.now(timezone.utc))
        out.append(f"{name} {month}: {len(rows)} bars staged {path.name}")
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--month", action="append", required=True)
    args = parser.parse_args(argv)
    settings = load_settings()
    client = UpstoxClient(settings)
    try:
        for month in args.month:
            for line in stage_month(client, month, settings.instruments.vix_key, date.today()):
                print(line)
    except BrokerAuthError:
        print("Upstox token rejected; run `python main.py login`. Nothing staged.")
        return 2
    finally:
        client.session.close()
    print("canonical history files unchanged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
