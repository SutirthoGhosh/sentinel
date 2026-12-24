"""In-memory recent activity log shown in the dashboard."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any

log = logging.getLogger(__name__)


class ActivityLog:
    """Bounded ring buffer of human-readable system events."""

    def __init__(self, maxlen: int = 200):
        self._items: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def add(self, level: str, message: str) -> None:
        """Record an activity entry. ``level`` is info|success|warning|error."""
        level = level if level in {"info", "success", "warning", "error"} else "info"
        entry = {"ts": time.time(), "level": level, "message": str(message)}
        with self._lock:
            self._items.append(entry)
        py_level = {
            "info": logging.INFO,
            "success": logging.INFO,
            "warning": logging.WARNING,
            "error": logging.ERROR,
        }[level]
        log.log(py_level, "%s", message)

    def recent(self, limit: int = 12) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._items)
        return list(reversed(items[-max(0, limit):]))
