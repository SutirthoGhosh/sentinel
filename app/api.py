"""FastAPI backend: REST API, MJPEG live preview and dashboard static files."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__, database as dbm
from .activity import ActivityLog
from .camera import CameraManager, FrameHub, pick_primary_camera
from .config import SettingsError, SettingsManager
from .database import Database, Event
from .monitor import CameraNotFoundError, SurveillanceMonitor
from .motion import MotionDetector
from .recorder import find_encoder
from .storage import (
    EventNotFoundError,
    MaintenanceWorker,
    StorageBusyError,
    StorageError,
    StorageManager,
)
from .telegram import NotificationService, TelegramClient, sanitize

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REQUIRED_HEADER = "X-Requested-With"
REQUIRED_HEADER_VALUE = "surveillance-dashboard"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

CSP_HEADER = (
    "default-src 'self'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'self'"
)


@dataclass
class Services:
    base_dir: Path
    settings: SettingsManager
    activity: ActivityLog
    db: Database
    hub: FrameHub
    camera: CameraManager
    detector: MotionDetector
    storage: StorageManager
    maintenance: MaintenanceWorker
    telegram: NotificationService
    monitor: SurveillanceMonitor
    started_at: float
    camera_scan_lock: threading.Lock


def build_services(
    base_dir: Path,
    *,
    source_factory=None,
    telegram_client: TelegramClient | None = None,
    camera_retry_interval: float = 2.0,
) -> Services:
    base = Path(base_dir).resolve()
    (base / "data").mkdir(parents=True, exist_ok=True)
    activity = ActivityLog()
    settings = SettingsManager(base)
    s = settings.get()
    db = Database(base / "data" / "surveillance.db")
    hub = FrameHub(s.pre_roll_seconds, s.camera_fps)
    camera = CameraManager(
        hub, activity, source_factory=source_factory, retry_interval=camera_retry_interval
    )
    detector = MotionDetector(
        sensitivity=s.motion_sensitivity,
        min_area_percent=s.motion_min_area_percent,
        confirm_frames=s.motion_confirm_frames,
    )
    storage = StorageManager(base, db, settings, activity)
    maintenance = MaintenanceWorker(storage)
    telegram = NotificationService(
        db, settings, storage, activity, client=telegram_client or TelegramClient()
    )
    encoder = find_encoder(s.ffmpeg_path)
    monitor = SurveillanceMonitor(
        hub=hub,
        camera=camera,
        detector=detector,
        db=db,
        storage=storage,
        settings=settings,
        telegram=telegram,
        activity=activity,
        maintenance=maintenance,
        encoder=encoder,
    )
    settings.add_listener(monitor.on_settings_changed)
    return Services(
        base_dir=base,
        settings=settings,
        activity=activity,
        db=db,
        hub=hub,
        camera=camera,
        detector=detector,
        storage=storage,
        maintenance=maintenance,
        telegram=telegram,
        monitor=monitor,
        started_at=time.time(),
        camera_scan_lock=threading.Lock(),
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _host_only(value: str) -> str:
    value = value.strip().lower()
    if value.startswith("["):  # IPv6 literal, e.g. [::1]:8000
        end = value.find("]")
        return value[1:end] if end != -1 else value
    if value.count(":") == 1:
        return value.rsplit(":", 1)[0]
    return value


def _json_error(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status_code)


class SecurityMiddleware:
    """Pure ASGI middleware: Host check, CSRF guard and response hardening.

    Streaming responses (MJPEG, video ranges) pass through without buffering.
    """

    def __init__(self, app, allowed_hosts: set[str]):
        self.app = app
        self.allowed_hosts = {h.lower() for h in allowed_hosts}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        path = scope.get("path", "")
        method = scope.get("method", "GET").upper()

        # DNS-rebinding protection: only accept loopback Host headers.
        if self.allowed_hosts and _host_only(headers.get("host", "")) not in self.allowed_hosts:
            response = _json_error(
                400, "Invalid Host header. Open the dashboard via http://127.0.0.1 on this computer."
            )
            await response(scope, receive, send)
            return

        # CSRF protection: state-changing API calls need a custom header that
        # cross-origin pages cannot send without a CORS preflight (which is not allowed).
        if method in {"POST", "PUT", "DELETE", "PATCH"} and path.startswith("/api/"):
            if headers.get("x-requested-with", "") != REQUIRED_HEADER_VALUE:
                response = _json_error(403, "Missing or invalid X-Requested-With header.")
                await response(scope, receive, send)
                return

        is_api = path.startswith("/api/")
        is_media = path == "/api/stream" or path.endswith("/video") or path.endswith("/download")

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                hdrs = MutableHeaders(scope=message)
                hdrs.setdefault("X-Content-Type-Options", "nosniff")
                hdrs.setdefault("X-Frame-Options", "SAMEORIGIN")
                hdrs.setdefault("Referrer-Policy", "no-referrer")
                hdrs.setdefault("Content-Security-Policy", CSP_HEADER)
                hdrs.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
                if is_api and not is_media:
                    hdrs.setdefault("Cache-Control", "no-store")
            await send(message)

        await self.app(scope, receive, send_wrapper)


async def _read_json(request: Request, *, allow_empty: bool = False) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        if allow_empty:
            return {}
        raise HTTPException(status_code=400, detail="Request body must be a JSON object.")
    try:
        data = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON.") from None
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object.")
    return data


def _build_status(svc: Services) -> dict[str, Any]:
    s = svc.settings.get()
    status = svc.monitor.status()
    tg = svc.telegram.status()
    status["telegram"].update(tg)
    status["telegram"]["enabled"] = bool(s.telegram_enabled)
    status["telegram"]["configured"] = bool(s.telegram_bot_token and s.telegram_chat_id)
    status["telegram"]["token_configured"] = bool(s.telegram_bot_token)
    status["telegram"]["chat_id_set"] = bool(s.telegram_chat_id)
    status["storage"] = svc.storage.usage()
    status["activity"] = svc.activity.recent(10)
    status["events_total"] = svc.db.count_ready()
    status["uptime_seconds"] = round(time.time() - svc.started_at, 1)
    status["version"] = __version__
    status["first_run"] = not s.setup_dismissed
    return status


def _event_public(ev: Event) -> dict[str, Any]:
    started_local = time.localtime(ev.started_at)
    return {
        "id": ev.id,
        "filename": ev.filename,
        "date": time.strftime("%Y-%m-%d", started_local),
        "started_at": ev.started_at,
        "started_at_iso": datetime.fromtimestamp(ev.started_at).astimezone().isoformat(timespec="seconds"),
        "ended_at": ev.ended_at,
        "duration_sec": round(ev.duration_sec, 2),
        "size_bytes": ev.size_bytes,
        "width": ev.width,
        "height": ev.height,
        "fps": ev.fps,
        "camera": ev.camera or "Camera",
        "telegram_status": ev.telegram_status,
        "telegram_error": ev.telegram_error,
        "telegram_sent_at": ev.telegram_sent_at,
        "video_url": f"/api/events/{ev.id}/video?v={int(ev.started_at * 1000)}",
        "download_url": f"/api/events/{ev.id}/download",
        "can_delete": ev.telegram_status != dbm.TG_SENDING,
        "can_resend": ev.telegram_status in (dbm.TG_FAILED, dbm.TG_DISABLED, dbm.TG_SENT)
        and ev.status == dbm.STATUS_READY,
    }


def _file_range_response(
    request: Request, path: Path, *, media_type: str, download_name: str | None = None
) -> Response:
    """Serve a file with HTTP Range support (needed for video seeking)."""
    if not path.is_file():
        raise HTTPException(status_code=404, detail="The recording file is missing on disk.")
    size = path.stat().st_size
    start, end = 0, size - 1
    status_code = 200
    range_header = request.headers.get("range")
    if range_header:
        match = re.match(r"^bytes=(\d*)-(\d*)$", range_header.strip())
        if not match or (not match.group(1) and not match.group(2)):
            raise HTTPException(
                status_code=416,
                detail="Requested range not satisfiable.",
                headers={"Content-Range": f"bytes */{size}"},
            )
        first, last = match.groups()
        if not first:
            suffix = int(last)
            if suffix <= 0:
                raise HTTPException(
                    status_code=416,
                    detail="Requested range not satisfiable.",
                    headers={"Content-Range": f"bytes */{size}"},
                )
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(first)
            end = min(int(last), size - 1) if last else size - 1
        if start >= size or start > end:
            raise HTTPException(
                status_code=416,
                detail="Requested range not satisfiable.",
                headers={"Content-Range": f"bytes */{size}"},
            )
        status_code = 206

    length = max(0, end - start + 1)
    headers: dict[str, str] = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Cache-Control": "private, max-age=0, must-revalidate",
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if download_name:
        headers["Content-Disposition"] = f'attachment; filename="{download_name}"'
    else:
        headers["Content-Disposition"] = f'inline; filename="{path.name}"'

    if request.method == "HEAD" or length == 0:
        return Response(status_code=status_code, headers=headers, media_type=media_type)

    def iterate():
        remaining = length
        with path.open("rb") as handle:
            handle.seek(start)
            while remaining > 0:
                chunk = handle.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(iterate(), status_code=status_code, headers=headers, media_type=media_type)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------
class StartRequest(BaseModel):
    camera_index: int | None = None
    camera_width: int | None = None
    camera_height: int | None = None
    camera_fps: int | None = None
    motion_enabled: bool | None = None


SETTINGS_OPTIONS = {
    "resolutions": [
        {"width": 640, "height": 480, "label": "640 × 480 (SD)"},
        {"width": 1280, "height": 720, "label": "1280 × 720 (HD)"},
        {"width": 1920, "height": 1080, "label": "1920 × 1080 (Full HD)"},
    ],
    "fps_options": [10, 15, 20, 24, 30],
}


# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------
def create_app(
    base_dir: str | Path | None = None,
    *,
    services: Services | None = None,
    source_factory=None,
    telegram_client: TelegramClient | None = None,
    allowed_hosts: set[str] | None = None,
    auto_start: bool = True,
    static_dir: Path | None = None,
    camera_retry_interval: float = 2.0,
) -> FastAPI:
    base = Path(base_dir) if base_dir is not None else PROJECT_ROOT
    svc = services or build_services(
        base,
        source_factory=source_factory,
        telegram_client=telegram_client,
        camera_retry_interval=camera_retry_interval,
    )
    static_path = Path(static_dir) if static_dir is not None else PROJECT_ROOT / "static"
    hosts = set(LOOPBACK_HOSTS)
    if allowed_hosts:
        hosts |= {h.lower() for h in allowed_hosts}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        svc.started_at = time.time()
        try:
            svc.storage.recover()
        except Exception:  # pragma: no cover
            log.exception("Storage recovery failed")
        svc.maintenance.start()
        svc.telegram.start()
        host = svc.settings.get().server_host
        port = svc.settings.get().server_port
        svc.activity.add(
            "info", f"Local Surveillance v{__version__} started at http://{host}:{port} (local only)"
        )
        if auto_start and svc.settings.get().auto_start:
            threading.Thread(target=_auto_start, args=(svc,), name="auto-start", daemon=True).start()
        try:
            yield
        finally:
            await asyncio.to_thread(_shutdown_services, svc)

    app = FastAPI(
        title="Local Surveillance",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.services = svc
    app.state.request_shutdown = None
    app.add_middleware(SecurityMiddleware, allowed_hosts=hosts)

    router = _build_router()
    app.include_router(router)

    if static_path.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_path)), name="static")

        @app.get("/", include_in_schema=False)
        def index() -> FileResponse:
            return FileResponse(
                static_path / "index.html",
                media_type="text/html; charset=utf-8",
                headers={"Cache-Control": "no-store"},
            )

        @app.get("/favicon.ico", include_in_schema=False)
        def favicon() -> FileResponse:
            return FileResponse(static_path / "favicon.svg", media_type="image/svg+xml")
    else:  # pragma: no cover - static assets are part of the project
        log.warning("Static dashboard directory not found: %s", static_path)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        detail = exc.detail if isinstance(exc.detail, str) else "Request failed"
        return JSONResponse(
            {"detail": detail},
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        location = ".".join(str(part) for part in first.get("loc", []) if part != "body")
        message = first.get("msg", "Invalid request")
        detail = f"{location}: {message}" if location else message
        return JSONResponse({"detail": detail}, status_code=422)

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        log.exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse({"detail": "Internal server error. See the server console for details."}, status_code=500)

    return app


def _auto_start(svc: Services) -> None:
    try:
        svc.monitor.start()
    except CameraNotFoundError as exc:
        svc.activity.add("warning", str(exc))
    except Exception:  # pragma: no cover
        log.exception("Auto-start failed")
        svc.activity.add("error", "Automatic start of monitoring failed")


def _shutdown_services(svc: Services) -> None:
    svc.activity.add("info", "Shutting down - finalizing recordings and workers...")
    try:
        svc.monitor.stop(reason="shutdown")
    except Exception:  # pragma: no cover
        log.exception("Error while stopping monitor")
    try:
        svc.telegram.stop(timeout=8.0)
    except Exception:  # pragma: no cover
        log.exception("Error while stopping Telegram worker")
    try:
        svc.maintenance.stop()
    except Exception:  # pragma: no cover
        pass
    try:
        svc.db.close()
    except Exception:  # pragma: no cover
        pass
    svc.activity.add("info", "Shutdown complete")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
def _build_router():
    from fastapi import APIRouter

    router = APIRouter()

    # ------------------------------------------------------------- status
    @router.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "version": __version__}

    @router.get("/api/status")
    def status(request: Request) -> dict[str, Any]:
        return _build_status(request.app.state.services)

    # ---------------------------------------------------------- monitoring
    @router.post("/api/monitoring/start")
    async def start_monitoring(
        request: Request, payload: StartRequest | None = Body(default=None)
    ) -> dict[str, Any]:
        svc: Services = request.app.state.services
        if payload is not None:
            patch = payload.model_dump(exclude_none=True)
            if patch:
                try:
                    old, new = await asyncio.to_thread(svc.settings.update, patch)
                except SettingsError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from None
                if old != new:
                    await asyncio.to_thread(svc.settings.notify_listeners, old, new)
        try:
            await asyncio.to_thread(svc.monitor.start)
        except CameraNotFoundError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"ok": True, "status": _build_status(svc)}

    @router.post("/api/monitoring/stop")
    async def stop_monitoring(request: Request) -> dict[str, Any]:
        svc: Services = request.app.state.services
        await asyncio.to_thread(svc.monitor.stop)
        return {"ok": True, "status": _build_status(svc)}

    # ------------------------------------------------------------- cameras
    @router.get("/api/cameras")
    async def list_cameras(request: Request) -> dict[str, Any]:
        svc: Services = request.app.state.services
        if svc.monitor.is_running:
            raise HTTPException(
                status_code=409,
                detail="Monitoring is active and the camera is in use. Stop monitoring to scan for cameras.",
            )
        if not svc.camera_scan_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="A camera scan is already in progress.")
        try:
            devices = await asyncio.to_thread(svc.camera.probe)
        finally:
            svc.camera_scan_lock.release()
        return {
            "devices": devices,
            "recommended_index": pick_primary_camera(devices),
            "selected_index": svc.settings.get().camera_index,
        }

    # -------------------------------------------------------------- stream
    @router.get("/api/stream")
    async def stream(request: Request) -> StreamingResponse:
        svc: Services = request.app.state.services
        hub = svc.hub

        async def generate():
            last_seq = -1
            while True:
                if await request.is_disconnected():
                    break
                frame = hub.latest_jpeg()
                if frame is not None and frame.seq != last_seq:
                    last_seq = frame.seq
                    header = (
                        f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame.jpeg)}\r\n\r\n"
                    ).encode("ascii")
                    yield header + frame.jpeg + b"\r\n"
                    await asyncio.sleep(0.03)
                else:
                    await asyncio.sleep(0.02)

        return StreamingResponse(
            generate(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @router.get("/api/snapshot.jpg")
    def snapshot(request: Request) -> Response:
        svc: Services = request.app.state.services
        frame = svc.hub.latest_jpeg()
        if frame is None:
            raise HTTPException(status_code=503, detail="No camera frame is available.")
        return Response(
            content=frame.jpeg,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )

    # ------------------------------------------------------------ settings
    @router.get("/api/settings")
    def get_settings(request: Request) -> dict[str, Any]:
        svc: Services = request.app.state.services
        return {
            "settings": svc.settings.to_public_dict(),
            "options": SETTINGS_OPTIONS,
            "version": __version__,
        }

    @router.put("/api/settings")
    async def update_settings(request: Request) -> dict[str, Any]:
        svc: Services = request.app.state.services
        data = await _read_json(request)
        try:
            old, new = await asyncio.to_thread(svc.settings.update, data)
        except SettingsError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        if old != new:
            await asyncio.to_thread(svc.settings.notify_listeners, old, new)
            _log_setting_changes(svc, old, new)
        return {
            "ok": True,
            "settings": svc.settings.to_public_dict(),
            "status": _build_status(svc),
        }

    # ------------------------------------------------------------ telegram
    @router.post("/api/telegram/test")
    async def telegram_test(request: Request) -> dict[str, Any]:
        svc: Services = request.app.state.services
        data = await _read_json(request, allow_empty=True)
        s = svc.settings.get()
        token = str(data.get("token") or "").strip() or s.telegram_bot_token
        chat_id = str(data.get("chat_id") or "").strip() or s.telegram_chat_id
        result = await asyncio.to_thread(svc.telegram.client.verify, token, chat_id)
        ok = bool(result.get("ok"))
        error = result.get("error")
        if error:
            error = sanitize(error, token)
        else:
            error = None
        svc.telegram.record_test_result(ok, error)
        if ok:
            svc.activity.add(
                "success", f"Telegram test succeeded (@{result.get('bot_username') or 'bot'})"
            )
        else:
            svc.activity.add("warning", f"Telegram test failed: {error}")
        return {
            "ok": ok,
            "bot_username": result.get("bot_username"),
            "error": error,
        }

    # -------------------------------------------------------------- events
    @router.get("/api/events")
    def list_events(
        request: Request,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        svc: Services = request.app.state.services
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        items = svc.db.list_ready(limit=limit, offset=offset)
        return {
            "items": [_event_public(ev) for ev in items],
            "total": svc.db.count_ready(),
            "limit": limit,
            "offset": offset,
        }

    @router.api_route("/api/events/{event_id}/video", methods=["GET", "HEAD"])
    def event_video(event_id: int, request: Request) -> Response:
        svc: Services = request.app.state.services
        ev = svc.db.get(event_id)
        if ev is None or ev.status != dbm.STATUS_READY:
            raise HTTPException(status_code=404, detail="Recording not found.")
        try:
            path = svc.storage.abs_path(ev.rel_path)
        except StorageError:
            raise HTTPException(status_code=404, detail="Recording path is invalid.") from None
        return _file_range_response(request, path, media_type="video/mp4")

    @router.api_route("/api/events/{event_id}/download", methods=["GET", "HEAD"])
    def event_download(event_id: int, request: Request) -> Response:
        svc: Services = request.app.state.services
        ev = svc.db.get(event_id)
        if ev is None or ev.status != dbm.STATUS_READY:
            raise HTTPException(status_code=404, detail="Recording not found.")
        try:
            path = svc.storage.abs_path(ev.rel_path)
        except StorageError:
            raise HTTPException(status_code=404, detail="Recording path is invalid.") from None
        return _file_range_response(
            request, path, media_type="video/mp4", download_name=path.name
        )

    @router.delete("/api/events/{event_id}")
    async def delete_event(event_id: int, request: Request) -> dict[str, Any]:
        svc: Services = request.app.state.services
        ev = svc.db.get(event_id)
        if ev is None:
            raise HTTPException(status_code=404, detail="Recording not found.")
        try:
            await asyncio.to_thread(svc.storage.delete_event, event_id)
        except EventNotFoundError:
            raise HTTPException(status_code=404, detail="Recording not found.") from None
        except StorageBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except StorageError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from None
        svc.activity.add("info", f"Recording deleted: {ev.filename}")
        return {"ok": True, "status": _build_status(svc)}

    @router.post("/api/events/{event_id}/telegram")
    async def resend_telegram(event_id: int, request: Request) -> dict[str, Any]:
        svc: Services = request.app.state.services
        s = svc.settings.get()
        if not s.telegram_enabled:
            raise HTTPException(
                status_code=409, detail="Enable Telegram notifications before resending alerts."
            )
        if not (s.telegram_bot_token and s.telegram_chat_id):
            raise HTTPException(
                status_code=409, detail="Configure the Telegram bot token and chat ID first."
            )
        ev = svc.db.get(event_id)
        if ev is None or ev.status != dbm.STATUS_READY:
            raise HTTPException(status_code=404, detail="Recording not found.")
        if ev.telegram_status == dbm.TG_SENDING:
            raise HTTPException(status_code=409, detail="This alert is already being uploaded.")
        try:
            path = svc.storage.abs_path(ev.rel_path)
        except StorageError:
            raise HTTPException(status_code=409, detail="Recording path is invalid.") from None
        if not path.is_file():
            raise HTTPException(status_code=409, detail="The recording file is missing on disk.")
        if not svc.db.requeue_for_telegram(event_id):
            raise HTTPException(status_code=409, detail="This alert cannot be resent right now.")
        svc.activity.add("info", f"Telegram alert queued for resend: {ev.filename}")
        svc.telegram.wake()
        return {"ok": True, "status": _build_status(svc)}

    # ------------------------------------------------------------- storage
    @router.post("/api/storage/cleanup")
    async def storage_cleanup(request: Request) -> dict[str, Any]:
        svc: Services = request.app.state.services
        result = await asyncio.to_thread(svc.storage.run_cleanup)
        return {"ok": True, "result": result, "storage": svc.storage.usage()}

    # -------------------------------------------------------------- system
    @router.post("/api/system/shutdown")
    async def system_shutdown(request: Request) -> dict[str, Any]:
        svc: Services = request.app.state.services
        callback = getattr(request.app.state, "request_shutdown", None)
        if callback is None:
            raise HTTPException(
                status_code=501,
                detail="Graceful shutdown is only available when the server runs via run.py or start.bat.",
            )
        svc.activity.add("info", "Shutdown requested from the local control script")
        threading.Timer(0.4, callback).start()
        return {"ok": True, "detail": "Shutdown requested."}

    return router


def _log_setting_changes(svc: Services, old, new) -> None:
    """Log which settings changed without ever logging secret values."""
    changed = []
    for field in old.__dataclass_fields__:
        if field == "telegram_bot_token":
            if getattr(old, field) != getattr(new, field):
                changed.append("Telegram bot token (updated)")
            continue
        if getattr(old, field) != getattr(new, field):
            changed.append(field)
    if not changed:
        return
    preview = ", ".join(changed[:8]) + ("..." if len(changed) > 8 else "")
    svc.activity.add("info", f"Settings updated: {preview}")


# The production entry point is ``run.py`` (single-instance guard, logging,
# graceful shutdown, PID file). For development you can also run:
#   uvicorn app.api:create_app --factory --host 127.0.0.1 --port 8000
