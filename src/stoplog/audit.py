"""Structured JSONL audit log. Every query, allowed or not, gets a record.

Writes are flushed and fsynced. If a record cannot be written, the caller must not
execute the query or return its results (see engine.py).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any


class AuditError(RuntimeError):
    pass


class AuditLog:
    def __init__(self, path: str | Path | None, *, stderr: bool = False):
        self.path = Path(path) if path else None
        self.stderr = stderr
        self._lock = threading.Lock()
        if self.path is None and not stderr:
            raise AuditError("audit needs a path or stderr output; it cannot be disabled")
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Fail at startup, not on the first query, if the log is not writable.
            with open(self.path, "a", encoding="utf-8"):
                pass

    @staticmethod
    def new_id() -> str:
        return uuid.uuid4().hex

    def write(self, event: str, **fields: Any) -> dict:
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int(time.time() * 1000) % 1000:03d}Z",
            "event": event,
        }
        record.update({k: v for k, v in fields.items() if v is not None})
        try:
            line = json.dumps(record, default=str, sort_keys=False)
            with self._lock:
                if self.path:
                    with open(self.path, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                        f.flush()
                        os.fsync(f.fileno())
                if self.stderr:
                    print(line, file=sys.stderr, flush=True)
        except Exception as e:
            # Any failure (disk full, a closed stderr, an unserializable field) means the
            # record may not exist, so the caller must treat it as an audit failure.
            raise AuditError(f"audit write failed: {type(e).__name__}: {e}") from e
        return record
