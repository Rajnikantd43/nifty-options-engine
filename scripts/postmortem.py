"""Daily postmortem (report-only). Refuses to run before the session's final shutdown.

    .\.venv\Scripts\python.exe scripts\postmortem.py                 today
    .\.venv\Scripts\python.exe scripts\postmortem.py --day 2026-10-12
    .\.venv\Scripts\python.exe scripts\postmortem.py --weekly        cause counts over 7 reports
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main(argv=None):
    from app.config.settings import load_settings
    from app.reports import postmortem
    from app.utils.time_utils import now_ist

    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=date.fromisoformat)
    parser.add_argument("--weekly", action="store_true")
    args = parser.parse_args(argv)
    data_dir = load_settings().storage.data_path()
    now = now_ist()
    if args.weekly:
        print(json.dumps(postmortem.weekly(data_dir), indent=1))
        return 0
    try:
        path, report = postmortem.write(data_dir, args.day or now.date(), now)
    except postmortem.NotFinal as error:
        print(f"Not run: {error}. Re-run after the session shuts down (about 15:40).", file=sys.stderr)
        return 3
    print(f"Postmortem written: {path}")
    print(f"Engine trades: {len(report['trades'])}, net {report['engine_net']}; causes: {report['cause_counts']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
