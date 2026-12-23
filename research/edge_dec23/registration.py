"""Hash of the registered part of docs/EDGE_RESEARCH_DEC23.md (everything above the marker)."""

import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs" / "EDGE_RESEARCH_DEC23.md"
LOG = Path(__file__).with_name("REGISTRATION.txt")
MARKER = "<!-- RESULTS BELOW THIS LINE -->"


def registered_hash(path=DOC):
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    head, found, _ = text.partition(MARKER)
    if not found:
        raise ValueError("results marker missing")
    return hashlib.sha256(head.encode()).hexdigest()


def check():
    """Refuse to run if the registration was edited after it was logged."""
    if registered_hash() not in LOG.read_text(encoding="utf-8"):
        raise SystemExit("REGISTRATION CHANGED: the document no longer matches REGISTRATION.txt")
