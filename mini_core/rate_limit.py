"""Shared cooldown for environments requiring registration verification codes."""
import time
from pathlib import Path
from contextlib import contextmanager
from filelock import FileLock


@contextmanager
def verification_send_lock(directory, interval=10):
    path = Path(directory) / 'verification-send-time'
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with FileLock(str(path) + '.lock', timeout=180):
        if path.exists():
            remaining = interval - (time.monotonic() - float(path.read_text()))
            if remaining > 0:
                time.sleep(remaining)
        try:
            yield
        finally:
            path.write_text(str(time.monotonic()))
