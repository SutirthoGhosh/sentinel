"""Telegram client tests against a local mock of the Bot API."""

from __future__ import annotations

import socket
import time
from pathlib import Path

import pytest

from app.telegram import (
    TelegramClient,
    TelegramError,
    build_caption,
    format_duration,
    sanitize,
)

from .mock_telegram import MockTelegram


@pytest.fixture()
def mock():
    server = MockTelegram()
    try:
        yield server
    finally:
        server.close()


def make_client(mock, sleeps=None):
    def fake_sleep(seconds):
        if sleeps is not None:
            sleeps.append(seconds)

    return TelegramClient(api_base=mock.base_url, sleep=fake_sleep)


def make_video(tmp_path: Path, marker: bytes = b"ENDMARKER-12345") -> Path:
    path = tmp_path / "motion_20261224_120000.mp4"
    payload = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048 + marker
    path.write_bytes(payload)
    return path


def test_sanitize_removes_token_variants():
    token = "123456:AAH-secret_token"
    text = f"POST https://api.telegram.org/bot{token}/sendVideo failed ({token})"
    cleaned = sanitize(text, token)
    assert token not in cleaned
    assert "[redacted]" in cleaned


def test_format_duration():
    assert format_duration(0) == "0.0 s"
    assert format_duration(13.24) == "13.2 s"
    assert format_duration(75) == "1 min 15 s"
    assert format_duration(3725) == "1 h 02 min 05 s"


def test_caption_contains_alert_details_and_escapes_html():
    caption = build_caption(
        started_at=time.mktime((2026, 12, 24, 14, 3, 21, 0, 0, -1)),
        duration_sec=13.2,
        camera="USB <Cam> & Co",
        width=1280,
        height=720,
        fps=20,
        filename="motion_20261224_140318.mp4",
        size_bytes=3 * 1024 * 1024,
    )
    assert "🚨 <b>Motion Detected!</b>" in caption
    assert "24 Dec 2026, 14:03:21" in caption
    assert "13.2 s" in caption
    assert "USB &lt;Cam&gt; &amp; Co" in caption
    assert "1280×720 @ 20 fps" in caption
    assert "Status:" in caption
    assert len(caption) <= 1024


def test_verify_success_sends_test_message(mock):
    client = make_client(mock)
    result = client.verify(mock.token, "-1001234567890")
    assert result["ok"] is True
    assert result["bot_username"] == "surveillance_test_bot"
    assert result["error"] is None
    assert mock.methods() == ["getMe", "sendMessage"]
    assert mock.token not in str(result)


def test_verify_bad_token_fails_without_leaking_token(mock):
    client = make_client(mock)
    bad = "999999:WRONG_SECRET_TOKEN"
    result = client.verify(bad, "12345")
    assert result["ok"] is False
    assert "401" in result["error"]
    assert bad not in result["error"]
    assert mock.methods() == ["getMe"]  # no test message sent with a bad token


def test_verify_missing_credentials(mock):
    client = make_client(mock)
    assert client.verify("", "1")["ok"] is False
    assert client.verify(mock.token, "")["ok"] is False
    assert mock.requests == []


def test_verify_reports_chat_not_found(mock):
    mock.deny["sendMessage"] = (400, "Bad Request: chat not found")
    client = make_client(mock)
    result = client.verify(mock.token, "12345")
    assert result["ok"] is False
    assert "chat not found" in result["error"]
    assert result["bot_username"] == "surveillance_test_bot"


