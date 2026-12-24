"""Telegram Bot API integration and the background alert delivery worker.

Security notes
--------------
* The bot token is only ever used to build request URLs inside this module.
* Every error message is passed through :func:`sanitize` before it is stored,
  logged or returned to the browser, so the token can never leak.
* Alerts are delivered by a single worker thread and each event is claimed in
  SQLite (``pending -> sending``) before upload, which prevents duplicate
  notifications even if the queue is poked twice.
"""

from __future__ import annotations

import html
import logging
import queue
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import requests

from . import database as dbm
from .activity import ActivityLog
from .config import SettingsManager
from .database import Database, Event
from .storage import StorageManager, human_size

log = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"
CAPTION_LIMIT = 1024
VIDEO_SIZE_LIMIT = 50 * 1024 * 1024  # Bot API upload limit for sendVideo


class TelegramError(RuntimeError):
    """A sanitized Telegram delivery error."""

    def __init__(
        self,
        message: str,
        *,
        transient: bool = False,
        retry_after: float | None = None,
        status: int | None = None,
    ):
        super().__init__(message)
        self.transient = transient
        self.retry_after = retry_after
        self.status = status


def sanitize(text: Any, token: str | None = None) -> str:
    """Remove the bot token (raw or URL-encoded) from any text."""
    value = str(text)
    if token:
        value = value.replace(token, "[redacted]")
        encoded = urllib.parse.quote(token, safe="")
        if encoded and encoded != token:
            value = value.replace(encoded, "[redacted]")
    return value


def format_duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, rem = divmod(int(round(seconds)), 60)
    if minutes < 60:
        return f"{minutes} min {rem:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min {rem:02d} s"


def build_caption(
    *,
    started_at: float,
    duration_sec: float,
    camera: str,
    width: int,
    height: int,
    fps: float,
    filename: str,
    size_bytes: int,
) -> str:
    when = time.strftime("%d %b %Y, %H:%M:%S", time.localtime(started_at))
    lines = [
        "🚨 <b>Motion Detected!</b>",
        "",
        f"📅 <b>Date:</b> {html.escape(when)}",
        f"⏱ <b>Duration:</b> {html.escape(format_duration(duration_sec))}",
        f"🎥 <b>Camera:</b> {html.escape(camera or 'Local camera')} ({int(width)}×{int(height)} @ {float(fps):g} fps)",
        f"💾 <b>File:</b> {html.escape(filename)} ({html.escape(human_size(size_bytes))})",
        "✅ <b>Status:</b> Motion recorded, video finalized and saved locally.",
    ]
    return "\n".join(lines)[:CAPTION_LIMIT]


