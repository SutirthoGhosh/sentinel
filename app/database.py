"""SQLite persistence for recorded motion events and their Telegram status."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# Event lifecycle (events.status)
STATUS_RECORDING = "recording"
STATUS_FINALIZING = "finalizing"
STATUS_READY = "ready"

# Telegram delivery lifecycle (events.telegram_status)
TG_PENDING = "pending"
TG_SENDING = "sending"
TG_SENT = "sent"
TG_FAILED = "failed"
TG_DISABLED = "disabled"

ACTIVE_STATUSES = (STATUS_RECORDING, STATUS_FINALIZING)


@dataclass
class Event:
    id: int
    filename: str
    rel_path: str
    started_at: float
    ended_at: float | None
    duration_sec: float
    size_bytes: int
    width: int
    height: int
    fps: float
    trigger: str
    status: str
    telegram_status: str
    telegram_error: str | None
    telegram_sent_at: float | None
    created_at: float
    camera: str = ""

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Event":
        return cls(**{key: row[key] for key in row.keys()})


class Database:
    """Small thread-safe wrapper around a single SQLite connection."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT NOT NULL,
                    rel_path TEXT NOT NULL UNIQUE,
                    started_at REAL NOT NULL,
                    ended_at REAL,
                    duration_sec REAL NOT NULL DEFAULT 0,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    fps REAL NOT NULL DEFAULT 0,
                    trigger TEXT NOT NULL DEFAULT 'motion',
                    status TEXT NOT NULL DEFAULT 'recording',
                    telegram_status TEXT NOT NULL DEFAULT 'disabled',
                    telegram_error TEXT,
                    telegram_sent_at REAL,
                    created_at REAL NOT NULL,
                    camera TEXT NOT NULL DEFAULT ''
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_status ON events(status, started_at)"
            )
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after the first release to existing databases."""
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(events)").fetchall()}
        if "camera" not in columns:  # pragma: no cover - upgrade path
            self._conn.execute("ALTER TABLE events ADD COLUMN camera TEXT NOT NULL DEFAULT ''")

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:  # pragma: no cover
                pass

    # ------------------------------------------------------------- lifecycle
    def create_recording(
        self,
        *,
        rel_path: str,
        started_at: float,
        width: int,
        height: int,
        fps: float,
        trigger: str = "motion",
        camera: str = "",
    ) -> int:
        filename = Path(rel_path).name
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO events (filename, rel_path, started_at, ended_at, duration_sec,
                                    size_bytes, width, height, fps, trigger, status,
                                    telegram_status, telegram_error, telegram_sent_at,
                                    created_at, camera)
                VALUES (?, ?, ?, NULL, 0, 0, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)
                """,
                (filename, rel_path, started_at, width, height, fps, trigger,
                 STATUS_RECORDING, TG_DISABLED, now, camera),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def mark_finalizing(self, event_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE events SET status = ? WHERE id = ? AND status = ?",
                (STATUS_FINALIZING, event_id, STATUS_RECORDING),
            )
            self._conn.commit()

    def mark_ready(
        self,
        event_id: int,
        *,
        ended_at: float,
        duration_sec: float,
        size_bytes: int,
        telegram_status: str,
        telegram_error: str | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE events
                   SET status = ?, ended_at = ?, duration_sec = ?, size_bytes = ?,
                       telegram_status = ?, telegram_error = ?,
                       width = COALESCE(?, width), height = COALESCE(?, height)
                 WHERE id = ?
                """,
                (STATUS_READY, ended_at, duration_sec, size_bytes,
                 telegram_status, telegram_error, width, height, event_id),
            )
            self._conn.commit()

    def delete_event(self, event_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
            self._conn.commit()

    def recover_after_crash(self) -> list[Event]:
        """Drop interrupted recordings and requeue interrupted Telegram uploads."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE status IN (?, ?)", ACTIVE_STATUSES
            ).fetchall()
            interrupted = [Event.from_row(r) for r in rows]
            self._conn.execute("DELETE FROM events WHERE status IN (?, ?)", ACTIVE_STATUSES)
            # An upload interrupted by a crash/shutdown may or may not have
            # reached Telegram. Mark it failed instead of auto-retrying so the
            # same alert is never delivered twice; the user can press Resend.
            self._conn.execute(
                "UPDATE events SET telegram_status = ?, "
                "telegram_error = 'Upload was interrupted before it completed. Use Resend if needed.' "
                "WHERE telegram_status = ?",
                (TG_FAILED, TG_SENDING),
            )
            self._conn.commit()
        return interrupted

    # ---------------------------------------------------------------- queries
    def get(self, event_id: int) -> Event | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        return Event.from_row(row) if row else None

    def get_by_rel_path(self, rel_path: str) -> Event | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM events WHERE rel_path = ?", (rel_path,)).fetchone()
        return Event.from_row(row) if row else None

    def list_ready(self, limit: int = 30, offset: int = 0) -> list[Event]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE status = ? ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?",
                (STATUS_READY, int(limit), int(offset)),
            ).fetchall()
        return [Event.from_row(r) for r in rows]

    def list_ready_oldest(self) -> list[Event]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE status = ? ORDER BY started_at ASC, id ASC",
                (STATUS_READY,),
            ).fetchall()
        return [Event.from_row(r) for r in rows]

    def count_ready(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM events WHERE status = ?", (STATUS_READY,)
            ).fetchone()
        return int(row["c"])

    def sum_ready_bytes(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) AS s FROM events WHERE status = ?",
                (STATUS_READY,),
            ).fetchone()
        return int(row["s"])

    def events_with_telegram_status(self, status: str) -> list[Event]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE status = ? AND telegram_status = ? ORDER BY started_at ASC, id ASC",
                (STATUS_READY, status),
            ).fetchall()
        return [Event.from_row(r) for r in rows]

    # --------------------------------------------------------------- telegram
    def claim_for_sending(self, event_id: int) -> bool:
        """Atomically move an event from pending to sending. Prevents duplicates."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE events SET telegram_status = ?, telegram_error = NULL "
                "WHERE id = ? AND status = ? AND telegram_status = ?",
                (TG_SENDING, event_id, STATUS_READY, TG_PENDING),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def set_telegram_result(self, event_id: int, status: str, error: str | None = None) -> None:
        sent_at = time.time() if status == TG_SENT else None
        with self._lock:
            self._conn.execute(
                "UPDATE events SET telegram_status = ?, telegram_error = ?, "
                "telegram_sent_at = COALESCE(?, telegram_sent_at) WHERE id = ?",
                (status, error, sent_at, event_id),
            )
            self._conn.commit()

    def requeue_for_telegram(self, event_id: int) -> bool:
        """Reset a failed/sent event so the alert can be sent again manually."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE events SET telegram_status = ?, telegram_error = NULL "
                "WHERE id = ? AND status = ? AND telegram_status IN (?, ?, ?)",
                (TG_PENDING, event_id, STATUS_READY, TG_FAILED, TG_DISABLED, TG_SENT),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def skip_pending_telegram(self, reason: str) -> int:
        """Mark all pending alerts as not sent (used when notifications are off)."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE events SET telegram_status = ?, telegram_error = ? "
                "WHERE status = ? AND telegram_status = ?",
                (TG_DISABLED, reason, STATUS_READY, TG_PENDING),
            )
            self._conn.commit()
            return cur.rowcount

    def stats(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(size_bytes), 0) AS s, "
                "MIN(started_at) AS oldest FROM events WHERE status = ?",
                (STATUS_READY,),
            ).fetchone()
            tg = self._conn.execute(
                "SELECT telegram_status, COUNT(*) AS c FROM events WHERE status = ? GROUP BY telegram_status",
                (STATUS_READY,),
            ).fetchall()
        return {
            "count": int(row["c"]),
            "bytes": int(row["s"]),
            "oldest_at": row["oldest"],
            "telegram": {r["telegram_status"]: int(r["c"]) for r in tg},
        }
