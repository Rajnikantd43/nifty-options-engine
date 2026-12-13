"""Durable bounded report retries, independently of trading startup retries."""
import json
from datetime import date
from pathlib import Path
from research.daily_evidence import atomic_text, write
from app.utils.session_lock import SessionLock


def run_pending(data, output, day=None):
    output = Path(output)
    jobs = output / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    lock = SessionLock(jobs / "worker.lock")
    if not lock.acquire():
        return []
    results = []
    try:
        if day is not None:
            path = jobs / f"{day}.json"
            if not path.exists():
                atomic_text(path, json.dumps(dict(day=str(day), state="PENDING", attempts=0)))
        for path in sorted(jobs.glob("*.json")):
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(job, dict) or type(job.get("attempts")) is not int or job["attempts"] < 0:
                    raise ValueError("Invalid attempts")
                if job.get('state') not in ('PENDING', 'RUNNING', 'FAILED', 'COMPLETE'):
                    raise ValueError('Invalid job state')
                date.fromisoformat(job["day"])
            except (ValueError, KeyError, TypeError):
                results.append({"state": "CORRUPT", "file": path.name})
                continue
            if job["state"] == "COMPLETE" or job["attempts"] >= 3:
                continue
            job.update(state="RUNNING", attempts=job["attempts"]+1)
            atomic_text(path, json.dumps(job))
            try:
                artifact = write(data, date.fromisoformat(job["day"]), output)
                job.update(state="COMPLETE", artifact=str(artifact), error=None, error_detail=None)
            except Exception as error:
                job.update(state="FAILED", error=type(error).__name__, error_detail=str(error)[:300])
            atomic_text(path, json.dumps(job))
            results.append(job)
        return results
    finally:
        lock.release()


def status(output):
    records = []
    for path in sorted((Path(output) / "jobs").glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get('state') not in ('PENDING', 'RUNNING', 'FAILED', 'COMPLETE'):
                raise ValueError('Invalid job state')
            records.append({k: record.get(k) for k in ("day", "state", "attempts", "error", "error_detail", "artifact")})
        except (OSError, ValueError, AttributeError):
            records.append({"day": path.stem, "state": "CORRUPT"})
    return {"jobs": records, "failed": sum(r["state"] in ("FAILED", "CORRUPT") for r in records),
            "pending": sum(r["state"] in ("PENDING", "RUNNING") for r in records),
            "completed": sum(r["state"] == "COMPLETE" for r in records)}


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--data', type=Path, default=Path(__file__).resolve().parents[1] / 'data')
    parser.add_argument('--day', type=date.fromisoformat)
    args = parser.parse_args()
    print(json.dumps(run_pending(args.data, Path(__file__).resolve().parents[1] / 'research/reports/daily', args.day), indent=2))
