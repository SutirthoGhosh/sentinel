"""Recording engine tests: encoder discovery, real FFmpeg sessions, timing and fallback."""

from __future__ import annotations

import time
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.camera import Frame, FrameHub
from app.recorder import (
    MAX_GAP_SECONDS,
    EncoderInfo,
    RecordingSession,
    build_ffmpeg_args,
    find_encoder,
    validate_video,
)


def make_frame(seq: int, ts: float, mono: float, *, width: int = 320, height: int = 240, shift: int = 0) -> Frame:
    img = np.zeros((height, width, 3), np.uint8)
    img[:] = (30 + (shift * 20) % 200, 60, 90)
    cv2.rectangle(img, (20 + shift * 10, 30), (120 + shift * 10, 150), (240, 240, 240), -1)
    cv2.putText(img, f"F{seq}", (20, height - 20), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    assert ok
    return Frame(seq=seq, ts=ts, mono=mono, jpeg=buf.tobytes(), width=width, height=height)


def publish_frame(hub: FrameHub, frame: Frame) -> int:
    raw = cv2.imdecode(np.frombuffer(frame.jpeg, np.uint8), cv2.IMREAD_COLOR)
    return hub.publish(frame.jpeg, raw, frame.ts, frame.mono)


def live_encoder() -> EncoderInfo:
    info = find_encoder()
    if not info.ffmpeg_available:
        pytest.skip("FFmpeg with libx264 is not available in this environment")
    return info


# ---------------------------------------------------------------- discovery
def test_find_encoder_prefers_ffmpeg_libx264_when_available():
    info = live_encoder()
    assert info.encoder == "libx264"
    assert info.ffmpeg and Path(info.ffmpeg).is_file()
    assert "libx264" in info.label


def test_find_encoder_ignores_invalid_configured_path():
    info = find_encoder(r"C:\definitely\not\a\real\ffmpeg.exe")
    assert info.encoder in ("libx264", "mp4v")


def test_find_encoder_falls_back_to_mp4v_without_ffmpeg(monkeypatch):
    monkeypatch.setattr("app.recorder.shutil.which", lambda name: None)
    monkeypatch.setattr("app.recorder._bundled_ffmpeg", lambda: None)
    info = find_encoder()
    assert info.encoder == "mp4v"
    assert info.ffmpeg_available is False
    assert info.ffmpeg is None
    assert "not found" in info.detail


def test_find_encoder_reports_ffmpeg_without_libx264(monkeypatch, tmp_path):
    fake = tmp_path / "ffmpeg-no-x264.exe"
    fake.write_bytes(b"")
    monkeypatch.setattr("app.recorder._run_encoders", lambda exe: "Encoders: mpeg4 h264_nvenc")
    monkeypatch.setattr("app.recorder.shutil.which", lambda name: None)
    monkeypatch.setattr("app.recorder._bundled_ffmpeg", lambda: None)
    info = find_encoder(str(fake))
    assert info.encoder == "mp4v"
    assert info.ffmpeg_available is False
    assert info.ffmpeg == str(fake)
    assert "no libx264" in info.detail


def test_build_ffmpeg_args_contains_expected_flags_and_bitrate_cap():
    args = build_ffmpeg_args("ffmpeg", 20, 120, "out.mp4")
    assert args[0] == "ffmpeg"
    assert args[-1] == "out.mp4"
    for flag in ("-f", "image2pipe", "-vcodec", "mjpeg", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart"):
        assert flag in args
    assert "-an" in args
    maxrate = args[args.index("-maxrate") + 1]
    assert maxrate.endswith("k")
    # 120 s max duration: ~1666 kbps, well below Telegram's 50 MB limit.
    kbps = int(maxrate[:-1])
    assert 600 <= kbps <= 2800
    assert kbps * 120 / 8 < 49 * 1024


def test_build_ffmpeg_args_short_recordings_are_rate_limited():
    args = build_ffmpeg_args("ffmpeg", 15, 5, "out.mp4")
    kbps = int(args[args.index("-maxrate") + 1][:-1])
    assert kbps <= 2800
    assert kbps * 5 / 8 < 49 * 1024


# ----------------------------------------------------------- real encoding
def test_ffmpeg_session_writes_valid_playable_video(tmp_path):
    encoder = live_encoder()
    hub = FrameHub(pre_roll_seconds=1.0, fps=15)
    hub.configure(1.0, 15)
    hub.reset()

    base_mono = 5000.0
    base_wall = time.time() - 2.0
    for i in range(8):
        publish_frame(hub, make_frame(i + 1, base_wall + i / 15, base_mono + i / 15, shift=i))

    pre_roll = hub.last_frames(8)
    part = tmp_path / "motion.part.mp4"
    final = tmp_path / "motion.mp4"
    session = RecordingSession(
        hub=hub,
        encoder=encoder,
        fps=15,
        pre_roll=pre_roll,
        part_path=part,
        final_path=final,
        width=320,
        height=240,
        max_duration=30,
    )
    session.start()
    for i in range(8, 16):
        publish_frame(hub, make_frame(i + 1, base_wall + i / 15, base_mono + i / 15, shift=i))
        time.sleep(0.03)

    result = session.stop_and_wait(timeout=30, wait_frames=False)
    assert result.ok, result.error
    assert result.encoder == "libx264"
    assert result.final_path == str(final)
    assert final.is_file() and final.stat().st_size > 2000
    assert not part.exists()
    assert 14 <= result.frames_written <= 18
    assert result.duration_sec == pytest.approx(result.frames_written / 15, abs=0.01)
    assert 0.9 <= result.duration_sec <= 1.3
    assert result.started_at == pytest.approx(base_wall, abs=0.01)
    assert result.ended_at == pytest.approx(result.started_at + result.duration_sec, abs=0.01)

    ok, width, height, duration = validate_video(final)
    assert ok and (width, height) == (320, 240)
    assert duration == pytest.approx(result.duration_sec, abs=0.25)

    cap = cv2.VideoCapture(str(final))
    try:
        assert cap.isOpened()
        assert cap.get(cv2.CAP_PROP_FPS) == pytest.approx(15.0, abs=0.2)
        read_ok, frame = cap.read()
        assert read_ok and frame.shape[:2] == (240, 320)
        data = final.read_bytes()
        assert data[4:8] == b"ftyp"  # faststart: moov is not required at the front, ftyp still first
    finally:
        cap.release()


def test_sparse_frames_are_retimed_by_duplicating_frames(tmp_path):
    encoder = live_encoder()
    hub = FrameHub(pre_roll_seconds=1.0, fps=15)
    hub.configure(1.0, 15)
    hub.reset()

    t0 = 8000.0
    wall = time.time() - 5.0
    publish_frame(hub, make_frame(1, wall, t0, shift=0))
    publish_frame(hub, make_frame(2, wall + 0.2, t0 + 0.2, shift=1))
    pre_roll = hub.last_frames(2)

    part = tmp_path / "sparse.part.mp4"
    final = tmp_path / "sparse.mp4"
    session = RecordingSession(
        hub=hub,
        encoder=encoder,
        fps=15,
        pre_roll=pre_roll,
        part_path=part,
        final_path=final,
        width=320,
        height=240,
        max_duration=60,
    )
    session.start()
    # Big gap: the camera only delivers another frame 0.8 s later.  The writer
    # must duplicate frames to preserve real time instead of speeding up.
    publish_frame(hub, make_frame(3, wall + 1.0, t0 + 1.0, shift=2))
    publish_frame(hub, make_frame(4, wall + 1.4, t0 + 1.4, shift=3))
    result = session.stop_and_wait(timeout=30, wait_frames=False)

    assert result.ok, result.error
    # Frames at t=0.0, 0.2, 1.0, 1.4 -> indices 0, 3, 15, 21 -> 22 frames total.
    assert result.frames_written == 22
    assert result.duration_sec == pytest.approx(22 / 15, abs=0.01)
    ok, _w, _h, duration = validate_video(final)
    assert ok
    assert duration == pytest.approx(result.duration_sec, abs=0.3)


def test_huge_gap_is_capped_to_max_gap(tmp_path):
    encoder = live_encoder()
    hub = FrameHub(pre_roll_seconds=1.0, fps=10)
    hub.configure(1.0, 10)
    hub.reset()

    t0 = 100.0
    publish_frame(hub, make_frame(1, time.time(), t0, shift=0))
    pre_roll = hub.last_frames(1)
    session = RecordingSession(
        hub=hub,
        encoder=encoder,
        fps=10,
        pre_roll=pre_roll,
        part_path=tmp_path / "gap.part.mp4",
        final_path=tmp_path / "gap.mp4",
        width=320,
        height=240,
        max_duration=60,
    )
    session.start()
    publish_frame(hub, make_frame(2, time.time() + 100, t0 + 100.0, shift=1))
    result = session.stop_and_wait(timeout=30, wait_frames=False)
    assert result.ok, result.error
    assert result.frames_written == 1 + int(10 * MAX_GAP_SECONDS) + 1


def test_session_without_any_frames_fails_cleanly(tmp_path):
    encoder = live_encoder()
    hub = FrameHub(pre_roll_seconds=1.0, fps=15)
    hub.configure(1.0, 15)
    hub.reset()
    part = tmp_path / "empty.part.mp4"
    final = tmp_path / "empty.mp4"
    session = RecordingSession(
        hub=hub,
        encoder=encoder,
        fps=15,
        pre_roll=[],
        part_path=part,
        final_path=final,
        width=320,
        height=240,
        max_duration=30,
    )
    session.start()
    result = session.stop_and_wait(timeout=30, wait_frames=False)
    assert result.ok is False
    assert "before any video frame" in (result.error or "")
    assert not final.exists() and not part.exists()


def test_broken_ffmpeg_binary_reports_error_and_cleans_up(tmp_path):
    bad = EncoderInfo(
        ffmpeg_available=True,
        ffmpeg=str(tmp_path / "missing-ffmpeg.exe"),
        encoder="libx264",
        label="broken",
    )
    hub = FrameHub(pre_roll_seconds=1.0, fps=15)
    hub.configure(1.0, 15)
    hub.reset()
    publish_frame(hub, make_frame(1, time.time(), 10.0, shift=0))
    pre_roll = hub.last_frames(1)
    part = tmp_path / "broken.part.mp4"
    final = tmp_path / "broken.mp4"
    session = RecordingSession(
        hub=hub,
        encoder=bad,
        fps=15,
        pre_roll=pre_roll,
        part_path=part,
        final_path=final,
        width=320,
        height=240,
        max_duration=30,
    )
    session.start()
    result = session.wait(timeout=20)
    assert result.ok is False
    assert result.error
    assert not final.exists() and not part.exists()


def test_opencv_mp4v_fallback_writes_valid_video(tmp_path):
    fallback = EncoderInfo(ffmpeg_available=False, ffmpeg=None, encoder="mp4v", label="OpenCV / MP4V")
    hub = FrameHub(pre_roll_seconds=1.0, fps=15)
    hub.configure(1.0, 15)
    hub.reset()
    base_mono = 2000.0
    wall = time.time() - 1.0
    publish_frame(hub, make_frame(1, wall, base_mono, shift=0))
    publish_frame(hub, make_frame(2, wall + 1 / 15, base_mono + 1 / 15, shift=1))
    pre_roll = hub.last_frames(2)
    part = tmp_path / "fallback.part.mp4"
    final = tmp_path / "fallback.mp4"
    session = RecordingSession(
        hub=hub,
        encoder=fallback,
        fps=15,
        pre_roll=pre_roll,
        part_path=part,
        final_path=final,
        width=320,
        height=240,
        max_duration=30,
    )
    session.start()
    for i in range(2, 10):
        publish_frame(hub, make_frame(i + 1, wall + i / 15, base_mono + i / 15, shift=i))
        time.sleep(0.02)
    result = session.stop_and_wait(timeout=30, wait_frames=False)
    assert result.ok, result.error
    assert result.encoder == "mp4v"
    assert final.is_file() and not part.exists()
    ok, width, height, duration = validate_video(final)
    assert ok and (width, height) == (320, 240)
    assert duration > 0.3


def test_validate_video_rejects_garbage_and_missing_files(tmp_path):
    assert validate_video(tmp_path / "nope.mp4") == (False, 0, 0, 0.0)
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"this is not a video" * 100)
    assert validate_video(junk) == (False, 0, 0, 0.0)


def test_live_frames_are_recorded_until_stop_sequence(tmp_path):
    """wait_frames=True includes frames up to the stop request, not later ones."""
    encoder = live_encoder()
    hub = FrameHub(pre_roll_seconds=1.0, fps=15)
    hub.configure(1.0, 15)
    hub.reset()
    t0 = 300.0
    wall = time.time()
    publish_frame(hub, make_frame(1, wall, t0, shift=0))
    session = RecordingSession(
        hub=hub,
        encoder=encoder,
        fps=15,
        pre_roll=hub.last_frames(1),
        part_path=tmp_path / "live.part.mp4",
        final_path=tmp_path / "live.mp4",
        width=320,
        height=240,
        max_duration=30,
    )
    session.start()
    for i in range(1, 5):
        publish_frame(hub, make_frame(i + 1, wall + i / 15, t0 + i / 15, shift=i))
    time.sleep(0.05)
    result = session.stop_and_wait(timeout=30, wait_frames=False)
    assert result.ok, result.error
    assert result.frames_written == 5
