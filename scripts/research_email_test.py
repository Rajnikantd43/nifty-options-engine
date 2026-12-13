"""One research-only test email through the app's EmailNotifier.

No outbox, queue, desk state or engine state is read or written. The SMTP settings
and recipient come from .env via load_settings(); nothing here prints a credential.

    python scripts/research_email_test.py            # show recipient, send nothing
    python scripts/research_email_test.py --send     # send one TEST email
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.alerts.email import EmailNotifier  # noqa: E402
from app.config.settings import load_settings  # noqa: E402

SUBJECT = "TEST - RESEARCH ONLY - NOT EXECUTED | NIFTY research sender check"
BODY = (
    "TEST - RESEARCH ONLY - NOT EXECUTED\n\n"
    "Connectivity test of the research sender. This is not a trade alert, not an order,\n"
    "and not a paper-desk report. No alert queue or engine state was touched.\n"
)


def main(argv: list[str]) -> int:
    alerts = load_settings().alerts
    notifier = EmailNotifier(alerts)
    if argv[:1] == ["--report"]:
        # --report "<subject>" <body_file>: one research cycle email, research only.
        subject, body = argv[1], Path(argv[2]).read_text(encoding="utf-8")
        result = notifier.send(subject, body + "\n\nRESEARCH SIGNAL - NOT EXECUTED. No order was placed.\n")
        print(f"{result.status} attempts={result.attempts} channel={result.channel}")
        return 0 if result.delivered else 1
    if "--send" not in argv:
        print(f"configured={notifier.configured()} to={', '.join(alerts.email_to)}")
        return 0 if notifier.configured() else 1
    result = notifier.send(SUBJECT, BODY)
    print(f"{result.status} attempts={result.attempts} channel={result.channel}")
    return 0 if result.delivered else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
