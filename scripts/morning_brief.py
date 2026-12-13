"""Build the 09:00 morning brief, save it, and email it.

    python scripts/morning_brief.py              build + print only (no email)
    python scripts/morning_brief.py --send       build, save, email (what the scheduled task runs)
    python scripts/morning_brief.py --day 2026-10-14 --print

Report only: reads stored files, makes no market-data request, never trades.
Saves data/<day>/morning_brief.txt and .json; the registered cohort ledger is
data/research/morning_brief/ledger_lean_v2.csv (one write-once row per day, no outcomes).
Weekends are skipped. Exchange holidays are not known offline; on one, the brief says
what it found and the ledger records nothing scorable.
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.alerts.email import EmailNotifier  # noqa: E402
from app.config.settings import load_settings  # noqa: E402
from app.reports import morning_brief as mb  # noqa: E402
from app.utils.time_utils import now_ist  # noqa: E402


def intel_dir():
    config = json.loads((ROOT / "intel" / "intel_config_news.json").read_text(encoding="utf-8"))
    return Path(config["data_dir"])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", default=None)
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--print", dest="show", action="store_true")
    parser.add_argument("--test", action="store_true",
                        help="email with a [TEST] subject; writes no ledger row and no saved brief")
    args = parser.parse_args(argv)
    now = now_ist()
    today = date.fromisoformat(args.day) if args.day else now.date()
    if today.weekday() >= 5 and not args.day:
        print("Weekend: no brief.")
        return 0
    settings = load_settings()
    data_dir = settings.storage.data_path()
    # Registered lean-v2.1 cohort (CM06): write-once rows, no outcomes. The lean-v1
    # ledger.csv (14-20 Oct, exposed) is frozen and no longer read or written here.
    ledger = settings.storage.research_path() / "morning_brief" / mb.COHORT_LEDGER
    brief = mb.build(data_dir, intel_dir(), today, now, ledger)
    subject, body = mb.render(brief)
    if args.test:
        subject = "[TEST] " + subject
        body = (f"TEST SEND at {now:%H:%M} IST - not the official 09:00 brief; nothing was recorded.\n\n" + body)
        result = EmailNotifier(settings.alerts).send(subject, body)
        print(f"test email {result.status} (attempts {result.attempts}{', ' + result.error if result.error else ''})")
        return 0 if result.delivered else 1
    if args.show or not args.send:
        print(subject)
        print(body)
    if not args.send:
        return 0
    out = data_dir / today.isoformat()
    out.mkdir(parents=True, exist_ok=True)
    (out / "morning_brief.txt").write_text(subject + "\n\n" + body, encoding="utf-8")
    (out / "morning_brief.json").write_text(json.dumps(brief, indent=1, default=str), encoding="utf-8")
    if brief["status"] == "OK":
        mb.record_lean(ledger, today, now, brief["session"], brief["lean"], brief["news"], brief.get("health"))
    result = EmailNotifier(settings.alerts).send(subject, body)
    print(f"email {result.status} (attempts {result.attempts}{', ' + result.error if result.error else ''})")
    return 0 if result.delivered else 1


if __name__ == "__main__":
    raise SystemExit(main())