class TelegramClient:
    """Thin, well-behaved Telegram Bot API client."""

    def __init__(self, api_base: str = API_BASE, sleep=time.sleep):
        self.api_base = api_base.rstrip("/")
        self._sleep = sleep

    def _url(self, token: str, method: str) -> str:
        return f"{self.api_base}/bot{token}/{method}"

    @staticmethod
    def _rewind(files: dict[str, Any] | None) -> None:
        if not files:
            return
        for value in files.values():
            if isinstance(value, (tuple, list)) and len(value) >= 2:
                handle = value[1]
                if hasattr(handle, "seek"):
                    try:
                        handle.seek(0)
                    except Exception:
                        pass

    def _request(
        self,
        token: str,
        method: str,
        *,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        timeout: tuple[float, float] = (10.0, 30.0),
        attempts: int = 3,
    ) -> Any:
        url = self._url(token, method)  # never logged or embedded in errors
        attempts = max(1, int(attempts))
        for attempt in range(1, attempts + 1):
            self._rewind(files)
            try:
                with requests.Session() as session:
                    session.headers.update({"User-Agent": "LocalSurveillance/1.0"})
                    resp = session.post(url, data=data, files=files, timeout=timeout)
            except requests.exceptions.ReadTimeout:
                # The request may already have been processed by Telegram.
                # Retrying could deliver the same alert twice, so do not retry.
                raise TelegramError(
                    "Telegram did not respond in time (read timeout). Check the chat before resending.",
                    transient=False,
                ) from None
            except (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError) as exc:
                err = TelegramError(
                    f"Cannot reach Telegram ({type(exc).__name__})", transient=True
                )
                if attempt < attempts:
                    self._sleep(min(4.0, 1.2 * attempt))
                    continue
                raise err from None
            except requests.exceptions.RequestException as exc:
                raise TelegramError(
                    sanitize(f"Telegram request failed: {type(exc).__name__}: {exc}", token),
                    transient=False,
                ) from None

            payload: Any = None
            try:
                payload = resp.json()
            except ValueError:
                payload = None
            if resp.status_code == 200 and isinstance(payload, dict) and payload.get("ok"):
                return payload.get("result")

            description = ""
            retry_after: float | None = None
            if isinstance(payload, dict):
                description = str(payload.get("description") or "")
                params = payload.get("parameters")
                if isinstance(params, dict) and params.get("retry_after") is not None:
                    try:
                        retry_after = float(params["retry_after"])
                    except (TypeError, ValueError):
                        retry_after = None
            description = sanitize(description or f"HTTP {resp.status_code}", token)

            if resp.status_code == 429:
                wait = min(retry_after if retry_after is not None else 1.0, 12.0)
                if attempt < attempts:
                    self._sleep(max(0.5, wait))
                    continue
                raise TelegramError(
                    f"Telegram rate limit reached: {description}",
                    transient=True,
                    retry_after=retry_after,
                    status=429,
                )
            if resp.status_code >= 500:
                err = TelegramError(
                    f"Telegram server error ({resp.status_code}): {description}",
                    transient=True,
                    status=resp.status_code,
                )
                if attempt < attempts:
                    self._sleep(min(6.0, 1.5 * attempt))
                    continue
                raise err
            raise TelegramError(
                f"Telegram error ({resp.status_code}): {description}",
                transient=False,
                status=resp.status_code,
            )
        raise TelegramError("Telegram request failed", transient=True)  # pragma: no cover

    # ------------------------------------------------------------- API calls
    def get_me(self, token: str) -> dict[str, Any]:
        result = self._request(token, "getMe", timeout=(5.0, 10.0), attempts=1)
        return result if isinstance(result, dict) else {}

    def send_message(
        self, token: str, chat_id: str, text: str, *, timeout: tuple[float, float] = (10.0, 20.0)
    ) -> Any:
        return self._request(
            token,
            "sendMessage",
            data={
                "chat_id": str(chat_id),
                "text": text,
                "disable_web_page_preview": "true",
            },
            timeout=timeout,
            attempts=2,
        )

    def send_video(
        self,
        token: str,
        chat_id: str,
        video_path: Path,
        caption: str,
        *,
        duration: float = 0.0,
        width: int = 0,
        height: int = 0,
        timeout: tuple[float, float] = (15.0, 180.0),
    ) -> Any:
        path = Path(video_path)
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise TelegramError(f"Recording file is not accessible: {exc}", transient=False) from None
        if size > VIDEO_SIZE_LIMIT:
            raise TelegramError(
                f"Video is {human_size(size)}, which exceeds Telegram's 50 MB Bot API upload limit",
                transient=False,
            )
        data: dict[str, str] = {
            "chat_id": str(chat_id),
            "caption": caption[:CAPTION_LIMIT],
            "parse_mode": "HTML",
            "supports_streaming": "true",
        }
        if duration:
            data["duration"] = str(int(round(duration)))
        if width:
            data["width"] = str(int(width))
        if height:
            data["height"] = str(int(height))
        with path.open("rb") as handle:
            files = {"video": (path.name, handle, "video/mp4")}
            return self._request(
                token,
                "sendVideo",
                data=data,
                files=files,
                timeout=timeout,
                attempts=3,
            )

    def verify(self, token: str, chat_id: str) -> dict[str, Any]:
        """Validate the bot token and send a short test message to the chat."""
        token = (token or "").strip()
        chat_id = (chat_id or "").strip()
        if not token:
            return {"ok": False, "bot_username": None, "error": "Telegram bot token is not set."}
        if not chat_id:
            return {"ok": False, "bot_username": None, "error": "Telegram chat ID is not set."}
        try:
            me = self.get_me(token)
        except TelegramError as exc:
            return {"ok": False, "bot_username": None, "error": sanitize(str(exc), token)}
        username = str(me.get("username") or me.get("first_name") or "bot")
        text = "✅ Local Surveillance: test message. Telegram alerts are working."
        try:
            self.send_message(token, chat_id, text)
        except TelegramError as exc:
            return {
                "ok": False,
                "bot_username": username,
                "error": sanitize(str(exc), token),
            }
        return {"ok": True, "bot_username": username, "error": None}


