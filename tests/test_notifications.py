"""Notification worker tests against the local mock Telegram API (no network)."""

from __future__ import annotations

import contextlib
import time

import pytest

from app import database as dbm
from app.activity import ActivityLog
from app.config import SettingsManager
from app.database import Database
from app.storage import StorageManager
from app.telegram import NotificationService, TelegramClient

from .helpers import create_ready_event, wait_until, write_env
from .mock_telegram import MockTelegram


@pytest.fixture()
def mock():
    server = MockTelegram()
    try:
        yield server
    finally:
        server.close()


@contextlib.contextmanager
def notifier(tmp_path, mock, **env_overrides):
    values = {
        "TELEGRAM_ENABLED": "true",
        "TELEGRAM_BOT_TOKEN": mock.token,
        "TELEGRAM_CHAT_ID": "-1005550001",
    }
    values.update(env_overrides)
    write_env(tmp_path, values)
    settings = SettingsManager(tmp_path)
    activity = ActivityLog()
    db = Database(tmp_path / "data" / "test.db")
    storage = StorageManager(tmp_path, db, settings, activity)
    client = TelegramClient(api_base=mock.base_url, sleep=lambda seconds: None)
    service = NotificationService(
        db, settings, storage, activity, client=client, sweep_interval=0.05
    )
    try:
        yield {
            "service": service,
            "db": db,
            "storage": storage,
            "activity": activity,
            "settings": settings,
        }
    finally:
        service.stop(timeout=5.0)
        db.close()


def test_notify_uploads_video_once_even_if_queued_twice(tmp_path, mock):
    with notifier(tmp_path, mock) as env:
        db, storage, service = env["db"], env["storage"], env["service"]
        event = create_ready_event(db, storage, duration=7.4)
        service.start()
        service.notify_event(event.id)
        service.notify_event(event.id)  # duplicate queue entry must be ignored
        assert wait_until(lambda: db.get(event.id).telegram_status == dbm.TG_SENT, 8)
        time.sleep(0.3)  # give the worker time to (incorrectly) send again
        assert mock.counts.get("sendVideo") == 1
        saved = db.get(event.id)
        assert saved.telegram_status == dbm.TG_SENT
        assert saved.telegram_sent_at is not None and saved.telegram_error is None

        request = mock.last()
        assert request["path"] == f"/bot{mock.token}/sendVideo"
        assert request["content_type"].startswith("multipart/form-data; boundary=")
        body = request["body"]
        assert b"Motion Detected!" in body
        assert b'name="chat_id"' in body and b"-1005550001" in body
        assert event.filename.encode() in body
        assert b'name="video"' in body and b"ftypmp42" in body
        assert mock.token.encode() not in body
        assert any("Telegram alert sent" in item["message"] for item in env["activity"].recent(10))


def test_pending_events_are_swept_automatically_on_start(tmp_path, mock):
    with notifier(tmp_path, mock) as env:
        db, storage, service = env["db"], env["storage"], env["service"]
        first = create_ready_event(db, storage, started_at=time.time() - 60)
        second = create_ready_event(db, storage, started_at=time.time() - 30)
        service.start()
        # No notify_event() calls: the periodic sweep must pick both up.
        assert wait_until(
            lambda: db.get(first.id).telegram_status == dbm.TG_SENT
            and db.get(second.id).telegram_status == dbm.TG_SENT,
            8,
        )
        assert mock.counts.get("sendVideo") == 2


def test_disabled_notifications_skip_and_can_be_requeued_later(tmp_path, mock):
    with notifier(tmp_path, mock, TELEGRAM_ENABLED="false") as env:
        db, storage, service, settings = (
            env["db"], env["storage"], env["service"], env["settings"]
        )
        event = create_ready_event(db, storage, telegram_status=dbm.TG_PENDING)
        service.start()
        assert wait_until(lambda: db.get(event.id).telegram_status == dbm.TG_DISABLED, 5)
        saved = db.get(event.id)
        assert "disabled" in (saved.telegram_error or "").lower()
        assert mock.requests == []

        # Turning Telegram on does not auto-send alerts that were already skipped...
        settings.update({"telegram_enabled": True})
        service.wake()
        time.sleep(0.3)
        assert mock.requests == [] and db.get(event.id).telegram_status == dbm.TG_DISABLED

        # ...but an explicit Resend requeues the event and it is delivered.
        assert db.requeue_for_telegram(event.id) is True
        service.wake()
        assert wait_until(lambda: db.get(event.id).telegram_status == dbm.TG_SENT, 8)
        assert mock.counts.get("sendVideo") == 1


def test_notify_while_disabled_marks_event_disabled(tmp_path, mock):
    with notifier(tmp_path, mock, TELEGRAM_ENABLED="false") as env:
        db, storage, service = env["db"], env["storage"], env["service"]
        event = create_ready_event(db, storage, telegram_status=dbm.TG_PENDING)
        service.start()
        service.notify_event(event.id)
        assert wait_until(lambda: db.get(event.id).telegram_status == dbm.TG_DISABLED, 5)
        assert mock.requests == []


