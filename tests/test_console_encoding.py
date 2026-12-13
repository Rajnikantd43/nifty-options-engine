"""Console hardening (11 Nov 2026): a rupee sign printed to a cp1252 stream must never crash."""
import io
import subprocess
import sys
from pathlib import Path

from app.utils.console import harden_console

ROOT = Path(__file__).resolve().parents[1]


def test_cp1252_stream_crashes_without_hardening_and_not_with_it(monkeypatch):
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", stream)
    try:
        print("NIFTY 25250 PE ₹4,399")
        raise AssertionError("cp1252 unexpectedly encoded the rupee sign")
    except UnicodeEncodeError:
        pass                                                    # the 11 Nov watcher crash
    harden_console(line_buffering=True)
    print("NIFTY 25250 PE ₹4,399")
    sys.stdout.flush()
    assert "₹".encode("utf-8") in raw.getvalue()
    assert sys.stdout.line_buffering is True


def test_hardening_never_raises_on_streams_without_reconfigure(monkeypatch):
    class Plain:
        def write(self, text):
            return len(text)
    monkeypatch.setattr(sys, "stdout", Plain())
    monkeypatch.setattr(sys, "stderr", Plain())
    harden_console()                                            # no exception


def test_watcher_and_engine_entry_points_harden_the_console():
    for rel in ("scripts/early_alerts.py", "main.py"):
        assert "harden_console(" in (ROOT / rel).read_text(encoding="utf-8"), rel


def test_launchers_force_utf8_output():
    assert "PYTHONIOENCODING" in (ROOT / "scripts/scheduled_session.py").read_text(encoding="utf-8")
    assert "PYTHONIOENCODING" in (ROOT / "scripts/start_background.ps1").read_text(encoding="utf-8")


def test_redirected_child_prints_rupee_with_the_launcher_environment(tmp_path):
    """End to end: a child process with stdout redirected to a file (as pythonw services are)."""
    out = tmp_path / "out.log"
    import os
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    with out.open("wb") as handle:
        rc = subprocess.run([sys.executable, "-c", "print('\\u20b94,399')"], stdout=handle,
                            stderr=subprocess.STDOUT, env=env).returncode
    assert rc == 0 and "₹" in out.read_bytes().decode("utf-8")
