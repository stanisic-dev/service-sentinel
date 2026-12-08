"""Persisted state: JSON, written atomically, and checked for writability before the watcher starts.

If "already sent" cannot be written, every restart of the watcher forgets it and sends the alert again.
So an unwritable state file is a hard error, not a warning.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


class StateNotWritable(RuntimeError):
    pass


class StateStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def check_writable(self) -> None:
        d = self.path.parent
        if not d.is_dir():
            raise StateNotWritable(f"state directory {d} does not exist")
        if self.path.exists() and not os.access(self.path, os.W_OK):
            raise StateNotWritable(f"state file {self.path} is not writable by this user")
        try:
            fd, tmp = tempfile.mkstemp(prefix=".sentinel-probe-", dir=d)
            os.close(fd)
            os.unlink(tmp)
        except OSError as e:
            raise StateNotWritable(f"cannot write in {d}: {e.strerror or e}") from None

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            bad = self.path.with_suffix(self.path.suffix + ".corrupt")
            os.replace(self.path, bad)
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, data: dict) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".sentinel-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
