"""Read-only preservation checks for the Oct22 independent audit. No scoring."""
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data/research/post_recovery_audit_2026-10-22"


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def capture(label):
    prior = json.loads((ROOT / "data/research/oct21_incident_remediation/protected-before.json").read_text())["files"]
    manifest = json.loads((ROOT / "data/research/vx1_forward/manifest.json").read_text())
    paths = {Path(p) for p in prior}
    paths.update(p for p in (ROOT / "app").rglob("*.py"))
    paths.update(p for p in (ROOT / "intel").rglob("*.py"))
    paths.update(p for p in (ROOT / "scripts").glob("*.*") if p.suffix in (".py", ".ps1"))
    paths.update([ROOT / ".env", ROOT / "data/research/vx1_forward/manifest.json",
                  ROOT / "data/research/oct21_incident_remediation/failure-drill.json"])
    hashes = {str(p): sha(p) if p.is_file() else None for p in sorted(paths)}
    OUT.mkdir(parents=True, exist_ok=True)
    dest = OUT / f"protected-{label}.json"
    if label == "before" and dest.exists():
        raise RuntimeError("Preserve original audit baseline")
    dest.write_text(json.dumps({"files": hashes}, indent=1))
    result = {"files": len(hashes), "vx1_dependencies": len(manifest["body"]["dependencies"]),
              "vx1_matches": all(sha(ROOT / p) == h for p, h in manifest["body"]["dependencies"].items()),
              "changed_since_oct21_baseline": [p for p, h in prior.items() if hashes.get(p) != h]}
    if label != "before":
        before = json.loads((OUT / "protected-before.json").read_text())["files"]
        result["changed_during_audit"] = [p for p, h in before.items() if hashes.get(p) != h]
    (OUT / f"integrity-{label}.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result))


if __name__ == "__main__":
    capture(sys.argv[1])
