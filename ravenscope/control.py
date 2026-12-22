"""Persistence for dashboard arm/disarm control state."""

from __future__ import annotations

import json
import math
import os
import tempfile
import time
from typing import Optional, Tuple


class ArmStateStore:
    """Atomically persist only the armed flag and its start timestamp."""

    def __init__(self, path: str):
        self.path = os.path.abspath(os.path.expanduser(path))

    def load(self) -> Tuple[bool, Optional[float]]:
        try:
            with open(self.path, "r", encoding="utf-8") as stream:
                data = json.load(stream)
        except FileNotFoundError:
            return False, None
        except (OSError, ValueError, TypeError):
            # A damaged/unreadable state file must fail safe to DISARMED.
            return False, None
        if not isinstance(data, dict) or type(data.get("armed")) is not bool:
            return False, None
        armed = data["armed"]
        armed_at = data.get("armed_at")
        if not armed:
            return False, None
        if (isinstance(armed_at, bool) or
                not isinstance(armed_at, (int, float)) or
                not math.isfinite(armed_at) or armed_at <= 0):
            return True, time.time()
        return True, float(armed_at)

    def save(self, armed: bool, armed_at: Optional[float]) -> None:
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, mode=0o700, exist_ok=True)
        payload = {
            "armed": bool(armed),
            "armed_at": float(armed_at) if armed and armed_at is not None else None,
        }
        fd, temporary = tempfile.mkstemp(
            prefix=".ravenscope-arm-", suffix=".tmp", dir=parent)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