def test_send_video_uploads_real_multipart_file(mock, tmp_path):
    client = make_client(mock)
    video = make_video(tmp_path)
    result = client.send_video(
        mock.token,
        "-1001234567890",
        video,
        "🚨 <b>Motion Detected!</b>\nDuration: 13.2 s",
        duration=13.2,
        width=1280,
        height=720,
    )
    assert result["message_id"] == 42
    assert mock.methods() == ["sendVideo"]
    request = mock.last()
    assert request["path"] == f"/bot{mock.token}/sendVideo"
    assert request["content_type"].startswith("multipart/form-data; boundary=")
    body = request["body"]
    assert b'name="video"; filename="motion_20261224_120000.mp4"' in body
    assert b"Content-Type: video/mp4" in body
    assert b"ftypmp42" in body and b"ENDMARKER-12345" in body  # full file content
    assert b'name="chat_id"' in body and b"-1001234567890" in body
    assert b'name="supports_streaming"' in body and b"true" in body
    assert b'name="duration"' in body and b"13" in body
    assert b'name="width"' in body and b"1280" in body
    assert b'name="height"' in body and b"720" in body
    assert b"Motion Detected!" in body
    assert b'name="parse_mode"' in body and b"HTML" in body


def test_send_video_retries_server_errors_with_full_file(mock, tmp_path):
    mock.fail_next_send_video = 2
    sleeps: list[float] = []
    client = make_client(mock, sleeps)
    video = make_video(tmp_path, marker=b"TAIL-MARKER-XYZ")
    result = client.send_video(mock.token, "12345", video, "caption")
    assert result["message_id"] == 42
    assert mock.counts["sendVideo"] == 3
    assert len(sleeps) == 2
    assert all(b"TAIL-MARKER-XYZ" in r["body"] for r in mock.requests)  # rewind works


def test_send_video_gives_up_after_three_server_errors(mock, tmp_path):
    mock.fail_next_send_video = 5
    client = make_client(mock, [])
    video = make_video(tmp_path)
    with pytest.raises(TelegramError) as info:
        client.send_video(mock.token, "12345", video, "caption")
    assert "500" in str(info.value)
    assert info.value.transient is True
    assert mock.counts["sendVideo"] == 3


def test_send_video_retries_rate_limit(mock, tmp_path):
    mock.rate_limit_next = 1
    sleeps: list[float] = []
    client = make_client(mock, sleeps)
    video = make_video(tmp_path)
    result = client.send_video(mock.token, "12345", video, "caption")
    assert result["message_id"] == 42
    assert mock.counts["sendVideo"] == 2
    assert sleeps and sleeps[0] == 1.0  # honours retry_after


def test_send_video_retries_dropped_connection(mock, tmp_path):
    mock.fail_next_connect = 1
    client = make_client(mock, [])
    video = make_video(tmp_path)
    result = client.send_video(mock.token, "12345", video, "caption")
    assert result["message_id"] == 42
    assert mock.counts["sendVideo"] == 2


def test_send_video_does_not_retry_bad_request_and_hides_token(mock, tmp_path):
    mock.deny["sendVideo"] = (400, f"Bad Request: token {mock.token} cannot post messages")
    client = make_client(mock, [])
    video = make_video(tmp_path)
    with pytest.raises(TelegramError) as info:
        client.send_video(mock.token, "12345", video, "caption")
    message = str(info.value)
    assert "400" in message
    assert mock.token not in message
    assert "[redacted]" in message
    assert mock.counts["sendVideo"] == 1  # 4xx errors are not retried


def test_send_video_connection_failure_hides_token(tmp_path):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()  # nothing listens on this port now
    token = "777777:SECRET-TOKEN-VALUE"
    client = TelegramClient(api_base=f"http://127.0.0.1:{port}", sleep=lambda s: None)
    video = make_video(tmp_path)
    with pytest.raises(TelegramError) as info:
        client.send_video(token, "12345", video, "caption")
    assert token not in str(info.value)
    assert info.value.transient is True


def test_send_video_rejects_files_over_telegram_limit(mock, tmp_path):
    client = make_client(mock)
    big = tmp_path / "big.mp4"
    with big.open("wb") as handle:
        handle.truncate(51 * 1024 * 1024)  # sparse file, no real disk usage
    with pytest.raises(TelegramError) as info:
        client.send_video(mock.token, "12345", big, "caption")
    assert "50 MB" in str(info.value)
    assert mock.requests == []  # rejected before uploading anything
