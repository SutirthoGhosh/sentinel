"""End-to-end pipeline tests with the synthetic camera and the mock Telegram API.

These tests run the real capture thread, motion detector (MOG2), FFmpeg
recording engine, SQLite history, FastAPI endpoints and notification worker.
They are marked ``slow`` because real time has to pass for motion/grace/cooldown.
"""

from __future__ import annotations

import contextlib
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import database as dbm
from app.api import create_app
from app.recorder import validate_video
from app.telegram import TelegramClient

from .helpers import H, SyntheticCamera, wait_until, write_env
from .mock_telegram import MockTelegram

pytestmark = pytest.mark.slow


@contextlib.contextmanager
def pipeline(tmp_path: Path, mock: MockTelegram, ctrl: SyntheticCamera, **env):
    values = {
        "PRE_ROLL_SECONDS": "1",
        "POST_MOTION_SECONDS": "1.5",
        "MAX_RECORDING_SECONDS": "5",
        "MOTION_COOLDOWN_SECONDS": "1.5",
        "TELEGRAM_ENABLED": "false",
    }
    values.update({k: str(v) for k, v in env.items()})
    write_env(tmp_path, values)
    app = create_app(
        tmp_path,
        source_factory=ctrl.factory,
        telegram_client=TelegramClient(api_base=mock.base_url, sleep=lambda s: None),
        auto_start=False,
        static_dir=tmp_path / "no-static-dir",
        camera_retry_interval=0.1,
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield {"client": client, "svc": app.state.services, "ctrl": ctrl, "mock": mock}


def status(client) -> dict:
    resp = client.get("/api/status")
    assert resp.status_code == 200
    return resp.json()


def start_monitoring(client, *, width: int = 480, height: int = 360, fps: int = 15) -> dict:
    resp = client.post(
        "/api/monitoring/start",
        json={
            "camera_index": 0,
            "camera_width": width,
            "camera_height": height,
            "camera_fps": fps,
            "motion_enabled": True,
        },
        headers=H,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["status"]


def wait_for_active(client, timeout: float = 5.0) -> dict:
    """Wait until the monitor is recording; returns the active status."""
    holder: dict = {}

    def active() -> bool:
        st = status(client)
        holder["status"] = st
        return bool(st["recording"]["active"])

    assert wait_until(active, timeout=timeout), holder.get("status")
    return holder["status"]


def assert_valid_recording(svc, ev, *, expect_width: int = 480, expect_height: int = 360) -> None:
    path = svc.storage.abs_path(ev.rel_path)
    assert path.is_file(), ev.rel_path
    assert ev.size_bytes == path.stat().st_size
    assert ev.filename == path.name and ev.rel_path.startswith("recordings/")
    # Path layout: recordings/YYYY-MM-DD/motion_HHMMSS[_NN].mp4
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", ev.rel_path.split("/")[1])
    assert re.fullmatch(r"motion_\d{6}(_\d{2})?\.mp4", ev.filename)
    assert ev.rel_path == time.strftime(
        "recordings/%Y-%m-%d/", time.localtime(ev.started_at)
    ) + ev.filename
    ok, width, height, duration = validate_video(path)
    assert ok, f"{ev.filename} is not a valid video"
    assert (width, height) == (expect_width, expect_height)
    assert duration == pytest.approx(ev.duration_sec, abs=0.35)
    assert ev.ended_at is not None
    assert ev.ended_at == pytest.approx(ev.started_at + ev.duration_sec, abs=0.05)
    assert 0.0 < ev.duration_sec < 60
    assert ev.size_bytes > 1000


# ---------------------------------------------------------------------------
# 1. Motion -> recording -> event -> cooldown
# ---------------------------------------------------------------------------
def test_brief_motion_records_preroll_motion_and_post_motion_grace(tmp_path):
    mock, ctrl = MockTelegram(), SyntheticCamera()
    try:
        with pipeline(
            tmp_path, mock, ctrl,
            PRE_ROLL_SECONDS="1", POST_MOTION_SECONDS="1.5", MAX_RECORDING_SECONDS="5",
            MOTION_COOLDOWN_SECONDS="1.5",
        ) as env:
            client, svc = env["client"], env["svc"]
            st = start_monitoring(client)
            assert st["monitoring"] is True
            assert ctrl.opens == 1

            # Let the detector warm up (12 frames) and the pre-roll buffer fill.
            time.sleep(2.0)
            st = status(client)
            assert st["state"] == "idle" and st["motion"]["enabled"] is True
            assert st["recording"]["active"] is False

            motion_started = time.monotonic()
            ctrl.motion = True
            states_motion: set[str] = set()
            saw_motion_flag = False
            elapsed_seen: list[float] = []
            # Poll until the recording has started.
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                st = status(client)
                states_motion.add(st["state"])
                saw_motion_flag = saw_motion_flag or st["motion_detected"] is True
                elapsed_seen.append(st["recording"]["elapsed"])
                if st["recording"]["active"]:
                    break
                time.sleep(0.04)
            else:
                pytest.fail(f"recording did not start; status={st}")
            assert "motion" in states_motion and saw_motion_flag
            assert st["state"] == "motion" and st["motion_detected"] is True
            assert st["recording"]["event_id"] is not None
            event_id = st["recording"]["event_id"]

            # Keep moving for ~0.9 s in total, then stop and observe the grace period.
            while time.monotonic() - motion_started < 0.9:
                st = status(client)
                elapsed_seen.append(st["recording"]["elapsed"])
                time.sleep(0.04)
            ctrl.motion = False

            saw_recording_state = False
            saw_countdown = False
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and svc.db.get(event_id).status != dbm.STATUS_READY:
                st = status(client)
                if st["recording"]["active"]:
                    elapsed_seen.append(st["recording"]["elapsed"])
                    if st["state"] == "recording":
                        saw_recording_state = True
                        remaining = st["recording"]["post_motion_remaining"]
                        if remaining is not None and 0.0 < remaining <= 1.6:
                            saw_countdown = True
                time.sleep(0.04)
            assert saw_recording_state, "post-motion grace state was never reported"
            assert saw_countdown, "post_motion_remaining countdown was never reported"
            assert max(elapsed_seen) > min(elapsed_seen) >= 0.0
            assert max(elapsed_seen) > 0.5

            ev = svc.db.get(event_id)
            assert ev is not None and ev.status == dbm.STATUS_READY
            assert_valid_recording(svc, ev)
            # Real duration: ~1 s pre-roll + ~0.9 s motion + 1.5 s grace (+ trigger latency).
            assert 2.7 <= ev.duration_sec <= 4.6, ev.duration_sec
            assert ev.fps == 15.0 and ev.camera == "Camera 0" and ev.trigger == "motion"
            assert ev.telegram_status == dbm.TG_DISABLED and ev.telegram_error is None

            # After finalizing, the monitor enters cooldown and then returns to idle.
            assert wait_until(lambda: status(client)["state"] == "cooldown", 2.0)
            st = status(client)
            assert st["recording"]["active"] is False
            assert 0.0 < st["cooldown_remaining"] <= 1.5
            assert wait_until(lambda: status(client)["state"] == "idle", 3.0)
            assert status(client)["events_total"] == 1

            # The finished recording is served by the history API with byte ranges.
            listing = client.get("/api/events").json()
            assert listing["total"] == 1
            item = listing["items"][0]
            assert item["id"] == event_id and item["camera"] == "Camera 0"
            assert item["telegram_status"] == dbm.TG_DISABLED
            # Disabled alerts can be sent manually later (once Telegram is enabled) or deleted.
            assert item["can_delete"] is True and item["can_resend"] is True
            video = client.get(item["video_url"])
            assert video.status_code == 200 and video.headers["content-type"] == "video/mp4"
            assert video.content == svc.storage.abs_path(ev.rel_path).read_bytes()
            part = client.get(item["video_url"], headers={"Range": "bytes=0-99"})
            assert part.status_code == 206 and len(part.content) == 100
            assert any("Recording saved" in a["message"] and "motion ended" in a["message"] for a in status(client)["activity"])
            assert mock.requests == []  # Telegram disabled

            resp = client.post("/api/monitoring/stop", headers=H)
            assert resp.status_code == 200 and ctrl._open_sources == 0
    finally:
        mock.close()


# ---------------------------------------------------------------------------
# 2. Telegram alert end-to-end through the recording pipeline
# ---------------------------------------------------------------------------
def test_motion_recording_sends_telegram_alert_once(tmp_path):
    mock, ctrl = MockTelegram(), SyntheticCamera()
    try:
        with pipeline(
            tmp_path, mock, ctrl,
            PRE_ROLL_SECONDS="0.5", POST_MOTION_SECONDS="1", MAX_RECORDING_SECONDS="5",
            MOTION_COOLDOWN_SECONDS="0.5",
            TELEGRAM_ENABLED="true", TELEGRAM_BOT_TOKEN=mock.token, TELEGRAM_CHAT_ID="-1007778889",
        ) as env:
            client, svc = env["client"], env["svc"]
            start_monitoring(client)
            time.sleep(2.0)
            ctrl.motion = True
            time.sleep(0.6)
            ctrl.motion = False

            assert wait_until(lambda: svc.db.count_ready() == 1, 7), "recording was not saved"
            ev = svc.db.list_ready()[0]
            # The finalizer sets 'pending'; the worker picks it up and uploads it.
            assert wait_until(lambda: svc.db.get(ev.id).telegram_status == dbm.TG_SENT, 10), svc.db.get(ev.id)
            assert wait_until(lambda: mock.counts.get("sendVideo") == 1, 2)
            time.sleep(0.4)
            assert mock.counts.get("sendVideo") == 1  # never duplicated
            assert mock.counts.get("getMe", 0) == 0 and mock.counts.get("sendMessage", 0) == 0

            saved = svc.db.get(ev.id)
            assert saved.telegram_sent_at is not None and saved.telegram_error is None
            assert_valid_recording(svc, saved)

            request = mock.last()
            assert request["path"] == f"/bot{mock.token}/sendVideo"
            assert request["content_type"].startswith("multipart/form-data; boundary=")
            body = request["body"]
            for field in (b"chat_id", b"-1007778889", b"parse_mode", b"HTML", b"supports_streaming",
                          b"duration", b"width", b"height", b"video", b"video/mp4"):
                assert field in body, field
            # The alert contains the required details...
            for text in ("Motion Detected!", "Date:", "Duration:", "Status:", "Camera:", "File:"):
                assert text.encode() in body, text
            assert saved.filename.encode() in body
            # ...and the complete, playable video file.
            payload = svc.storage.abs_path(saved.rel_path).read_bytes()
            assert payload[:8] == b"\x00\x00\x00\x18ftypmp42" or b"ftyp" in payload[:16]
            assert payload in body
            assert mock.token.encode() not in body

            item = client.get("/api/events").json()["items"][0]
            assert item["telegram_status"] == dbm.TG_SENT
            assert item["can_resend"] is True and item["can_delete"] is True

            st = status(client)
            assert st["telegram"]["worker_alive"] is True
            assert st["telegram"]["busy"] is False
            assert st["telegram"]["last_sent_at"] is not None
            assert st["telegram"]["last_error"] is None
            assert any("Telegram alert sent" in a["message"] for a in st["activity"])
            # No API response or activity entry leaks the token.
            for resp in (client.get("/api/events"), client.get("/api/status"), client.get("/api/settings")):
                assert mock.token not in resp.text
            assert mock.token not in str(st["activity"])
    finally:
        mock.close()


def test_telegram_enabled_without_credentials_marks_recording_failed(tmp_path):
    mock, ctrl = MockTelegram(), SyntheticCamera()
    try:
        with pipeline(
            tmp_path, mock, ctrl,
            PRE_ROLL_SECONDS="0.5", POST_MOTION_SECONDS="1", MAX_RECORDING_SECONDS="5",
            TELEGRAM_ENABLED="true", TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="",
        ) as env:
            client, svc = env["client"], env["svc"]
            start_monitoring(client)
            time.sleep(2.0)
            ctrl.motion = True
            time.sleep(0.5)
            ctrl.motion = False
            assert wait_until(lambda: svc.db.count_ready() == 1, 7)
            ev = svc.db.list_ready()[0]
            assert ev.telegram_status == dbm.TG_FAILED
            assert "bot token or chat ID is missing" in (ev.telegram_error or "")
            time.sleep(0.4)
            assert mock.requests == []
            st = status(client)
            assert any("Telegram alert not sent" in a["message"] for a in st["activity"])
            assert st["telegram"]["configured"] is False
    finally:
        mock.close()


# ---------------------------------------------------------------------------
# 3. Continuous motion is split at max duration without losing footage
# ---------------------------------------------------------------------------
def test_continuous_motion_splits_recording_at_max_duration(tmp_path):
    mock, ctrl = MockTelegram(), SyntheticCamera()
    try:
        with pipeline(
            tmp_path, mock, ctrl,
            PRE_ROLL_SECONDS="1", POST_MOTION_SECONDS="1.5", MAX_RECORDING_SECONDS="5",
            MOTION_COOLDOWN_SECONDS="0.5",
        ) as env:
            client, svc = env["client"], env["svc"]
            start_monitoring(client)
            time.sleep(2.0)
            started = time.monotonic()
            ctrl.motion = True

            # First segment must be finalized at max duration while motion continues.
            assert wait_until(lambda: svc.db.count_ready() >= 1, 8.5), "first segment was not finalized"
            assert time.monotonic() - started < 6.5
            first = svc.db.list_ready(limit=10)[-1]  # oldest ready = first segment
            assert 4.8 <= first.duration_sec <= 5.7, first.duration_sec
            assert_valid_recording(svc, first)

            # Let motion continue a little longer, then stop.  Stopping at 6.4 s
            # leaves the second segment below max duration so exactly two are produced.
            while time.monotonic() - started < 6.4:
                time.sleep(0.05)
            ctrl.motion = False

            assert wait_until(lambda: svc.db.count_ready() >= 2, 8.0), "second segment was not finalized"
            events = sorted(svc.db.list_ready(limit=10), key=lambda e: e.started_at)
            assert len(events) == 2, [(e.id, e.duration_sec) for e in events]
            first, second = events
            assert first.id < second.id
            assert_valid_recording(svc, second)
            assert 2.5 <= second.duration_sec <= 5.7, second.duration_sec
            # The next segment begins immediately (its pre-roll overlaps the previous tail).
            assert second.started_at <= first.ended_at + 0.6
            assert second.started_at >= first.started_at + 3.0
            # Cooldown applies only after motion has ended; the monitor stays alive.
            assert wait_until(lambda: status(client)["state"] in ("cooldown", "idle"), 2.0)
            assert status(client)["monitoring"] is True
            assert ctrl.max_concurrent_open == 1
            assert status(client)["events_total"] == 2
    finally:
        mock.close()


# ---------------------------------------------------------------------------
# 4. Camera disconnect during a recording -> finalize -> reconnect -> record
# ---------------------------------------------------------------------------
def test_camera_disconnect_finalizes_recording_and_reconnects(tmp_path):
    mock, ctrl = MockTelegram(), SyntheticCamera()
    try:
        with pipeline(
            tmp_path, mock, ctrl,
            PRE_ROLL_SECONDS="0.5", POST_MOTION_SECONDS="1.5", MAX_RECORDING_SECONDS="5",
            MOTION_COOLDOWN_SECONDS="2",
        ) as env:
            client, svc = env["client"], env["svc"]
            start_monitoring(client)
            time.sleep(2.0)
            ctrl.motion = True
            st = wait_for_active(client)
            first_id = st["recording"]["event_id"]
            time.sleep(0.35)

            # Unplug the camera in the middle of an active recording.
            ctrl.camera_off = True
            assert wait_until(lambda: svc.db.get(first_id).status == dbm.STATUS_READY, 6.0)
            first = svc.db.get(first_id)
            assert_valid_recording(svc, first)
            assert first.duration_sec >= 0.3
            # Stream loss finalizes without cooldown and returns to idle while monitoring continues.
            assert wait_until(lambda: status(client)["state"] == "idle", 2.0)
            st = status(client)
            assert st["monitoring"] is True and st["recording"]["active"] is False
            assert st["cooldown_remaining"] == 0.0
            assert st["camera"]["state"] == "unavailable"
            assert wait_until(
                lambda: any("disconnected" in a["message"] for a in status(client)["activity"]), 2.0
            )
            assert any("camera disconnected" in a["message"] for a in status(client)["activity"])
            assert ctrl._open_sources == 0
            assert ctrl.max_concurrent_open == 1

            # Camera comes back: exactly one capture source may be open at any time.
            ctrl.motion = False
            ctrl.camera_off = False
            assert wait_until(
                lambda: status(client)["camera"]["state"] == "streaming" and ctrl.opens >= 2, 5.0
            )
            assert ctrl.max_concurrent_open == 1
            assert status(client)["monitoring"] is True

            # After warm-up + pre-roll, motion detection works again.
            time.sleep(2.0)
            ctrl.motion = True
            time.sleep(0.6)
            ctrl.motion = False
            assert wait_until(lambda: svc.db.count_ready() == 2, 7.0), "no recording after reconnect"
            second = svc.db.list_ready()[0]
            assert second.id != first.id
            assert_valid_recording(svc, second)
            assert ctrl.max_concurrent_open == 1
            assert status(client)["state"] in ("cooldown", "idle", "motion", "recording")
    finally:
        mock.close()


# ---------------------------------------------------------------------------
# 5. Stopping monitoring while recording finalizes the video
# ---------------------------------------------------------------------------
def test_stop_monitoring_finalizes_active_recording(tmp_path):
    mock, ctrl = MockTelegram(), SyntheticCamera()
    try:
        with pipeline(
            tmp_path, mock, ctrl,
            PRE_ROLL_SECONDS="1", POST_MOTION_SECONDS="10", MAX_RECORDING_SECONDS="30",
            MOTION_COOLDOWN_SECONDS="5",
        ) as env:
            client, svc = env["client"], env["svc"]
            start_monitoring(client)
            time.sleep(2.0)
            ctrl.motion = True
            st = wait_for_active(client)
            event_id = st["recording"]["event_id"]
            time.sleep(0.5)

            # Motion is still present and the 10 s grace period is far from over.
            resp = client.post("/api/monitoring/stop", headers=H)
            assert resp.status_code == 200, resp.text
            st = resp.json()["status"]
            assert st["monitoring"] is False and st["state"] == "idle"
            assert st["recording"]["active"] is False
            assert st["camera"]["state"] == "stopped"
            assert ctrl._open_sources == 0

            ev = svc.db.get(event_id)
            assert ev is not None and ev.status == dbm.STATUS_READY
            assert_valid_recording(svc, ev)
            # ~1 s pre-roll + 0.5 s of recording, NOT the 10 s post-motion grace.
            assert 1.0 <= ev.duration_sec <= 4.0, ev.duration_sec
            messages = [a["message"] for a in status(client)["activity"]]
            assert any("Recording saved" in m and "monitoring stopped" in m for m in messages)
            assert "Monitoring stopped" in messages
            assert ctrl.max_concurrent_open == 1
            ctrl.motion = False
    finally:
        mock.close()


# ---------------------------------------------------------------------------
# 6. Live setting changes: camera restart finalizes; disabling motion finalizes
# ---------------------------------------------------------------------------
def test_camera_reconfigure_restarts_pipeline_and_motion_disable_finalizes(tmp_path):
    mock, ctrl = MockTelegram(), SyntheticCamera()
    try:
        with pipeline(
            tmp_path, mock, ctrl,
            PRE_ROLL_SECONDS="1", POST_MOTION_SECONDS="1.5", MAX_RECORDING_SECONDS="5",
            MOTION_COOLDOWN_SECONDS="0.5",
        ) as env:
            client, svc = env["client"], env["svc"]
            start_monitoring(client, width=480, height=360)
            time.sleep(2.0)
            ctrl.motion = True
            st = wait_for_active(client)
            first_id = st["recording"]["event_id"]
            time.sleep(0.3)
            opens_before = ctrl.opens

            # Changing camera settings during a recording: finalize, restart camera once.
            resp = client.put("/api/settings", json={"camera_width": 640, "camera_height": 480}, headers=H)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["settings"]["camera_width"] == 640 and body["settings"]["camera_height"] == 480
            st = body["status"]
            assert st["monitoring"] is True
            assert st["camera"]["state"] == "streaming"
            assert st["camera"]["requested_width"] == 640 and st["camera"]["requested_height"] == 480
            assert ctrl.opens > opens_before
            assert ctrl.max_concurrent_open == 1

            first = svc.db.get(first_id)
            assert first is not None and first.status == dbm.STATUS_READY
            assert_valid_recording(svc, first)  # frames stay at the synthetic camera's real size
            messages = [a["message"] for a in status(client)["activity"]]
            assert any("Camera settings changed" in m for m in messages)
            assert any("Recording saved" in m and "camera settings changed" in m for m in messages)

            # Motion is still visible to the restarted camera: it warms up and starts event #2.
            assert wait_until(
                lambda: (lambda s: s["recording"]["active"] and s["recording"]["event_id"] != first_id)(status(client)),
                5.0,
            ), status(client)
            second_id = status(client)["recording"]["event_id"]
            opens_after_restart = ctrl.opens
            time.sleep(0.3)

            # Disabling motion detection while recording finalizes immediately, no cooldown.
            resp = client.put("/api/settings", json={"motion_enabled": False}, headers=H)
            assert resp.status_code == 200, resp.text
            ctrl.motion = False
            assert wait_until(lambda: svc.db.get(second_id).status == dbm.STATUS_READY, 5.0)
            second = svc.db.get(second_id)
            assert_valid_recording(svc, second)
            assert 0.0 < second.duration_sec < 4.5
            assert wait_until(lambda: status(client)["state"] == "idle", 2.0)
            st = status(client)
            assert st["monitoring"] is True and st["recording"]["active"] is False
            assert st["cooldown_remaining"] == 0.0
            assert st["motion"]["enabled"] is False and st["motion"]["configured_enabled"] is False
            assert st["camera"]["state"] == "streaming"
            assert ctrl.opens == opens_after_restart  # motion setting does not restart the camera
            messages = [a["message"] for a in status(client)["activity"]]
            assert any("Recording saved" in m and "motion detection disabled" in m for m in messages)

            # Re-arm and verify the next motion is recorded normally.
            resp = client.put("/api/settings", json={"motion_enabled": True}, headers=H)
            assert resp.status_code == 200
            assert resp.json()["settings"]["motion_enabled"] is True
            time.sleep(0.4)
            ctrl.motion = True
            time.sleep(0.6)
            ctrl.motion = False
            assert wait_until(lambda: svc.db.count_ready() == 3, 8.0), "motion was not recorded after re-arming"
            third = svc.db.list_ready()[0]
            assert third.id not in (first_id, second_id)
            assert_valid_recording(svc, third)
            assert ctrl.max_concurrent_open == 1
    finally:
        mock.close()