def test_missing_credentials_fail_event_without_network_call(tmp_path, mock):
    with notifier(tmp_path, mock, TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="") as env:
        db, storage, service = env["db"], env["storage"], env["service"]
        event = create_ready_event(db, storage, telegram_status=dbm.TG_PENDING)
        service.start()
        service.notify_event(event.id)
        assert wait_until(lambda: db.get(event.id).telegram_status == dbm.TG_FAILED, 5)
        saved = db.get(event.id)
        assert "bot token or chat ID is missing" in (saved.telegram_error or "")
        assert mock.requests == []
        assert service.last_error and "missing" in service.last_error


def test_permanent_failure_is_sanitized_and_can_be_resent(tmp_path, mock):
    mock.deny["sendVideo"] = (400, f"Bad Request: token {mock.token} cannot post messages")
    with notifier(tmp_path, mock) as env:
        db, storage, service = env["db"], env["storage"], env["service"]
        event = create_ready_event(db, storage, telegram_status=dbm.TG_PENDING)
        service.start()
        service.notify_event(event.id)
        assert wait_until(lambda: db.get(event.id).telegram_status == dbm.TG_FAILED, 8)
        saved = db.get(event.id)
        assert saved.telegram_error and "400" in saved.telegram_error
        assert mock.token not in saved.telegram_error
        assert "[redacted]" in saved.telegram_error
        assert mock.counts.get("sendVideo") == 1  # 4xx is not retried
        # Neither the error field nor the activity log may contain the token.
        assert mock.token not in str(env["activity"].recent(20))
        assert mock.token not in str(service.status())

        del mock.deny["sendVideo"]
        assert db.requeue_for_telegram(event.id) is True
        service.wake()
        assert wait_until(lambda: db.get(event.id).telegram_status == dbm.TG_SENT, 8)
        saved = db.get(event.id)
        assert saved.telegram_error is None and saved.telegram_sent_at is not None
        assert mock.counts.get("sendVideo") == 2


def test_transient_server_error_is_retried_then_succeeds(tmp_path, mock):
    mock.fail_next_send_video = 1
    with notifier(tmp_path, mock) as env:
        db, storage, service = env["db"], env["storage"], env["service"]
        event = create_ready_event(db, storage, telegram_status=dbm.TG_PENDING)
        service.start()
        service.notify_event(event.id)
        assert wait_until(lambda: db.get(event.id).telegram_status == dbm.TG_SENT, 8)
        assert mock.counts.get("sendVideo") == 2
        saved = db.get(event.id)
        assert saved.telegram_error is None
        assert service.last_error is None and service.last_sent_at is not None


def test_missing_file_marks_event_failed(tmp_path, mock):
    with notifier(tmp_path, mock) as env:
        db, storage, service = env["db"], env["storage"], env["service"]
        event = create_ready_event(db, storage, telegram_status=dbm.TG_PENDING)
        storage.abs_path(event.rel_path).unlink()
        service.start()
        service.notify_event(event.id)
        assert wait_until(lambda: db.get(event.id).telegram_status == dbm.TG_FAILED, 5)
        assert "missing on disk" in (db.get(event.id).telegram_error or "")
        assert mock.requests == []


def test_oversized_video_is_rejected_before_upload(tmp_path, mock):
    with notifier(tmp_path, mock) as env:
        db, storage, service = env["db"], env["storage"], env["service"]
        event = create_ready_event(db, storage, telegram_status=dbm.TG_PENDING)
        path = storage.abs_path(event.rel_path)
        with path.open("r+b") as handle:
            handle.truncate(51 * 1024 * 1024)  # sparse file
        service.start()
        service.notify_event(event.id)
        assert wait_until(lambda: db.get(event.id).telegram_status == dbm.TG_FAILED, 5)
        error = db.get(event.id).telegram_error or ""
        assert "50 MB" in error
        assert mock.requests == []


def test_worker_alive_status_and_manual_resend_of_sent_event(tmp_path, mock):
    with notifier(tmp_path, mock) as env:
        db, storage, service = env["db"], env["storage"], env["service"]
        event = create_ready_event(db, storage, telegram_status=dbm.TG_SENT)
        assert "sendVideo" not in mock.counts
        service.start()
        assert wait_until(lambda: service.status()["worker_alive"] is True, 2)
        # Sent events are not sent again automatically...
        time.sleep(0.25)
        assert "sendVideo" not in mock.counts
        # ...only when explicitly requeued (Resend button / API).
        assert db.requeue_for_telegram(event.id) is True
        service.wake()
        assert wait_until(lambda: mock.counts.get("sendVideo") == 1, 8)
        assert db.get(event.id).telegram_status == dbm.TG_SENT
