"""Storage manager, retention cleanup and SQLite event history tests."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from app import database as dbm
from app.activity import ActivityLog
from app.config import SettingsManager
from app.database import Database
from app.storage import (
    EventNotFoundError,
    StorageBusyError,
    StorageError,
    StorageManager,
    human_size,
    part_path_for,
)

from .helpers import create_ready_event, write_env


@pytest.fixture()
def env(tmp_path):
    write_env(tmp_path, {"RETENTION_DAYS": "7", "MAX_STORAGE_MB": "50"})
    settings = SettingsManager(tmp_path)
    activity = ActivityLog()
    db = Database(tmp_path / "data" / "test.db")
    storage = StorageManager(tmp_path, db, settings, activity)
    yield {"base": tmp_path, "settings": settings, "activity": activity, "db": db, "storage": storage}
    db.close()


def test_allocate_path_organizes_by_date_and_is_unique(env):
    storage = env["storage"]
    started = time.mktime((2026, 12, 24, 14, 3, 18, 0, 0, -1))
    path, rel = storage.allocate_path(started)
    assert rel == "recordings/2026-12-24/motion_140318.mp4"
    assert path == env["base"] / rel
    assert path.parent.is_dir()
    # Not created yet -> the same name is offered again; once written it is unique.
    assert storage.allocate_path(started)[1] == rel
    path.write_bytes(b"x")
    assert storage.allocate_path(started)[1] == "recordings/2026-12-24/motion_140318_02.mp4"
    assert rel == storage.abs_path(rel).relative_to(env["base"]).as_posix()


def test_abs_path_rejects_traversal(env):
    with pytest.raises(StorageError):
        env["storage"].abs_path("../outside.mp4")
    with pytest.raises(StorageError):
        env["storage"].abs_path("recordings/../../outside.mp4")


def test_human_size():
    assert human_size(512) == "512 B"
    assert human_size(3 * 1024 * 1024) == "3.0 MB"
    assert human_size(2 * 1024 ** 3) == "2.0 GB"


def test_delete_event_removes_file_and_row(env):
    db, storage = env["db"], env["storage"]
    event = create_ready_event(db, storage, telegram_status=dbm.TG_SENT)
    path = storage.abs_path(event.rel_path)
    assert path.is_file()
    storage.delete_event(event.id)
    assert not path.exists()
    assert db.get(event.id) is None
    with pytest.raises(EventNotFoundError):
        storage.delete_event(event.id)


def test_delete_refuses_recording_being_written_or_uploaded(env):
    db, storage = env["db"], env["storage"]
    active = create_ready_event(db, storage, status="recording")
    with pytest.raises(StorageBusyError):
        storage.delete_event(active.id)
    assert storage.abs_path(active.rel_path).is_file()

    uploading = create_ready_event(db, storage, telegram_status=dbm.TG_SENDING)
    with pytest.raises(StorageBusyError):
        storage.delete_event(uploading.id)

    guarded = create_ready_event(db, storage, telegram_status=dbm.TG_DISABLED)
    storage.mark_active(guarded.rel_path)
    with pytest.raises(StorageBusyError):
        storage.delete_event(guarded.id)
    storage.unmark_active(guarded.rel_path)
    storage.delete_event(guarded.id)
    assert db.get(guarded.id) is None


def test_retention_cleanup_removes_only_expired_ready_events(env):
    db, storage = env["db"], env["storage"]
    now = time.time()
    old = create_ready_event(db, storage, started_at=now - 8 * 86400, duration=4.0)
    recent = create_ready_event(db, storage, started_at=now - 2 * 86400)
    old_path = storage.abs_path(old.rel_path)
    summary = storage.run_cleanup(now=now)
    assert summary["removed"] == 1 and summary["freed_bytes"] == old.size_bytes
    assert not old_path.exists() and db.get(old.id) is None
    assert db.get(recent.id) is not None and storage.abs_path(recent.rel_path).is_file()
    assert env["activity"].recent(1)[0]["level"] == "info"
    assert "removed 1 old recording" in env["activity"].recent(1)[0]["message"]


def test_storage_cap_removes_oldest_events_first(env):
    db, storage = env["db"], env["storage"]
    now = time.time()
    big = 30 * 1024 * 1024  # database-reported size: three events = 90 MB > 50 MB cap
    events = [
        create_ready_event(db, storage, started_at=now - (3 - i) * 3600, size_bytes=big)
        for i in range(3)
    ]
    summary = storage.run_cleanup(now=now)
    assert summary["removed"] == 2
    remaining = db.list_ready()
    assert [e.id for e in remaining] == [events[-1].id]
    assert not storage.abs_path(events[0].rel_path).exists()
    assert not storage.abs_path(events[1].rel_path).exists()
    assert storage.abs_path(events[2].rel_path).is_file()
    usage = storage.usage()
    assert usage["recordings_count"] == 1
    assert usage["recordings_bytes"] == big
    assert 50.0 <= usage["used_percent"] <= 60.0


def test_cleanup_never_deletes_file_being_uploaded_or_written(env):
    db, storage = env["db"], env["storage"]
    now = time.time()
    uploading = create_ready_event(
        db, storage, started_at=now - 30 * 86400, telegram_status=dbm.TG_SENDING
    )
    recording = create_ready_event(db, storage, started_at=now - 30 * 86400, status="recording")
    summary = storage.run_cleanup(now=now)
    assert summary["removed"] == 0
    assert storage.abs_path(uploading.rel_path).is_file()
    assert storage.abs_path(recording.rel_path).is_file()
    # Once the upload is no longer running, the expired event is removed.
    db.set_telegram_result(uploading.id, dbm.TG_FAILED, "nope")
    summary = storage.run_cleanup(now=now)
    assert summary["removed"] == 1
    assert db.get(uploading.id) is None and db.get(recording.id) is not None


def test_recover_after_crash_cleans_interrupted_recordings(env):
    db, storage = env["db"], env["storage"]
    active = create_ready_event(db, storage, status="recording")
    final_path = storage.abs_path(active.rel_path)
    part = part_path_for(final_path)
    part.write_bytes(b"partial video")
    uploading = create_ready_event(db, storage, telegram_status=dbm.TG_SENDING)
    pending = create_ready_event(db, storage, telegram_status=dbm.TG_PENDING)
    done = create_ready_event(db, storage, telegram_status=dbm.TG_SENT)

    removed = storage.recover()
    assert removed == 1
    assert db.get(active.id) is None
    assert not final_path.exists() and not part.exists()
    assert db.get(uploading.id).telegram_status == dbm.TG_FAILED
    assert "interrupted" in db.get(uploading.id).telegram_error.lower()
    assert db.get(pending.id).telegram_status == dbm.TG_PENDING  # still delivered on startup
    assert db.get(done.id).telegram_status == dbm.TG_SENT
    assert storage.abs_path(done.rel_path).is_file()


def test_orphan_part_files_are_removed(env):
    storage = env["storage"]
    day = env["base"] / "recordings" / "2026-01-01"
    day.mkdir(parents=True, exist_ok=True)
    stale = day / "motion_010101.part.mp4"
    fresh = day / "motion_010102.part.mp4"
    stale.write_bytes(b"stale")
    fresh.write_bytes(b"fresh")
    old = time.time() - 7200
    os.utime(stale, (old, old))
    summary = storage.run_cleanup()
    assert summary["orphan_parts"] == 1
    assert not stale.exists() and fresh.exists()


def test_usage_reports_disk_information(env):
    storage = env["storage"]
    usage = storage.usage()
    for key in (
        "recordings_bytes",
        "recordings_mb",
        "recordings_count",
        "max_storage_mb",
        "used_percent",
        "retention_days",
        "disk_total_bytes",
        "disk_free_bytes",
        "disk_free_gb",
    ):
        assert key in usage
    assert usage["disk_total_bytes"] > 0 and usage["disk_free_bytes"] > 0
    assert usage["retention_days"] == 7 and usage["max_storage_mb"] == 50
    assert usage["oldest_recording_at"] is None
