"""Monitoring orchestrator: camera capture + motion detection + recording logic.

State machine (exposed as ``motion_status``):

    idle ──motion──▶ motion ──(no motion for grace period)──▶ recording ──▶ cooldown ──▶ idle
                      ▲   │
                      └───┘ motion continues (grace timer resets)

* ``motion``     - recording is active and motion is currently being detected
* ``recording``  - recording continues through the post-motion grace period
* ``cooldown``   - recording finished; new triggers are ignored for a while
* ``idle``       - armed and waiting for motion

Every recording starts immediately with a rolling pre-roll buffer, keeps
recording until motion has been absent for ``post_motion_seconds`` (or the
maximum duration is reached) and is then finalized, stored and queued for
Telegram delivery.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

from . import database as dbm
from .activity import ActivityLog
from .camera import (
    CAM_STREAMING,
    CameraManager,
    FrameHub,
    describe_device,
    pick_primary_camera,
)
from .config import Settings, SettingsManager
from .database import Database
from .motion import MotionDetector, MotionResult
from .recorder import EncoderInfo, RecordingSession, find_encoder
from .storage import MaintenanceWorker, StorageManager, human_size, part_path_for
from .telegram import NotificationService, format_duration

log = logging.getLogger(__name__)

STATE_IDLE = "idle"
STATE_MOTION = "motion"
STATE_RECORDING = "recording"
STATE_COOLDOWN = "cooldown"

ANALYSIS_FPS = 15.0
MOTION_HOLD_SECONDS = 1.2  # how long the "motion detected" indicator stays lit
CONTINUE_WINDOW = 1.5  # motion this recent keeps a new segment going at max duration

_STOP_REASON_LABELS = {
    "post_motion": "motion ended",
    "max_duration": "maximum duration reached",
    "camera_lost": "camera disconnected",
    "camera_reset": "camera stream reset",
    "motion_disabled": "motion detection disabled",
    "monitoring_stopped": "monitoring stopped",
    "camera_reconfigured": "camera settings changed",
    "shutdown": "application shutdown",
}


class CameraNotFoundError(RuntimeError):
    """Raised when monitoring is started but no working camera can be found."""


class SurveillanceMonitor:
    """Owns the monitoring thread and the recording state machine."""

    def __init__(
        self,
        *,
        hub: FrameHub,
        camera: CameraManager,
        detector: MotionDetector,
        db: Database,
        storage: StorageManager,
        settings: SettingsManager,
        telegram: NotificationService,
        activity: ActivityLog,
        maintenance: MaintenanceWorker | None = None,
        encoder: EncoderInfo | None = None,
    ):
        self.hub = hub
        self.camera = camera
        self.detector = detector
        self.db = db
        self.storage = storage
        self.settings = settings
        self.telegram = telegram
        self.activity = activity
        self.maintenance = maintenance
        self.encoder = encoder or find_encoder(settings.get().ffmpeg_path)

        self._lock = threading.RLock()
        self._control_lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._stop_reason = "monitoring_stopped"

        self._state = STATE_IDLE
        self._state_since = time.time()
        self._monitoring_since: float | None = None
        self._motion_enabled = True
        self._resolved_device: int | None = None
        self._resolved_name: str | None = None

        self._last_motion_wall: float | None = None
        self._last_motion_mono = 0.0
        self._metrics = {"area_percent": 0.0, "foreground_percent": 0.0, "components": 0, "ts": None}
        self._last_event_at: float | None = None

        self._session: RecordingSession | None = None
        self._event_id: int | None = None
        self._rel_path: str | None = None
        self._recording_started_wall: float | None = None

        self._cooldown_until = 0.0  # monotonic
        self._active_camera_session = -1
        self._last_raw_seq = -1
        self._last_analysis_mono = 0.0

    # ================================================================ helpers
    def _set_state(self, state: str, now_wall: float | None = None) -> None:
        with self._lock:
            if self._state != state:
                self._state = state
                self._state_since = time.time() if now_wall is None else now_wall

    def _device_label(self) -> str:
        if self._resolved_name:
            return self._resolved_name
        if self._resolved_device is not None:
            return f"Camera {self._resolved_device}"
        return "Camera"

    def _resolve_device(self) -> tuple[int, str]:
        """Resolve the camera index from settings (auto = prefer external USB)."""
        s = self.settings.get()
        if s.camera_index >= 0:
            return int(s.camera_index), ""
        devices = self.camera.probe()
        picked = pick_primary_camera(devices)
        if picked is None:
            raise CameraNotFoundError(
                "No working camera was detected. Connect a webcam and refresh the camera list."
            )
        name = next(
            (str(d.get("name")) for d in devices if d["index"] == picked and d.get("name")), ""
        )
        return picked, name

    # ============================================================ public API
    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def start(self) -> dict[str, Any]:
        """Start monitoring (idempotent). Raises CameraNotFoundError if none."""
        with self._control_lock:
            with self._lock:
                if self._running and self._thread is not None and self._thread.is_alive():
                    return self.status()
            s = self.settings.get()
            device, name = self._resolve_device()
            prev_reason = self._stop_reason
            self._stop_reason = "monitoring_stopped"
            try:
                self._launch(device, name, s)
            except Exception:
                self._stop_reason = prev_reason
                raise
        self.camera.wait_until_streaming(timeout=5.0)
        return self.status()

    def _launch(self, device: int, name: str, s: Settings) -> None:
        """Configure the pipeline and start capture + monitor threads."""
        self.detector.set_params(
            sensitivity=s.motion_sensitivity,
            min_area_percent=s.motion_min_area_percent,
            confirm_frames=s.motion_confirm_frames,
        )
        self.detector.reset()
        self.hub.configure(s.pre_roll_seconds, s.camera_fps)
        with self._lock:
            self._resolved_device = int(device)
            self._resolved_name = name or None
            self._motion_enabled = bool(s.motion_enabled)
            self._state = STATE_IDLE
            self._state_since = time.time()
            self._monitoring_since = self._state_since
            self._cooldown_until = 0.0
            self._last_motion_wall = None
            self._last_motion_mono = 0.0
            self._session = None
            self._event_id = None
            self._rel_path = None
            self._recording_started_wall = None
            self._active_camera_session = -1
            self._last_raw_seq = -1
            self._last_analysis_mono = 0.0
            self._metrics = {"area_percent": 0.0, "foreground_percent": 0.0, "components": 0, "ts": None}
            self._stop_event = threading.Event()
            stop_event = self._stop_event
            self._running = True
            self._thread = threading.Thread(
                target=self._run, args=(stop_event,), name="motion-monitor", daemon=True
            )
        self.camera.start(int(device), s.camera_width, s.camera_height, s.camera_fps)
        self._thread.start()
        label = describe_device(int(device), [{"index": int(device), "name": name}] if name else None)
        self.activity.add(
            "info",
            f"Monitoring started - {label}, {s.camera_width}x{s.camera_height} @ {s.camera_fps} fps, "
            f"motion detection {'armed' if s.motion_enabled else 'disarmed'}",
        )

    def stop(self, reason: str = "monitoring_stopped") -> dict[str, Any]:
        """Stop monitoring gracefully: finalize any active recording first."""
        with self._control_lock:
            with self._lock:
                was_running = self._running
                thread = self._thread
            self._stop_reason = reason
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                self._stop_event.set()
                self.hub.wake()
                thread.join(timeout=30.0)
                if thread.is_alive():  # pragma: no cover - extremely slow finalize
                    log.warning("Monitor thread did not stop in time; forcing finalize")
                    self._finalize_active("monitoring_stopped", time.monotonic(), wait_frames=False)
                with self._lock:
                    self._thread = None
                    self._running = False
            self.camera.stop()
            with self._lock:
                self._state = STATE_IDLE
                self._state_since = time.time()
                self._cooldown_until = 0.0
                self._monitoring_since = None
                self._session = None
                self._event_id = None
                self._rel_path = None
            if was_running:
                self.activity.add("info", "Monitoring stopped")
        return self.status()

    def on_settings_changed(self, old: Settings, new: Settings) -> None:
        """React to live settings updates (registered as a settings listener)."""
        if old.ffmpeg_path != new.ffmpeg_path:
            self.encoder = find_encoder(new.ffmpeg_path)
            self.activity.add("info", f"Video encoder: {self.encoder.label}")
        motion_changed = any(
            getattr(old, key) != getattr(new, key)
            for key in ("motion_sensitivity", "motion_min_area_percent", "motion_confirm_frames")
        )
        if motion_changed:
            self.detector.set_params(
                sensitivity=new.motion_sensitivity,
                min_area_percent=new.motion_min_area_percent,
                confirm_frames=new.motion_confirm_frames,
            )
        camera_changed = any(
            getattr(old, key) != getattr(new, key)
            for key in ("camera_index", "camera_width", "camera_height", "camera_fps", "pre_roll_seconds")
        )
        with self._lock:
            self._motion_enabled = bool(new.motion_enabled)
        if camera_changed and self.is_running:
            self.activity.add("info", "Camera settings changed - restarting camera")
            self._restart_pipeline()
        if (old.telegram_enabled, old.telegram_bot_token, old.telegram_chat_id) != (
            new.telegram_enabled,
            new.telegram_bot_token,
            new.telegram_chat_id,
        ):
            self.telegram.wake()
        if (old.retention_days, old.max_storage_mb) != (new.retention_days, new.max_storage_mb):
            if self.maintenance is not None:
                self.maintenance.trigger()

    def _restart_pipeline(self) -> None:
        """Finalize the active recording, restart the camera with new settings."""
        with self._control_lock:
            with self._lock:
                thread = self._thread
                running = self._running
            if not running:
                return
            self._stop_reason = "camera_reconfigured"
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                self._stop_event.set()
                self.hub.wake()
                thread.join(timeout=30.0)
            self.camera.stop()
            s = self.settings.get()
            try:
                device, name = self._resolve_device()
            except CameraNotFoundError as exc:
                with self._lock:
                    self._running = False
                    self._thread = None
                    self._state = STATE_IDLE
                    self._state_since = time.time()
                    self._monitoring_since = None
                self.activity.add("error", str(exc))
                return
            self._launch(device, name, s)
            # Keep the lock while waiting so no concurrent camera restart races.
            self.camera.wait_until_streaming(timeout=5.0)

    # ============================================================= main loop
    def _run(self, stop_event: threading.Event) -> None:
        analysis_interval = 1.0 / ANALYSIS_FPS
        try:
            while not stop_event.is_set():
                now = time.monotonic()
                now_wall = time.time()
                s = self.settings.get()

                # A (re)connected camera starts a new hub session -> new background.
                cam_session = self.hub.session
                if cam_session != self._active_camera_session:
                    self._active_camera_session = cam_session
                    self._last_raw_seq = -1
                    self.detector.reset()

                streaming = self.camera.is_streaming
                with self._lock:
                    motion_enabled = self._motion_enabled
                result: MotionResult | None = None
                if streaming and motion_enabled and now - self._last_analysis_mono >= analysis_interval:
                    raw_seq, raw_frame, raw_ts = self.hub.latest_raw()
                    if raw_frame is not None and raw_seq > self._last_raw_seq:
                        self._last_raw_seq = raw_seq
                        self._last_analysis_mono = now
                        result = self.detector.process(raw_frame, raw_ts)
                        self._metrics = {
                            "area_percent": result.area_percent,
                            "foreground_percent": result.foreground_percent,
                            "components": result.components,
                            "ts": raw_ts,
                        }
                        if result.detected and not result.warmup:
                            self._last_motion_wall = raw_ts

                self._tick(now, now_wall, s, streaming, result)
                self.hub.wait_change(0.05)
        except Exception:  # pragma: no cover - keep failures visible in logs
            log.exception("Monitoring loop crashed")
            self.activity.add("error", "Monitoring loop encountered an unexpected error and stopped")
        finally:
            reason = self._stop_reason
            if self._session is not None:
                self._finalize_active(reason, time.monotonic())
            with self._lock:
                if self._thread is threading.current_thread():
                    self._running = False
                    self._thread = None
                    self._state = STATE_IDLE
                    self._state_since = time.time()
                    self._cooldown_until = 0.0

    def _tick(
        self,
        now: float,
        wall: float,
        s: Settings,
        streaming: bool,
        result: MotionResult | None,
    ) -> None:
        # 0. The camera stream restarted underneath an active recording.
        session = self._session
        if session is not None and session.session_id != self.hub.session:
            self._finalize_active("camera_reset", now)
            session = None

        # 1. Camera unavailable: finalize what we have, then wait for reconnect.
        if not streaming:
            if self._session is not None:
                self._finalize_active("camera_lost", now, wait_frames=False)
                with self._lock:
                    self._cooldown_until = 0.0
                self._set_state(STATE_IDLE, wall)
            elif self._state == STATE_COOLDOWN and now >= self._cooldown_until:
                self._set_state(STATE_IDLE, wall)
            return

        # 2. No active recording: idle / cooldown handling.
        if self._session is None:
            if self._state == STATE_COOLDOWN and now < self._cooldown_until:
                return  # cooldown: motion is ignored for now
            if self._state != STATE_IDLE:
                self._set_state(STATE_IDLE, wall)
            with self._lock:
                motion_enabled = self._motion_enabled
            if not motion_enabled:
                return
            if result is not None and result.detected:
                self._begin_recording(now, wall, s)
            return

        # 3. Recording active.
        with self._lock:
            motion_enabled = self._motion_enabled
        if not motion_enabled:
            self._finalize_active("motion_disabled", now)
            with self._lock:
                self._cooldown_until = 0.0
            self._set_state(STATE_IDLE, wall)
            return

        if result is not None and result.detected:
            self._last_motion_mono = now

        motion_recent = (now - self._last_motion_mono) <= MOTION_HOLD_SECONDS
        self._set_state(STATE_MOTION if motion_recent else STATE_RECORDING, wall)

        duration = self._session.duration_now()
        if duration >= s.max_recording_seconds:
            # Maximum length reached: finish this segment.
            still_moving = (now - self._last_motion_mono) <= CONTINUE_WINDOW
            self._finalize_active("max_duration", now)
            if still_moving and self.hub.streaming and self.camera.is_streaming:
                # Continuous motion: immediately start the next segment (no gap).
                self._begin_recording(now, wall, s, keep_last_motion=True)
            else:
                self._enter_cooldown(now, wall, s)
            return

        if (now - self._last_motion_mono) >= s.post_motion_seconds:
            self._finalize_active("post_motion", now)
            self._enter_cooldown(now, wall, s)

    def _enter_cooldown(self, now: float, wall: float, s: Settings) -> None:
        cooldown = max(0.0, float(s.motion_cooldown_seconds))
        if cooldown <= 0.0:
            with self._lock:
                self._cooldown_until = 0.0
            self._set_state(STATE_IDLE, wall)
            return
        with self._lock:
            self._cooldown_until = now + cooldown
        self._set_state(STATE_COOLDOWN, wall)

    # ============================================================= recording
    def _begin_recording(
        self, now: float, wall: float, s: Settings, *, keep_last_motion: bool = False
    ) -> None:
        fps = max(1.0, float(s.camera_fps))
        session_id = self.hub.session
        pre_count = int(round(max(0.0, s.pre_roll_seconds) * fps))
        pre_roll = self.hub.last_frames(pre_count) if pre_count > 0 else []
        pre_roll = [f for f in pre_roll if f.width > 0 and f.height > 0]
        started_guess = pre_roll[0].ts if pre_roll else wall
        width = pre_roll[0].width if pre_roll else s.camera_width
        height = pre_roll[0].height if pre_roll else s.camera_height
        try:
            final_path, rel_path = self.storage.allocate_path(started_guess)
        except Exception as exc:
            log.exception("Could not allocate a recording path")
            self.activity.add("error", f"Could not start recording: {exc}")
            self._enter_cooldown(now, wall, s)
            return
        part_path = part_path_for(final_path)
        label = self._device_label()
        try:
            event_id = self.db.create_recording(
                rel_path=rel_path,
                started_at=started_guess,
                width=width,
                height=height,
                fps=fps,
                camera=label,
            )
        except Exception as exc:  # pragma: no cover - database failure
            log.exception("Could not create event row")
            self.activity.add("error", f"Could not start recording: {exc}")
            self._enter_cooldown(now, wall, s)
            return
        session = RecordingSession(
            hub=self.hub,
            encoder=self.encoder,
            fps=fps,
            pre_roll=pre_roll,
            part_path=part_path,
            final_path=final_path,
            width=width,
            height=height,
            max_duration=s.max_recording_seconds,
            session_id=session_id,
        )
        self.storage.mark_active(rel_path)
        try:
            session.start()
        except Exception as exc:  # pragma: no cover - thread start failure
            self.storage.unmark_active(rel_path)
            self.db.delete_event(event_id)
            self.activity.add("error", f"Could not start recording: {exc}")
            self._enter_cooldown(now, wall, s)
            return
        with self._lock:
            self._session = session
            self._event_id = event_id
            self._rel_path = rel_path
            self._recording_started_wall = wall
            if not keep_last_motion:
                self._last_motion_mono = now
            self._state = STATE_MOTION
            self._state_since = wall
        self.activity.add(
            "info",
            f"Motion detected - recording started ({label}, pre-roll {len(pre_roll) / fps:.1f}s)",
        )

    def _finalize_active(self, reason: str, now: float, *, wait_frames: bool = True) -> None:
        session = self._session
        if session is None:
            return
        event_id = self._event_id
        rel_path = self._rel_path
        with self._lock:
            self._session = None
            self._event_id = None
            self._rel_path = None
        if event_id is not None:
            try:
                self.db.mark_finalizing(event_id)
            except Exception:  # pragma: no cover
                log.exception("Could not mark event finalizing")
        result = session.stop_and_wait(timeout=30.0, wait_frames=wait_frames)
        if rel_path:
            self.storage.unmark_active(rel_path)
        if event_id is None or rel_path is None:  # pragma: no cover - defensive
            return
        if not result.ok:
            try:
                self.db.delete_event(event_id)
            except Exception:  # pragma: no cover
                log.exception("Could not remove failed event")
            self.activity.add(
                "error",
                f"Recording failed ({_STOP_REASON_LABELS.get(reason, reason)}): {result.error or 'unknown error'}",
            )
            return

        cfg = self.settings.get()
        tg_status, tg_error = dbm.TG_DISABLED, None
        if cfg.telegram_enabled:
            if cfg.telegram_bot_token and cfg.telegram_chat_id:
                tg_status = dbm.TG_PENDING
            else:
                tg_status = dbm.TG_FAILED
                tg_error = "Telegram is enabled, but the bot token or chat ID is missing."
        started = result.started_at or time.time()
        ended = result.ended_at or (started + result.duration_sec)
        filename = Path(rel_path).name
        try:
            self.db.mark_ready(
                event_id,
                ended_at=ended,
                duration_sec=result.duration_sec,
                size_bytes=result.size_bytes,
                telegram_status=tg_status,
                telegram_error=tg_error,
                width=result.width,
                height=result.height,
            )
        except Exception as exc:  # pragma: no cover - database failure
            log.exception("Could not finalize event")
            self.activity.add("error", f"Recording was saved but its history entry failed: {exc}")
            return
        with self._lock:
            self._last_event_at = time.time()
        self.activity.add(
            "success",
            f"Recording saved: {filename} ({format_duration(result.duration_sec)}, "
            f"{human_size(result.size_bytes)}, {_STOP_REASON_LABELS.get(reason, reason)})",
        )
        if tg_status == dbm.TG_PENDING:
            self.telegram.notify_event(event_id)
        elif tg_status == dbm.TG_FAILED:
            self.activity.add("warning", f"Telegram alert not sent for {filename}: {tg_error}")
        if self.maintenance is not None:
            self.maintenance.trigger()

    # ================================================================ status
    def status(self) -> dict[str, Any]:
        now_mono = time.monotonic()
        now_wall = time.time()
        s = self.settings.get()
        with self._lock:
            running = self._running
            raw_state = self._state
            state_since = self._state_since
            session = self._session
            event_id = self._event_id
            cooldown_until = self._cooldown_until
            last_motion_mono = self._last_motion_mono
            last_motion_wall = self._last_motion_wall
            last_event_at = self._last_event_at
            monitoring_since = self._monitoring_since
            metrics = dict(self._metrics)
            resolved_device = self._resolved_device
            resolved_name = self._resolved_name
            motion_enabled = self._motion_enabled

        cam = self.camera.info()
        cam["device_name"] = resolved_name if resolved_device == cam.get("device_index") else None

        cooldown_remaining = 0.0
        if running and session is None and raw_state == STATE_COOLDOWN:
            cooldown_remaining = max(0.0, cooldown_until - now_mono)
        if not running:
            motion_status = STATE_IDLE
        elif session is None:
            motion_status = STATE_COOLDOWN if cooldown_remaining > 0 else STATE_IDLE
        else:
            motion_status = STATE_MOTION if raw_state == STATE_MOTION else STATE_RECORDING

        recording: dict[str, Any] = {
            "active": session is not None,
            "elapsed": round(session.duration_now(), 2) if session is not None else 0.0,
            "max_seconds": s.max_recording_seconds,
            "event_id": event_id,
            "post_motion_remaining": None,
        }
        if session is not None and motion_status == STATE_RECORDING:
            recording["post_motion_remaining"] = round(
                max(0.0, s.post_motion_seconds - (now_mono - last_motion_mono)), 1
            )

        motion_detected = (
            last_motion_wall is not None and (now_wall - last_motion_wall) <= MOTION_HOLD_SECONDS
        )
        return {
            "monitoring": running,
            "state": motion_status,
            "motion_status": motion_status,
            "state_since": state_since,
            "monitoring_since": monitoring_since if running else None,
            "motion_detected": bool(motion_detected),
            "motion": {
                "enabled": bool(motion_enabled and running),
                "configured_enabled": bool(s.motion_enabled),
                "sensitivity": s.motion_sensitivity,
                "min_area_percent": s.motion_min_area_percent,
                "confirm_frames": s.motion_confirm_frames,
                "area_percent": metrics.get("area_percent", 0.0),
                "foreground_percent": metrics.get("foreground_percent", 0.0),
                "components": metrics.get("components", 0),
                "last_motion_at": last_motion_wall,
                "last_motion_ago": (
                    round(now_wall - last_motion_wall, 1) if last_motion_wall else None
                ),
            },
            "camera": cam,
            "recording": recording,
            "cooldown_remaining": round(cooldown_remaining, 1),
            "cooldown_seconds": s.motion_cooldown_seconds,
            "post_motion_seconds": s.post_motion_seconds,
            "pre_roll_seconds": s.pre_roll_seconds,
            "last_event_at": last_event_at,
            "telegram": {
                "enabled": bool(s.telegram_enabled),
                "configured": bool(s.telegram_bot_token and s.telegram_chat_id),
                "token_configured": bool(s.telegram_bot_token),
            },
            "encoder": self.encoder.as_dict(),
            "server_time": now_wall,
        }
