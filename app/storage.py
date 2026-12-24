"""Recording storage: path allocation, deletion guards, retention and usage."""

from __future__ import annotations

import logging
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import database as dbm
from .activity import ActivityLog
from .config import SettingsManager
from .database import Database, Event

log = logging.getLogger(__name__)

INTERRUPTED = "interrupted"


class StorageError(RuntimeError):
    pass


class EventNotFoundError(StorageError):
    pass


class StorageBusyError(StorageError):
    """The file is being recorded, uploaded, played or is otherwise locked."""


def human_size(num_bytes: float) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024.0 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def part_path_for(final_path: Path) -> Path:
    return final_path.with_name(final_path.stem + ".part.mp4")


class StorageManager:
    """Owns the ``recordings/`` directory and all deletions of recordings."""

    def __init__(self, base_dir: Path, db: Database, settings: SettingsManager, activity: ActivityLog):
        self.base_dir = Path(base_dir).resolve()
        self.recordings_dir = self.base_dir / "recordings"
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        self.db = db
        self.settings = settings
        self.activity = activity
        self._lock = threading.RLock()
        self._active_paths: set[str] = set()

    # ----------------------------------------------------- active guard set
    def mark_active(self, rel_path: str) -> None:
        with self._lock:
            self._active_paths.add(rel_path)

    def unmark_active(self, rel_path: str) -> None:
        with self._lock:
            self._active_paths.discard(rel_path)

    def is_active(self, rel_path: str) -> bool:
        with self._lock:
            return rel_path in self._active_paths

    # ----------------------------------------------------------------- paths
    def abs_path(self, rel_path: str) -> Path:
        path = (self.base_dir / rel_path).resolve()
        if path != self.recordings_dir and self.recordings_dir not in path.parents:
            raise StorageError("Invalid recording path")
        return path

    def allocate_path(self, started_at: float) -> tuple[Path, str]:
        """Return ``(absolute_path, relative_path)`` for a new recording."""
        local = time.localtime(started_at)
        day_dir = self.recordings_dir / time.strftime("%Y-%m-%d", local)
        day_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%H%M%S", local)
        for n in range(100):
            name = f"motion_{stamp}.mp4" if n == 0 else f"motion_{stamp}_{n + 1:02d}.mp4"
            candidate = day_dir / name
            rel = candidate.relative_to(self.base_dir).as_posix()
            if not candidate.exists() and self.db.get_by_rel_path(rel) is None:
                return candidate, rel
        raise StorageError("Could not allocate a unique recording filename")

    # --------------------------------------------------------------- startup
    def recover(self) -> int:
        """Remove recordings interrupted by a crash or forced shutdown."""
        interrupted = self.db.recover_after_crash()
        for event in interrupted:
            try:
                final = self.abs_path(event.rel_path)
                part_path_for(final).unlink(missing_ok=True)
                final.unlink(missing_ok=True)
            except OSError:
                pass
        if interrupted:
            self.activity.add(
                "warning",
                f"Discarded {len(interrupted)} interrupted recording(s) from a previous run",
            )
        return len(interrupted)

    # -------------------------------------------------------------- deletion
    def _protected(self, event: Event) -> bool:
        return (
            event.status in dbm.ACTIVE_STATUSES
            or self.is_active(event.rel_path)
            or event.telegram_status == dbm.TG_SENDING
        )

    def delete_event(self, event_id: int) -> None:
        """Delete a finished recording and its history entry."""
        with self._lock:
            event = self.db.get(event_id)
            if event is None:
                raise EventNotFoundError("Event not found")
            if self._protected(event):
                raise StorageBusyError(
                    "This recording is still being written or uploaded and cannot be deleted right now."
                )
            path = self.abs_path(event.rel_path)
            try:
                path.unlink(missing_ok=True)
            except PermissionError as exc:
                raise StorageBusyError(
                    "The recording file is currently open (stop playback and try again)."
                ) from exc
            except OSError as exc:
                raise StorageError(f"Could not delete the recording file: {exc}") from exc
            self.db.delete_event(event_id)

    def _remove_for_cleanup(self, event: Event) -> bool:
        if self._protected(event):
            return False
        try:
            path = self.abs_path(event.rel_path)
            try:
                path.unlink(missing_ok=True)
            except PermissionError:
                return False
            self.db.delete_event(event.id)
            return True
        except OSError as exc:  # pragma: no cover - disk errors
            log.warning("Cleanup could not delete event %s: %s", event.id, exc)
            return False

    def _cleanup_orphan_parts(self) -> int:
        removed = 0
        cutoff = time.time() - 3600
        try:
            for part in self.recordings_dir.glob("*/*.part.mp4"):
                try:
                    if part.stat().st_mtime < cutoff:
                        part.unlink()
                        removed += 1
                except OSError:
                    continue
        except OSError:  # pragma: no cover
            pass
        return removed

    def run_cleanup(self, now: float | None = None) -> dict[str, Any]:
        """Enforce retention days and the storage cap. Never touches active files."""
        now = time.time() if now is None else float(now)
        s = self.settings.get()
        removed: list[Event] = []
        freed = 0
        with self._lock:
            orphans = self._cleanup_orphan_parts()
            cutoff = now - s.retention_days * 86400.0
            for event in self.db.list_ready_oldest():
                if event.started_at < cutoff and self._remove_for_cleanup(event):
                    removed.append(event)
                    freed += event.size_bytes
            limit_bytes = s.max_storage_mb * 1024 * 1024
            events = self.db.list_ready_oldest()
            total = sum(max(0, e.size_bytes) for e in events)
            while total > limit_bytes and events:
                oldest = events.pop(0)
                if self._remove_for_cleanup(oldest):
                    removed.append(oldest)
                    freed += oldest.size_bytes
                    total -= oldest.size_bytes
        if removed:
            self.activity.add(
                "info",
                f"Storage cleanup removed {len(removed)} old recording(s), freeing {human_size(freed)}",
            )
        return {"removed": len(removed), "freed_bytes": freed, "orphan_parts": orphans}

    # ----------------------------------------------------------------- usage
    def usage(self) -> dict[str, Any]:
        s = self.settings.get()
        stats = self.db.stats()
        used = int(stats["bytes"])
        limit_bytes = int(s.max_storage_mb) * 1024 * 1024
        try:
            disk = shutil.disk_usage(self.recordings_dir)
            disk_total, disk_free = int(disk.total), int(disk.free)
        except OSError:  # pragma: no cover
            disk_total, disk_free = 0, 0
        return {
            "recordings_bytes": used,
            "recordings_mb": round(used / (1024 * 1024), 2),
            "recordings_count": int(stats["count"]),
            "oldest_recording_at": stats["oldest_at"],
            "max_storage_mb": int(s.max_storage_mb),
            "max_storage_bytes": limit_bytes,
            "used_percent": round(min(100.0, used * 100.0 / limit_bytes), 1) if limit_bytes > 0 else 0.0,
            "retention_days": int(s.retention_days),
            "disk_total_bytes": disk_total,
            "disk_free_bytes": disk_free,
            "disk_free_gb": round(disk_free / (1024 ** 3), 1),
            "telegram_status_counts": stats["telegram"],
        }


class MaintenanceWorker:
    """Periodic retention/disk cleanup, independent of the monitoring state."""

    def __init__(self, storage: StorageManager, interval: float = 60.0):
        self.storage = storage
        self.interval = float(interval)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_run: float | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="storage-maintenance", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def trigger(self) -> None:
        """Run cleanup soon (after a recording finishes or settings change)."""
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self.interval)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self.storage.run_cleanup()
                self._last_run = time.time()
            except Exception:  # pragma: no cover - keep the worker alive
                log.exception("Storage cleanup failed")
