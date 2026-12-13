"""Atomic file replacement that survives Windows' momentary file locks.

On Windows `os.replace` raises PermissionError while any other process (the agent
dashboard, a watcher, antivirus, sync) has the target open, even for a moment.
On 2026-10-13 05:57 and 2026-10-14 07:35 that exception escaped the collector's
status write and ended the process with a clean-looking STOP. Same bounded retry
as app.utils.runtime_status.write_status.
"""

import os
import time

RETRY_SECONDS = (0.05, 0.1, 0.2, 0.4, 0.8)


def replace_with_retry(source, target, sleep=time.sleep) -> None:
    for delay in RETRY_SECONDS:
        try:
            os.replace(source, target)
            return
        except PermissionError:
            sleep(delay)
    os.replace(source, target)                  # final attempt: errors propagate
