"""Email a CLAUDE PAPER market report through the app's own EmailNotifier.

SMTP settings and the recipient come from .env via load_settings(); nothing here
reads or prints a credential. Paper analysis only: no broker or order code is imported.

    python scripts/send_claude_report.py "<subject>" <body_file> [--image <chart.png>]
    python scripts/send_claude_report.py --check      # show recipient, send nothing
"""

import sys
import json
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.alerts.email import EmailNotifier  # noqa: E402
from app.config.settings import load_settings  # noqa: E402
from scripts.claude_desk_state import audit as audit_desk  # noqa: E402


def checked_body(body_file, subject=""):
    """Refuse unsafe desk status; attach machine-readable state to every report.

    The date comes from the documented data/YYYY-MM-DD body directory. This
    cannot validate arbitrary prose or replace the external agent's own review.
    """
    day = date.fromisoformat(body_file.parent.name).isoformat()
    status = audit_desk(day)
    if (status['state'] in ('INVALID', 'EXIT_REVIEW_REQUIRED')
            or status['data_status'] != 'AVAILABLE'):
        raise ValueError('desk reconciliation/data check failed: ' + status['state'] + '/' + status['data_status'])
    action = subject.rsplit('|', 1)[-1].strip().upper().split(' ', 1)[0]
    if ((action in ('HOLD', 'ENTRY') and status['state'] == 'FLAT')
            or (action == 'EXIT' and status['state'] == 'OPEN')):
        raise ValueError('report action disagrees with persisted desk position')
    return (body_file.read_text(encoding='utf-8') + '\n\nDESK STATE CHECK (local ledger and closed bars):\n'
            + json.dumps(status, ensure_ascii=True) + '\nBar evidence is not an option fill or execution confirmation.')


def main(argv: list[str]) -> int:
    alerts = load_settings().alerts
    notifier = EmailNotifier(alerts)
    if argv[:1] == ["--check"]:
        print(f"configured={notifier.configured()} to={', '.join(alerts.email_to)}")
        return 0 if notifier.configured() else 1
    image = None
    if "--image" in argv:
        at = argv.index("--image")
        image = Path(argv[at + 1])
        argv = argv[:at] + argv[at + 2:]
    subject, body_file = argv[0], Path(argv[1])
    try:
        body = checked_body(body_file, subject)
    except (ValueError, OSError) as error:
        print('NOT SENT: ' + (str(error) if isinstance(error, ValueError) else type(error).__name__))
        return 2
    attachments = [(image.name, image.read_bytes(), "image", "png")] if image else []
    result = notifier.send(subject, body, attachments)
    print(f"{result.status} attempts={result.attempts}")
    return 0 if result.delivered else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