class NotificationService:
    """Background worker that uploads finalized recordings to Telegram."""

    def __init__(
        self,
        db: Database,
        settings: SettingsManager,
        storage: StorageManager,
        activity: ActivityLog,
        client: TelegramClient | None = None,
        sweep_interval: float = 2.0,
    ):
        self.db = db
        self.settings = settings
        self.storage = storage
        self.activity = activity
        self.client = client or TelegramClient()
        self.sweep_interval = float(sweep_interval)
        self.last_test_ok: bool | None = None
        self.last_test_at: float | None = None
        self.last_sent_at: float | None = None
        self.last_error: str | None = None
        self._queue: "queue.Queue[int | None]" = queue.Queue()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._busy = threading.Event()

    # ------------------------------------------------------------ life cycle
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="telegram-notifier", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        try:
            self._queue.put_nowait(None)
        except Exception:  # pragma: no cover
            pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def notify_event(self, event_id: int) -> None:
        """Queue a freshly finalized event for delivery."""
        self._queue.put(event_id)
        self._wake.set()

    def wake(self) -> None:
        """Re-check pending events (e.g. after settings changed)."""
        self._wake.set()

    def record_test_result(self, ok: bool, error: str | None) -> None:
        self.last_test_ok = bool(ok)
        self.last_test_at = time.time()
        if not ok and error:
            self.last_error = error

    def status(self) -> dict[str, Any]:
        return {
            "worker_alive": bool(self._thread and self._thread.is_alive()),
            "busy": self._busy.is_set(),
            "last_test_ok": self.last_test_ok,
            "last_test_at": self.last_test_at,
            "last_sent_at": self.last_sent_at,
            "last_error": self.last_error,
        }

    # ---------------------------------------------------------------- worker
    def _run(self) -> None:
        last_sweep = 0.0
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.25)
            except queue.Empty:
                item = None
            if self._stop.is_set():
                break
            if item is not None:
                self._process(item)
            now = time.monotonic()
            if now - last_sweep >= self.sweep_interval or self._wake.is_set():
                last_sweep = now
                self._wake.clear()
                try:
                    self._sweep()
                except Exception:  # pragma: no cover - keep the worker alive
                    log.exception("Telegram sweep failed")

    def _sweep(self) -> None:
        s = self.settings.get()
        if not s.telegram_enabled:
            skipped = self.db.skip_pending_telegram("Telegram notifications are disabled")
            if skipped:
                self.activity.add(
                    "info", f"{skipped} pending Telegram alert(s) skipped because notifications are off"
                )
            return
        for event in self.db.events_with_telegram_status(dbm.TG_PENDING):
            if self._stop.is_set():
                break
            self._process(event.id)

    def _process(self, event_id: int) -> None:
        if self._stop.is_set():
            return
        s = self.settings.get()
        if not s.telegram_enabled:
            self.db.skip_pending_telegram("Telegram notifications are disabled")
            return
        event = self.db.get(event_id)
        if event is None or event.status != dbm.STATUS_READY or event.telegram_status != dbm.TG_PENDING:
            return
        if not (s.telegram_bot_token and s.telegram_chat_id):
            if self.db.claim_for_sending(event_id):
                error = "Telegram is enabled, but the bot token or chat ID is missing."
                self.db.set_telegram_result(event_id, dbm.TG_FAILED, error)
                self.last_error = error
                self.activity.add("warning", f"Telegram alert not sent for {event.filename}: {error}")
            return
        # Claim atomically: only one worker pass can ever upload this event.
        if not self.db.claim_for_sending(event_id):
            return
        self._busy.set()
        token = s.telegram_bot_token
        try:
            path = self.storage.abs_path(event.rel_path)
            if not path.is_file():
                raise TelegramError("The recording file is missing on disk.", transient=False)
            caption = build_caption(
                started_at=event.started_at,
                duration_sec=event.duration_sec,
                camera=event.camera,
                width=event.width,
                height=event.height,
                fps=event.fps,
                filename=event.filename,
                size_bytes=event.size_bytes,
            )
            self.client.send_video(
                token,
                s.telegram_chat_id,
                path,
                caption,
                duration=event.duration_sec,
                width=event.width,
                height=event.height,
            )
        except TelegramError as exc:
            error = sanitize(str(exc), token)[:500]
            self.db.set_telegram_result(event_id, dbm.TG_FAILED, error)
            self.last_error = error
            self.activity.add("error", f"Telegram alert failed for {event.filename}: {error}")
        except Exception as exc:  # pragma: no cover - unexpected failures
            error = sanitize(f"{type(exc).__name__}: {exc}", token)[:500]
            self.db.set_telegram_result(event_id, dbm.TG_FAILED, error)
            self.last_error = error
            self.activity.add("error", f"Telegram alert failed for {event.filename}: {error}")
        else:
            self.db.set_telegram_result(event_id, dbm.TG_SENT)
            self.last_sent_at = time.time()
            self.last_error = None
            self.activity.add(
                "success",
                f"Telegram alert sent for {event.filename} ({format_duration(event.duration_sec)})",
            )
        finally:
            self._busy.clear()
