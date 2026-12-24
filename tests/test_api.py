"""HTTP API tests: security middleware, settings, Telegram, cameras, events and storage."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app import database as dbm
from app.api import CSP_HEADER, REQUIRED_HEADER, REQUIRED_HEADER_VALUE, create_app
from app.config import SettingsManager
from app.telegram import TelegramClient

from .helpers import H, SyntheticCamera, create_ready_event, wait_until, write_env
from .mock_telegram import MockTelegram

MUTATING = {"X-Requested-With": REQUIRED_HEADER_VALUE}


@pytest.fixture()
def api(tmp_path):
    mock = MockTelegram()
    ctrl = SyntheticCamera()
    write_env(
        tmp_path,
        {
            "TELEGRAM_ENABLED": "false",
            "TELEGRAM_BOT_TOKEN": mock.token,
            "TELEGRAM_CHAT_ID": "-1005550001",
        },
    )
    static = tmp_path / "static"
    (static / "js").mkdir(parents=True)
    (static / "index.html").write_text(
        '<!doctype html><html><head><link rel="stylesheet" href="/static/style.css"></head>'
        '<body><div id="app"></div><script src="/static/js/app.js"></script></body></html>',
        encoding="utf-8",
    )
    (static / "style.css").write_text("body{background:#07090d;color:#e8eef7}", encoding="utf-8")
    (static / "js" / "app.js").write_text("window.__dashboardLoaded = true;", encoding="utf-8")
    (static / "favicon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")

    app = create_app(
        tmp_path,
        source_factory=ctrl.factory,
        telegram_client=TelegramClient(api_base=mock.base_url, sleep=lambda s: None),
        auto_start=False,
        static_dir=static,
        camera_retry_interval=0.1,
    )
    try:
        with TestClient(app, base_url="http://127.0.0.1") as client:
            yield {
                "client": client,
                "app": app,
                "svc": app.state.services,
                "ctrl": ctrl,
                "mock": mock,
                "base": tmp_path,
                "static": static,
            }
    finally:
        mock.close()


# ------------------------------------------------------------- static & UI
def test_dashboard_index_and_static_assets_with_security_headers(api):
    client = api["client"]
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert '<script src="/static/js/app.js"></script>' in resp.text
    assert resp.headers["content-security-policy"] == CSP_HEADER
    assert "script-src 'self'" in resp.headers["content-security-policy"]
    assert "unsafe-inline" not in resp.headers["content-security-policy"].split("script-src")[1].split(";")[0]
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "SAMEORIGIN"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert "no-store" in resp.headers["cache-control"]

    js = client.get("/static/js/app.js")
    assert js.status_code == 200 and "__dashboardLoaded" in js.text
    assert js.headers["x-content-type-options"] == "nosniff"

    css = client.get("/static/style.css")
    assert css.status_code == 200 and "#07090d" in css.text

    favicon = client.get("/favicon.ico")
    assert favicon.status_code == 200
    assert favicon.headers["content-type"].startswith("image/svg+xml")


def test_docs_and_openapi_are_disabled(api):
    client = api["client"]
    for path in ("/docs", "/redoc", "/openapi.json"):
        resp = client.get(path)
        assert resp.status_code == 404
        assert resp.json() == {"detail": "Not Found"}


def test_api_responses_disable_caching_and_include_security_headers(api):
    client = api["client"]
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True and resp.json()["version"]
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["content-security-policy"] == CSP_HEADER
    assert resp.headers["x-content-type-options"] == "nosniff"


# --------------------------------------------------------------- middleware
def test_host_header_guard_blocks_dns_rebinding_but_allows_loopback(api):
    client = api["client"]
    for host in ("evil.example", "evil.example:8000", "127.0.0.1.evil.example", "192.168.1.20:8000"):
        resp = client.get("/api/health", headers={"Host": host})
        assert resp.status_code == 400, host
        assert "Host" in resp.json()["detail"]
        # Static routes are protected too.
        assert client.get("/", headers={"Host": host}).status_code == 400
    for host in ("127.0.0.1", "127.0.0.1:8000", "localhost", "localhost:8000", "[::1]:8000"):
        resp = client.get("/api/health", headers={"Host": host})
        assert resp.status_code == 200, host


def test_csrf_guard_requires_custom_header_on_mutating_api_calls(api):
    client = api["client"]
    # Missing header
    for method, path, body in (
        ("POST", "/api/monitoring/stop", None),
        ("POST", "/api/telegram/test", None),
        ("PUT", "/api/settings", {"motion_sensitivity": 77}),
        ("DELETE", "/api/events/1", None),
        ("POST", "/api/storage/cleanup", None),
        ("POST", "/api/system/shutdown", None),
    ):
        resp = client.request(method, path, json=body)
        assert resp.status_code == 403, (method, path)
        assert "X-Requested-With" in resp.json()["detail"]
        # Wrong value is rejected as well.
        resp = client.request(method, path, json=body, headers={"X-Requested-With": "something-else"})
        assert resp.status_code == 403, (method, path)
    # None of the blocked calls took effect.
    assert SettingsManager(api["base"]).get().motion_sensitivity == 60
    assert api["mock"].requests == []
    # Read-only endpoints do not need the header.
    assert client.get("/api/status").status_code == 200

    # With the header the request goes through.
    resp = client.put("/api/settings", json={"motion_sensitivity": 77}, headers=H)
    assert resp.status_code == 200
    assert resp.json()["settings"]["motion_sensitivity"] == 77


# ------------------------------------------------------------------ settings
def test_settings_api_never_exposes_or_logs_the_token(api):
    client, base = api["client"], api["base"]
    secret = api["mock"].token
    resp = client.get("/api/settings")
    assert resp.status_code == 200
    payload = resp.json()
    assert "telegram_bot_token" not in payload["settings"]
    assert payload["settings"]["telegram_token_configured"] is True
    assert payload["settings"]["telegram_chat_id"] == "-1005550001"
    assert secret not in resp.text
    assert payload["options"]["fps_options"] == [10, 15, 20, 24, 30]
    assert any(r["width"] == 1280 and r["height"] == 720 for r in payload["options"]["resolutions"])

    new_secret = "987654:NEW-SECRET-TOKEN-VALUE"
    resp = client.put(
        "/api/settings",
        json={
            "telegram_bot_token": new_secret,
            "telegram_chat_id": "-1009998887",
            "telegram_enabled": True,
            "motion_sensitivity": 68,
            "post_motion_seconds": 7.5,
        },
        headers=H,
    )
    assert resp.status_code == 200
    assert new_secret not in resp.text and secret not in resp.text
    assert resp.json()["settings"]["telegram_token_configured"] is True
    assert resp.json()["settings"]["telegram_chat_id"] == "-1009998887"
    assert resp.json()["settings"]["telegram_enabled"] is True
    # Persisted to .env and reloadable.
    assert new_secret in (base / ".env").read_text(encoding="utf-8")
    reloaded = SettingsManager(base).get()
    assert reloaded.telegram_bot_token == new_secret
    assert reloaded.motion_sensitivity == 68 and reloaded.post_motion_seconds == 7.5

    # Blank token keeps the stored secret; explicit clear removes it.
    resp = client.put("/api/settings", json={"telegram_bot_token": "", "telegram_chat_id": "-100000"}, headers=H)
    assert resp.status_code == 200
    assert SettingsManager(base).get().telegram_bot_token == new_secret
    resp = client.put("/api/settings", json={"clear_telegram_token": True}, headers=H)
    assert resp.status_code == 200
    assert resp.json()["settings"]["telegram_token_configured"] is False
    assert SettingsManager(base).get().telegram_bot_token == ""
    assert new_secret not in resp.text
    # Never present in API status, activity or error text.
    status = client.get("/api/status")
    assert new_secret not in status.text and secret not in status.text
    assert new_secret not in str(api["svc"].activity.recent(50))
    assert database_has_no_secret(api["svc"].db, [secret, new_secret])


def database_has_no_secret(db, secrets: list[str]) -> bool:
    for ev in db.list_ready(limit=100):
        for secret in secrets:
            if secret in str(ev):
                return False
    return True


def test_settings_api_validation_errors_are_readable_strings(api):
    client = api["client"]
    resp = client.put("/api/settings", json={"motion_sensitivity": 500}, headers=H)
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], str) and "motion_sensitivity" in resp.json()["detail"]
    resp = client.put("/api/settings", json={"server_port": 9000}, headers=H)
    assert resp.status_code == 422 and isinstance(resp.json()["detail"], str)
    resp = client.put("/api/settings", json={"unknown_field": 1}, headers=H)
    assert resp.status_code == 422
    # Malformed bodies
    resp = client.put("/api/settings", content=b"{not json", headers={**H, "Content-Type": "application/json"})
    assert resp.status_code == 400 and isinstance(resp.json()["detail"], str)
    resp = client.put("/api/settings", content=b"[1,2,3]", headers={**H, "Content-Type": "application/json"})
    assert resp.status_code == 400
    resp = client.put("/api/settings", headers=H)
    assert resp.status_code == 400
    # Pydantic request validation (wrong type for a start field)
    resp = client.post("/api/monitoring/start", json={"camera_fps": "fast"}, headers=H)
    assert resp.status_code == 422 and isinstance(resp.json()["detail"], str)
    # State unchanged
    assert SettingsManager(api["base"]).get().motion_sensitivity == 60


# ------------------------------------------------------------------ telegram
def test_telegram_test_endpoint_success(api):
    client = api["client"]
    resp = client.post("/api/telegram/test", headers=H)
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"ok": True, "bot_username": "surveillance_test_bot", "error": None}
    assert api["mock"].methods() == ["getMe", "sendMessage"]
    assert api["mock"].token not in resp.text
    status = client.get("/api/status").json()
    assert status["telegram"]["last_test_ok"] is True
    assert status["telegram"]["last_test_at"] is not None
    assert status["telegram"]["configured"] is True
    assert status["telegram"]["enabled"] is False
    assert any("Telegram test succeeded" in a["message"] for a in status["activity"])


def test_telegram_test_endpoint_failure_never_echoes_token(api):
    client = api["client"]
    bad_token = "999999:BAD-SECRET-TOKEN"
    resp = client.post(
        "/api/telegram/test",
        json={"token": bad_token, "chat_id": "12345"},
        headers=H,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert "401" in body["error"]
    assert bad_token not in resp.text
    assert bad_token not in str(api["svc"].activity.recent(20))
    assert "sendMessage" not in api["mock"].methods()  # getMe failed first
    # Stored token was not overwritten by the ad-hoc test credentials.
    assert SettingsManager(api["base"]).get().telegram_bot_token == api["mock"].token
    assert api["mock"].token not in resp.text


# ------------------------------------------------------------------- cameras
def test_camera_listing_when_idle_and_no_camera_error_on_start(api):
    client, ctrl = api["client"], api["ctrl"]
    resp = client.get("/api/cameras")
    assert resp.status_code == 200
    body = resp.json()
    assert body["devices"] and all(d["available"] for d in body["devices"])
    assert body["recommended_index"] == 0
    assert body["selected_index"] == -1

    ctrl.camera_off = True
    resp = client.post("/api/monitoring/start", headers=H)
    assert resp.status_code == 409
    assert "No working camera" in resp.json()["detail"]
    status = client.get("/api/status").json()
    assert status["monitoring"] is False and status["state"] == "idle"


# ------------------------------------------------------- monitoring & stream
def test_start_stop_monitoring_preview_snapshot_and_cameras_locked(api):
    client, ctrl = api["client"], api["ctrl"]
    # No frame available before monitoring starts.
    assert client.get("/api/snapshot.jpg").status_code == 503

    resp = client.post(
        "/api/monitoring/start",
        json={"camera_index": 0, "camera_width": 480, "camera_height": 360, "camera_fps": 15, "motion_enabled": True},
        headers=H,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    st = body["status"]
    assert st["monitoring"] is True and st["state"] == "idle"
    assert st["camera"]["state"] == "streaming"
    # The preview attaches to /api/stream using this timestamp; it must be populated.
    assert isinstance(st["camera"]["connected_since"], float) and st["camera"]["connected_since"] > 0
    assert st["motion"]["enabled"] is True
    assert st["motion"]["sensitivity"] == 60
    assert st["recording"]["active"] is False
    assert st["pre_roll_seconds"] == 1 and st["post_motion_seconds"] == 1.5
    assert st["cooldown_seconds"] == 1
    # Frame dimensions are filled in as soon as the first frame is published.
    assert wait_until(
        lambda: client.get("/api/status").json()["camera"]["width"] == 480, 3
    )
    assert client.get("/api/status").json()["camera"]["height"] == 360

    # Starting twice is idempotent and never opens a second capture thread.
    resp = client.post("/api/monitoring/start", headers=H)
    assert resp.status_code == 200
    assert ctrl.opens == 1 and ctrl.max_concurrent_open == 1
    assert ctrl._open_sources == 1

    # Camera scan is refused while monitoring owns the camera.
    resp = client.get("/api/cameras")
    assert resp.status_code == 409 and "in use" in resp.json()["detail"]

    # Snapshot returns a real JPEG produced by the synthetic camera.
    assert wait_until(lambda: client.get("/api/snapshot.jpg").status_code == 200, 3)
    snap = client.get("/api/snapshot.jpg")
    assert snap.status_code == 200
    assert snap.headers["content-type"] == "image/jpeg"
    assert snap.headers["cache-control"] == "no-store"
    assert snap.content[:2] == b"\xff\xd8" and len(snap.content) > 1000

    # Streaming MJPEG preview: multipart boundary + embedded JPEG frame.
    with client.stream("GET", "/api/stream") as stream_resp:
        assert stream_resp.status_code == 200
        assert stream_resp.headers["content-type"].startswith("multipart/x-mixed-replace; boundary=frame")
        assert "no-cache" in stream_resp.headers["cache-control"]
        received = b""
        for chunk in stream_resp.iter_bytes():
            received += chunk
            if received.count(b"--frame") >= 2 or (b"--frame" in received and b"\xff\xd8" in received):
                break
        assert b"--frame\r\nContent-Type: image/jpeg" in received
        assert b"\xff\xd8" in received and b"\xff\xd9" in received

    # Stop monitoring: camera released, status idle, can scan cameras again.
    resp = client.post("/api/monitoring/stop", headers=H)
    assert resp.status_code == 200
    st = resp.json()["status"]
    assert st["monitoring"] is False and st["state"] == "idle"
    assert st["camera"]["state"] == "stopped"
    assert ctrl._open_sources == 0
    assert client.get("/api/cameras").status_code == 200


# -------------------------------------------------------------------- events
def test_events_listing_and_pagination(api):
    client, svc = api["client"], api["svc"]
    now = time.time()
    first = create_ready_event(svc.db, svc.storage, started_at=now - 300, duration=3.0, camera="Cam A")
    second = create_ready_event(svc.db, svc.storage, started_at=now - 200, duration=4.5, camera="Cam B")
    third = create_ready_event(
        svc.db, svc.storage, started_at=now - 100, duration=6.0, camera="Cam C", telegram_status=dbm.TG_FAILED
    )
    # Rows that are not ready must not appear.
    create_ready_event(svc.db, svc.storage, status="recording")

    resp = client.get("/api/events")
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 3 and body["limit"] == 20 and body["offset"] == 0
    assert [item["id"] for item in body["items"]] == [third.id, second.id, first.id]
    item = body["items"][0]
    assert item["filename"] == third.filename and item["camera"] == "Cam C"
    assert item["duration_sec"] == 6.0 and item["telegram_status"] == dbm.TG_FAILED
    assert item["video_url"].startswith(f"/api/events/{third.id}/video")
    assert item["download_url"] == f"/api/events/{third.id}/download"
    assert item["can_delete"] is True and item["can_resend"] is True
    assert item["started_at_iso"] and item["date"] == time.strftime("%Y-%m-%d", time.localtime(third.started_at))
    assert body["items"][1]["can_resend"] is False  # pending cannot be manually resent

    body = client.get("/api/events?limit=2&offset=1").json()
    assert [i["id"] for i in body["items"]] == [second.id, first.id]
    assert body["total"] == 3 and body["limit"] == 2 and body["offset"] == 1
    body = client.get("/api/events?limit=500&offset=-3").json()
    assert body["limit"] == 100 and body["offset"] == 0

    status = client.get("/api/status").json()
    assert status["events_total"] == 3
    assert status["storage"]["recordings_count"] == 3


def test_event_video_range_download_and_head(api):
    client, svc = api["client"], api["svc"]
    payload = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 20 + b"TAIL-END"
    event = create_ready_event(svc.db, svc.storage, payload=payload)
    size = len(payload)

    resp = client.get(f"/api/events/{event.id}/video")
    assert resp.status_code == 200
    assert resp.content == payload
    assert resp.headers["content-type"] == "video/mp4"
    assert resp.headers["accept-ranges"] == "bytes"
    assert resp.headers["content-length"] == str(size)
    assert resp.headers["content-disposition"] == f'inline; filename="{event.filename}"'
    assert "must-revalidate" in resp.headers["cache-control"]

    head = client.head(f"/api/events/{event.id}/video")
    assert head.status_code == 200 and head.content == b""
    assert head.headers["content-length"] == str(size) and head.headers["accept-ranges"] == "bytes"

    # Closed byte range
    resp = client.get(f"/api/events/{event.id}/video", headers={"Range": "bytes=0-9"})
    assert resp.status_code == 206
    assert resp.content == payload[:10]
    assert resp.headers["content-range"] == f"bytes 0-9/{size}"
    assert resp.headers["content-length"] == "10"
    # Open-ended range
    resp = client.get(f"/api/events/{event.id}/video", headers={"Range": "bytes=500-"})
    assert resp.status_code == 206 and resp.content == payload[500:]
    assert resp.headers["content-range"] == f"bytes 500-{size - 1}/{size}"
    # Suffix range
    resp = client.get(f"/api/events/{event.id}/video", headers={"Range": "bytes=-8"})
    assert resp.status_code == 206 and resp.content == payload[-8:]
    assert resp.headers["content-range"] == f"bytes {size - 8}-{size - 1}/{size}"
    # End past EOF is clamped
    resp = client.get(f"/api/events/{event.id}/video", headers={"Range": f"bytes={size - 5}-{size + 1000}"})
    assert resp.status_code == 206 and resp.content == payload[-5:]

    for bad in ("bytes=abc", "items=0-5", "bytes=999999-", f"bytes={size}-", "bytes=10-5", "bytes=-0"):
        resp = client.get(f"/api/events/{event.id}/video", headers={"Range": bad})
        assert resp.status_code == 416, bad
        assert resp.headers["content-range"] == f"bytes */{size}"
        assert isinstance(resp.json()["detail"], str)

    # Download uses the same file but as an attachment.
    resp = client.get(f"/api/events/{event.id}/download")
    assert resp.status_code == 200 and resp.content == payload
    assert resp.headers["content-disposition"] == f'attachment; filename="{event.filename}"'
    assert resp.headers["content-type"] == "video/mp4"

    # Unknown, missing and non-ready events -> 404.
    assert client.get("/api/events/999999/video").status_code == 404
    recording = create_ready_event(svc.db, svc.storage, status="recording")
    assert client.get(f"/api/events/{recording.id}/video").status_code == 404
    assert client.head(f"/api/events/{recording.id}/download").status_code == 404
    svc.storage.abs_path(event.rel_path).unlink()
    resp = client.get(f"/api/events/{event.id}/video")
    assert resp.status_code == 404 and "missing on disk" in resp.json()["detail"]


def test_delete_event_endpoint_and_busy_protection(api):
    client, svc = api["client"], api["svc"]
    event = create_ready_event(svc.db, svc.storage, telegram_status=dbm.TG_SENT)
    path = svc.storage.abs_path(event.rel_path)
    resp = client.delete(f"/api/events/{event.id}", headers=H)
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["status"]["events_total"] == 0
    assert not path.exists() and svc.db.get(event.id) is None
    assert client.delete(f"/api/events/{event.id}", headers=H).status_code == 404

    uploading = create_ready_event(svc.db, svc.storage, telegram_status=dbm.TG_SENDING)
    resp = client.delete(f"/api/events/{uploading.id}", headers=H)
    assert resp.status_code == 409 and "upload" in resp.json()["detail"].lower()
    assert svc.storage.abs_path(uploading.rel_path).is_file() and svc.db.get(uploading.id) is not None

    recording = create_ready_event(svc.db, svc.storage, status="recording")
    resp = client.delete(f"/api/events/{recording.id}", headers=H)
    assert resp.status_code == 409
    assert svc.storage.abs_path(recording.rel_path).is_file()
    assert client.delete("/api/events/424242", headers=H).status_code == 404


def test_resend_telegram_endpoint_guards_and_success(api):
    client, svc, mock = api["client"], api["svc"], api["mock"]
    failed = create_ready_event(svc.db, svc.storage, telegram_status=dbm.TG_FAILED)
    # Disabled -> 409, regardless of event state.
    resp = client.post(f"/api/events/{failed.id}/telegram", headers=H)
    assert resp.status_code == 409 and "Enable Telegram" in resp.json()["detail"]
    # Enabled but missing credentials -> 409.
    client.put(
        "/api/settings",
        json={"telegram_enabled": True, "telegram_bot_token": "", "clear_telegram_token": True, "telegram_chat_id": ""},
        headers=H,
    )
    resp = client.post(f"/api/events/{failed.id}/telegram", headers=H)
    assert resp.status_code == 409 and "Configure" in resp.json()["detail"]
    # Configure real (mock) credentials and enable.
    client.put(
        "/api/settings",
        json={"telegram_enabled": True, "telegram_bot_token": mock.token, "telegram_chat_id": "-1005550001"},
        headers=H,
    )
    assert svc.db.get(failed.id).telegram_status == dbm.TG_FAILED  # still not auto-sent

    # Event currently being uploaded -> 409 (double-send protection).
    sending = create_ready_event(svc.db, svc.storage, telegram_status=dbm.TG_SENDING)
    resp = client.post(f"/api/events/{sending.id}/telegram", headers=H)
    assert resp.status_code == 409 and "already being uploaded" in resp.json()["detail"]
    # Unknown / non-ready / missing file -> 404 / 404 / 409.
    assert client.post("/api/events/987654/telegram", headers=H).status_code == 404
    recording = create_ready_event(svc.db, svc.storage, status="recording")
    assert client.post(f"/api/events/{recording.id}/telegram", headers=H).status_code == 404
    missing = create_ready_event(svc.db, svc.storage, telegram_status=dbm.TG_FAILED)
    svc.storage.abs_path(missing.rel_path).unlink()
    resp = client.post(f"/api/events/{missing.id}/telegram", headers=H)
    assert resp.status_code == 409 and "missing on disk" in resp.json()["detail"]

    # Success: failed event is requeued and uploaded by the worker.
    resp = client.post(f"/api/events/{failed.id}/telegram", headers=H)
    assert resp.status_code == 200 and resp.json()["ok"] is True
    assert wait_until(lambda: svc.db.get(failed.id).telegram_status == dbm.TG_SENT, 8)
    assert mock.counts.get("sendVideo") == 1
    assert mock.token not in resp.text
    assert any("queued for resend" in a["message"] for a in svc.activity.recent(30))


# ------------------------------------------------------------- storage & misc
def test_storage_cleanup_endpoint_removes_expired_events(api):
    client, svc = api["client"], api["svc"]
    old = create_ready_event(svc.db, svc.storage, started_at=time.time() - 30 * 86400)
    fresh = create_ready_event(svc.db, svc.storage)
    old_path = svc.storage.abs_path(old.rel_path)
    resp = client.post("/api/storage/cleanup", headers=H)
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["result"]["removed"] == 1
    assert body["storage"]["recordings_count"] == 1
    assert not old_path.exists() and svc.db.get(old.id) is None
    assert svc.db.get(fresh.id) is not None


def test_shutdown_endpoint_requires_callback_and_invokes_it(api):
    client, app = api["client"], api["app"]
    resp = client.post("/api/system/shutdown", headers=H)
    assert resp.status_code == 501 and "run.py" in resp.json()["detail"]

    called: list[float] = []
    app.state.request_shutdown = lambda: called.append(time.time())
    resp = client.post("/api/system/shutdown", headers=H)
    assert resp.status_code == 200 and resp.json()["ok"] is True
    assert wait_until(lambda: len(called) == 1, 3)


def test_status_reports_system_information(api):
    client = api["client"]
    status = client.get("/api/status").json()
    for key in (
        "monitoring", "state", "motion_status", "camera", "motion", "recording", "telegram",
        "storage", "activity", "events_total", "uptime_seconds", "version", "first_run",
        "encoder", "server_time", "cooldown_remaining", "pre_roll_seconds", "post_motion_seconds",
    ):
        assert key in status, key
    assert status["monitoring"] is False and status["state"] == "idle"
    assert status["first_run"] is False
    assert status["events_total"] == 0
    assert status["telegram"]["configured"] is True and status["telegram"]["enabled"] is False
    assert status["telegram"]["worker_alive"] is True
    assert status["camera"]["state"] == "stopped"
    assert isinstance(status["activity"], list) and len(status["activity"]) >= 1
    assert status["activity"][0]["message"].startswith("Local Surveillance v")
    assert status["storage"]["recordings_count"] == 0
    assert status["encoder"]["encoder"] in ("libx264", "mp4v")
    assert "telegram_bot_token" not in str(status)
