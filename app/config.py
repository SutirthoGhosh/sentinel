"""Application settings stored in a local ``.env`` file.

All configuration (including Telegram credentials) lives in ``.env`` in the
project root.  The Telegram bot token is a write-only secret: it is never
returned by :meth:`Settings.to_public_dict`, logged, or sent to the browser.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, Callable

from dotenv import dotenv_values

log = logging.getLogger(__name__)


class SettingsError(ValueError):
    """Raised when a settings value is invalid or cannot be persisted."""


@dataclass(frozen=True)
class Settings:
    # Server (changes require a restart)
    server_host: str = "127.0.0.1"
    server_port: int = 8000
    # Camera
    camera_index: int = -1  # -1 = auto (prefer external USB camera)
    camera_width: int = 1280
    camera_height: int = 720
    camera_fps: int = 20
    # Monitoring
    auto_start: bool = True
    motion_enabled: bool = True
    motion_sensitivity: int = 55
    motion_min_area_percent: float = 0.6
    motion_confirm_frames: int = 5
    motion_cooldown_seconds: float = 10.0
    pre_roll_seconds: float = 3.0
    post_motion_seconds: float = 10.0
    max_recording_seconds: float = 120.0
    # Storage
    retention_days: int = 7
    max_storage_mb: int = 5000
    # Telegram
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # Misc
    ffmpeg_path: str = ""
    setup_dismissed: bool = False


# key -> (type, min, max) for numeric settings
NUMERIC_SPEC: dict[str, tuple[type, float, float]] = {
    "server_port": (int, 1024, 65535),
    "camera_index": (int, -1, 16),
    "camera_width": (int, 320, 3840),
    "camera_height": (int, 240, 2160),
    "camera_fps": (int, 5, 60),
    "motion_sensitivity": (int, 1, 100),
    "motion_min_area_percent": (float, 0.02, 25.0),
    "motion_confirm_frames": (int, 1, 10),
    "motion_cooldown_seconds": (float, 0.0, 600.0),
    "pre_roll_seconds": (float, 0.0, 10.0),
    "post_motion_seconds": (float, 1.0, 120.0),
    "max_recording_seconds": (float, 5.0, 1800.0),
    "retention_days": (int, 1, 365),
    "max_storage_mb": (int, 50, 1_000_000),
}

BOOL_FIELDS = {
    "auto_start",
    "motion_enabled",
    "telegram_enabled",
    "setup_dismissed",
}

STRING_FIELDS = {
    "server_host",
    "telegram_bot_token",
    "telegram_chat_id",
    "ffmpeg_path",
}

ALL_FIELDS = {f.name for f in fields(Settings)}
# The server bind address/port cannot be changed at runtime.
UPDATEABLE_FIELDS = ALL_FIELDS - {"server_host", "server_port"}


def coerce_value(key: str, raw: Any, *, strict: bool = True) -> Any:
    """Convert ``raw`` to the type of setting ``key`` and validate its range."""
    if key in BOOL_FIELDS:
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)) and raw in (0, 1):
            return bool(raw)
        text = str(raw).strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off", ""}:
            return False
        if strict:
            raise SettingsError(f"'{key}' must be true or false.")
        return None

    if key in NUMERIC_SPEC:
        kind, lo, hi = NUMERIC_SPEC[key]
        if isinstance(raw, bool):
            value: float = float(raw)
        else:
            try:
                value = float(str(raw).strip()) if isinstance(raw, str) else float(raw)
            except (TypeError, ValueError):
                if strict:
                    raise SettingsError(f"'{key}' must be a number.") from None
                return None
        if value != value or value in (float("inf"), float("-inf")):
            if strict:
                raise SettingsError(f"'{key}' must be a finite number.")
            return None
        if kind is int and abs(value - round(value)) > 1e-9:
            if strict:
                raise SettingsError(f"'{key}' must be a whole number.")
            value = round(value)
        if strict and not (lo <= value <= hi):
            raise SettingsError(f"'{key}' must be between {lo:g} and {hi:g}.")
        value = min(hi, max(lo, value))
        return int(round(value)) if kind is int else float(value)

    if key in STRING_FIELDS:
        text = "" if raw is None else str(raw).strip()
        if key == "telegram_bot_token":
            text = "".join(text.split())
            if len(text) > 300 and strict:
                raise SettingsError("Telegram bot token is too long.")
            text = text[:300]
        elif key == "telegram_chat_id":
            if len(text) > 64 and strict:
                raise SettingsError("Telegram chat ID is too long.")
            text = text[:64]
        elif key == "ffmpeg_path":
            if len(text) > 500 and strict:
                raise SettingsError("FFmpeg path is too long.")
            text = text[:500]
        return text

    raise SettingsError(f"Unknown setting: {key}")


def _env_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    if text == "":
        return ""
    if any(ch in text for ch in ' #"\'\t\n\r'):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return text


def render_env(settings: Settings) -> str:
    """Render a commented ``.env`` file for ``settings``."""
    sections: list[tuple[str, list[str]]] = [
        (
            "Server (local only - do not expose to the internet)",
            ["server_host", "server_port"],
        ),
        (
            "Camera selection and capture format",
            ["camera_index", "camera_width", "camera_height", "camera_fps"],
        ),
        (
            "Monitoring and motion detection",
            [
                "auto_start",
                "motion_enabled",
                "motion_sensitivity",
                "motion_min_area_percent",
                "motion_confirm_frames",
                "motion_cooldown_seconds",
            ],
        ),
        (
            "Recording (seconds). The rolling pre-roll buffer is kept in memory only.",
            ["pre_roll_seconds", "post_motion_seconds", "max_recording_seconds"],
        ),
        (
            "Local storage retention",
            ["retention_days", "max_storage_mb"],
        ),
        (
            "Telegram Bot API (credentials stay in this local file)",
            ["telegram_enabled", "telegram_bot_token", "telegram_chat_id"],
        ),
        (
            "Optional: full path to ffmpeg.exe (auto-detected when empty)",
            ["ffmpeg_path"],
        ),
        ("Setup state", ["setup_dismissed"]),
    ]
    lines = [
        "# Local AI-Free Motion Surveillance - local configuration.",
        "# Generated by the application. Keep this file private: it may contain",
        "# your Telegram bot token. See .env.example for documentation.",
        "",
    ]
    values = {f.name: getattr(settings, f.name) for f in fields(settings)}
    written: set[str] = set()
    for title, keys in sections:
        lines.append(f"# --- {title} ---")
        for key in keys:
            lines.append(f"{key.upper()}={_env_value(values[key])}")
            written.add(key)
        lines.append("")
    for key in sorted(ALL_FIELDS - written):
        lines.append(f"{key.upper()}={_env_value(values[key])}")
    return "\n".join(lines).rstrip() + "\n"


class SettingsManager:
    """Thread-safe owner of the current immutable :class:`Settings` snapshot."""

    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir)
        self.env_path = self.base_dir / ".env"
        self.example_path = self.base_dir / ".env.example"
        self._lock = threading.RLock()
        self._listeners: list[Callable[[Settings, Settings], None]] = []
        self._ensure_env_file()
        self._settings = self._load()

    # ------------------------------------------------------------------ file
    def _ensure_env_file(self) -> None:
        if self.env_path.exists():
            return
        if self.example_path.exists():
            shutil.copyfile(self.example_path, self.env_path)
            log.info("Created .env from .env.example")
        else:
            self.env_path.write_text(render_env(Settings()), encoding="utf-8")
            log.info("Created .env with default settings")

    def _load(self) -> Settings:
        defaults = {f.name: f.default for f in fields(Settings)}
        try:
            raw_values = dotenv_values(self.env_path)
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("Could not parse .env (%s); using defaults", type(exc).__name__)
            raw_values = {}
        values: dict[str, Any] = {}
        for f in fields(Settings):
            env_key = f.name.upper()
            env_override = os.environ.get(env_key)
            raw = env_override if env_override is not None else raw_values.get(env_key)
            if raw is None or raw == "":
                values[f.name] = defaults[f.name]
                continue
            try:
                coerced = coerce_value(f.name, raw, strict=True)
                values[f.name] = coerced
            except SettingsError as exc:
                log.warning("Ignoring invalid %s in .env (%s); using default", env_key, exc)
                values[f.name] = defaults[f.name]
        settings = Settings(**values)
        if settings.server_host not in {"127.0.0.1", "localhost", "::1"}:
            log.warning(
                "SERVER_HOST=%s is not a loopback address. The dashboard has no "
                "authentication; exposing it is NOT recommended.",
                settings.server_host,
            )
        return settings

    def _write(self, settings: Settings) -> None:
        tmp = self.env_path.with_name(".env.tmp")
        try:
            tmp.write_text(render_env(settings), encoding="utf-8")
            os.replace(tmp, self.env_path)
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise SettingsError(f"Could not save settings to .env: {exc}") from exc
        # Best effort: restrict the file to the current user on Windows.
        if os.name == "nt":
            try:
                import subprocess

                user = os.environ.get("USERNAME", "")
                if user:
                    subprocess.run(
                        ["icacls", str(self.env_path), "/inheritance:r", "/grant:r", f"{user}:F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        check=False,
                    )
            except Exception:  # pragma: no cover - best effort only
                pass

    # ------------------------------------------------------------------- api
    def get(self) -> Settings:
        with self._lock:
            return self._settings

    def add_listener(self, callback: Callable[[Settings, Settings], None]) -> None:
        self._listeners.append(callback)

    def update(self, patch: dict[str, Any]) -> tuple[Settings, Settings]:
        """Validate, persist and apply ``patch``. Returns ``(old, new)``."""
        if not isinstance(patch, dict):
            raise SettingsError("Settings payload must be a JSON object.")
        with self._lock:
            old = self._settings
            changes: dict[str, Any] = {}
            clear_token = patch.get("clear_telegram_token") is True
            for key, raw in patch.items():
                if key == "clear_telegram_token":
                    continue
                if key not in UPDATEABLE_FIELDS:
                    raise SettingsError(f"Setting '{key}' cannot be changed at runtime.")
                if key == "telegram_bot_token":
                    # Write-only secret: blank means "keep the stored token".
                    if raw is None:
                        continue
                    token = coerce_value(key, raw, strict=True)
                    if token:
                        changes[key] = token
                    continue
                changes[key] = coerce_value(key, raw, strict=True)
            if clear_token:
                changes["telegram_bot_token"] = ""
            if not changes:
                return old, old
            new = replace(old, **changes)
            self._write(new)
            self._settings = new
            log.info("Settings updated: %s", ", ".join(sorted(changes.keys())))
            return old, new

    def notify_listeners(self, old: Settings, new: Settings) -> None:
        if old == new:
            return
        for callback in list(self._listeners):
            try:
                callback(old, new)
            except Exception:  # pragma: no cover - listener errors must not break saves
                log.exception("Settings listener failed")

    def to_public_dict(self, settings: Settings | None = None) -> dict[str, Any]:
        s = settings or self.get()
        data = {f.name: getattr(s, f.name) for f in fields(Settings) if f.name != "telegram_bot_token"}
        data["telegram_token_configured"] = bool(s.telegram_bot_token)
        return data
