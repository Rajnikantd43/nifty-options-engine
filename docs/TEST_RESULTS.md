# Test results

## Latest verified local run (14 Dec 2026)

```
2638 passed, 6 skipped, 16 xfailed, 1 warning in 666.02s (0:11:06)
```

| Item | Value |
|---|---|
| Tests collected | 2,660, in 141 test modules |
| Passed | 2,638 |
| Failed / errors | 0 / 0 |
| Skipped | 6. These need recorded market sessions, which are not published: 5 candle-quality incident replays and 1 recorded decision session |
| Expected failures (`xfail`) | 16. These are deliberate markers for documented limitations |
| Environment | Windows 11, Python 3.11.2, pytest 8.4.2 |
| Source | A fresh `git clone` of this repository, installed in a **new** virtual environment from `requirements-dev.txt` only |
| Credentials or network | None needed: broker, AI and e-mail calls are faked in tests |

**How to reproduce:**

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider --junitxml=test-results.xml
```

## Order-safety and evidence-rule changes (23 Dec 2026)

`2757 passed, 2 failed, 11 skipped, 16 xfailed` in 2:48 on **Linux**, Python 3.11.18, with three parallel
workers (2676 passed with the first round only, before the [second review](ORDER_SAFETY_REVIEW.md#second-review)). Both failures check Windows paths and fail the same way on Linux without these changes. This change
has **not** been run on Windows yet.

## Continuous integration

`.github/workflows/tests.yml` runs the same suite on `windows-latest` with Python 3.11:
- on every push to `main`;
- on every pull request.

Each run uploads the JUnit report as the `test-results` artifact. The README badge shows the latest status.

## Notes

- The repository forces LF line endings (`.gitattributes`). Several tests verify SHA-256 fingerprints of frozen strategy and research files, and a CRLF checkout would change those hashes.
- **Two tests are skipped only on CI:** two real wall-clock deadline drills in `tests/test_oct21_incident_safety.py`, a 120-second I/O-failure drill and an outbox persistence-deadline test.
  - They pass on the development machine (included in the local run above).
  - On shared GitHub runners they failed intermittently, by timing margins only (for example 119.99999999999994 s against 120 s), so CI skips them when `CI=true`.
  - Other tests with real-time deadlines (alert delivery, restart recovery) occasionally miss them on slow shared runners. CI therefore retries a failing test up to twice (`pytest-rerunfailures`, `--reruns 2`); reruns are listed in each run's log (`-rR`). Local runs use no retries.
  - CI also skips a few platform-dependent tests, so its skip count is higher than the local one.
- Test runtime is dominated by deliberate timeout, retry and concurrency tests, such as file-lock retries and watchdog relaunch timing.
