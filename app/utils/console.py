"""Console output that can never crash a headless process (11 Nov 2026).

Headless services and the engine run under pythonw with stdout/stderr redirected to files. On
Windows such streams default to the locale code page (cp1252), which cannot encode characters like
the rupee sign. A print of data-derived text (a news headline, an AI reason) then raised
UnicodeEncodeError and killed the alert watcher on 11 Nov. Re-encoding the streams as UTF-8 with
errors="replace" means an unprintable character is replaced, never fatal.
"""
import sys


def harden_console(line_buffering=None):
    """Reconfigure stdout and stderr to UTF-8 with errors replaced. Never raises."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        options = {"encoding": "utf-8", "errors": "replace"}
        if line_buffering is not None and stream is sys.stdout:
            options["line_buffering"] = line_buffering
        try:
            reconfigure(**options)
        except (AttributeError, OSError, ValueError):
            pass
