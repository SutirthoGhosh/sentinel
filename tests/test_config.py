"""Settings management, validation and .env persistence tests."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from app.config import Settings, SettingsError, SettingsManager, render_env

from .helpers import ROOT, write_env


def test_first_run_creates_env_from_example(tmp_path):
    shutil.copyfile(ROOT / ".env.example", tmp_path / ".env.example")
    mgr = SettingsManager(tmp_path)
    assert (tmp_path / ".env").is_file()
    s = mgr.get()
    assert s.server_host == "127.0.0.1" and s.server_port == 8000
    assert s.camera_index == -1 and s.camera_width == 1280 and s.camera_fps == 20
    assert s.post_motion_seconds == 10.0 and s.pre_roll_seconds == 3.0
    assert s.max_recording_seconds == 120.0
    assert s.telegram_enabled is False and s.telegram_bot_token == ""
    public = mgr.to_public_dict(s)
    assert public["telegram_token_configured"] is False
    assert "telegram_bot_token" not in public


def test_loads_values_and_falls_back_on_invalid_entries(tmp_path):
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "CAMERA_INDEX=1",
                "CAMERA_WIDTH=640",
                "CAMERA_HEIGHT=480",
                "CAMERA_FPS=not-a-number",
                "MOTION_SENSITIVITY=999",
                "MOTION_ENABLED=no",
                "POST_MOTION_SECONDS=7.5",
                "TELEGRAM_BOT_TOKEN=123456:ABC-token",
                "TELEGRAM_CHAT_ID=-100999",
                "TELEGRAM_ENABLED=yes",
                "SERVER_PORT=80",
            ]
        ),
        encoding="utf-8",
    )
    s = SettingsManager(tmp_path).get()
    assert s.camera_index == 1 and s.camera_width == 640 and s.camera_height == 480
    assert s.camera_fps == 20  # invalid -> default
    assert s.motion_sensitivity == 55  # out of range -> default
    assert s.motion_enabled is False
    assert s.post_motion_seconds == 7.5
    assert s.telegram_enabled is True
    assert s.telegram_bot_token == "123456:ABC-token" and s.telegram_chat_id == "-100999"
    assert s.server_port == 8000  # below allowed range -> default


def test_update_persists_and_keeps_snapshots_immutable(tmp_path):
    mgr = SettingsManager(tmp_path)
    old = mgr.get()
    prev, new = mgr.update(
        {
            "motion_sensitivity": 80,
            "post_motion_seconds": 12.5,
            "max_recording_seconds": 90,
            "camera_index": 1,
            "telegram_enabled": True,
            "telegram_bot_token": "  999999:TOKEN-value  ",
            "telegram_chat_id": " -100123 ",
        }
    )
    assert old is prev and old.motion_sensitivity == 55
    assert new.motion_sensitivity == 80 and new.post_motion_seconds == 12.5
    assert new.telegram_bot_token == "999999:TOKEN-value"  # whitespace stripped
    assert new.telegram_chat_id == "-100123"

    text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "MOTION_SENSITIVITY=80" in text
    assert "TELEGRAM_BOT_TOKEN=999999:TOKEN-value" in text
    assert "TELEGRAM_ENABLED=true" in text

    reloaded = SettingsManager(tmp_path)
    assert reloaded.get() == new
    public = reloaded.to_public_dict()
    assert public["telegram_token_configured"] is True
    assert "telegram_bot_token" not in public
    assert "TOKEN-value" not in str(public)


def test_blank_token_keeps_existing_and_clear_token_removes_it(tmp_path):
    mgr = SettingsManager(tmp_path)
    mgr.update({"telegram_bot_token": "111:AAA", "telegram_chat_id": "42"})
    _, same = mgr.update({"telegram_bot_token": "", "telegram_chat_id": "43"})
    assert same.telegram_bot_token == "111:AAA" and same.telegram_chat_id == "43"
    _, cleared = mgr.update({"clear_telegram_token": True})
    assert cleared.telegram_bot_token == ""
    assert "TELEGRAM_BOT_TOKEN=\n" in (tmp_path / ".env").read_text(encoding="utf-8")


def test_update_rejects_invalid_values_without_touching_env(tmp_path):
    mgr = SettingsManager(tmp_path)
    before = (tmp_path / ".env").read_text(encoding="utf-8")
    bad_payloads = [
        {"motion_sensitivity": 0},
        {"motion_sensitivity": 101},
        {"motion_sensitivity": "abc"},
        {"post_motion_seconds": 0},
        {"camera_index": -2},
        {"camera_fps": 4},
        {"retention_days": 0},
        {"server_port": 9000},  # cannot be changed at runtime
        {"unknown_setting": 1},
        {"motion_enabled": "maybe"},
        {"clear_telegram_token": "yes"},  # ignored, but nothing else changes
    ]
    for payload in bad_payloads[:-1]:
        with pytest.raises(SettingsError):
            mgr.update(payload)
        assert mgr.get() == Settings()
        assert (tmp_path / ".env").read_text(encoding="utf-8") == before
    # clear_telegram_token must be exactly True to take effect
    old, new = mgr.update({"clear_telegram_token": "yes"})
    assert old == new


def test_render_env_round_trips_special_characters(tmp_path):
    original = Settings(
        telegram_chat_id="@my channel",
        telegram_bot_token="1:abc",
        ffmpeg_path=r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        motion_enabled=False,
    )
    env_file = tmp_path / ".env"
    env_file.write_text(render_env(original), encoding="utf-8")
    loaded = SettingsManager(tmp_path).get()
    assert loaded.telegram_chat_id == "@my channel"
    assert loaded.ffmpeg_path == r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"
    assert loaded.motion_enabled is False
    assert loaded.telegram_bot_token == "1:abc"
