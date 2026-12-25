"""Shared test helpers (also importable from test modules without pytest)."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

H = {"X-Requested-With": "surveillance-dashboard"}

FAST_ENV = {
    "AUTO_START": "false",
    "CAMERA_INDEX": "-1",
    "CAMERA_WIDTH": "480",
    "CAMERA_HEIGHT": "360",
    "CAMERA_FPS": "15",
    "PRE_ROLL_SECONDS": "1",
    "POST_MOTION_SECONDS": "1.5",
    "MAX_RECORDING_SECONDS": "5",
    "MOTION_COOLDOWN_SECONDS": "1",
    "MOTION_ENABLED": "true",
    "MOTION_SENSITIVITY": "60",
    "MOTION_MIN_AREA_PERCENT": "0.4",
    "MOTION_CONFIRM_FRAMES": "2",
    "RETENTION_DAYS": "7",
    "MAX_STORAGE_MB": "1000",
    "TELEGRAM_ENABLED": "false",
    "SETUP_DISMISSED": "true",
}


def write_env(base: Path, values: dict | None = None) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    merged = dict(FAST_ENV)
    merged.update(values or {})
    text = "\n".join(f"{key}={value}" for key, value in merged.items()) + "\n"
    path = base / ".env"
    path.write_text(text, encoding="utf-8")
    return path


class SyntheticCamera:
    """Deterministic synthetic webcam used to test the whole pipeline.

    A static, textured background is shown unless ``motion`` is True, in which
    case an upright figure-sized block walks smoothly across the frame (bouncing
    at the edges) so it exercises figure shape, spatial overlap and continuous
    movement just like a real person walking past the camera.
    Setting ``camera_off`` simulates an unplugged camera.
    """

    def __init__(self, width: int = 480, height: int = 360, fps: float = 15.0):
        self.width = int(width)
        self.height = int(height)
        self.fps = float(fps)
        self.motion = False
        self.camera_off = False
        self.motion_amount = 1.0  # 1.0 = large moving block, lower = smaller
        self.frames_served = 0
        self.opens = 0
        self.max_concurrent_open = 0
        self._open_sources = 0
        self._phase = 0
        self._x = 0.0
        self._next = None
        self._lock = threading.Lock()
        self._background = self._make_background()

    def _make_background(self) -> np.ndarray:
        h, w = self.height, self.width
        y, x = np.mgrid[0:h, 0:w]
        img = np.zeros((h, w, 3), np.uint8)
        img[..., 0] = (60 + (x * 120 // w)).astype(np.uint8)
        img[..., 1] = (70 + (y * 100 // h)).astype(np.uint8)
        img[..., 2] = (80 + ((x + y) * 60 // (w + h))).astype(np.uint8)
        cv2.rectangle(img, (w // 10, h // 10), (w // 4, h // 3), (200, 180, 160), -1)
        cv2.circle(img, (3 * w // 4, 3 * h // 4), min(w, h) // 8, (140, 200, 220), -1)
        return img

    def render(self, *, motion: bool | None = None, phase: int | None = None) -> np.ndarray:
        with self._lock:
            self._phase += 1
            self.frames_served += 1
            moving = self.motion if motion is None else motion
            p = self._phase if phase is None else phase
        frame = self._background.copy()
        if moving:
            # Upright walking figure (head, torso, alternating legs) moving
            # smoothly ~6 px/frame at 480 px wide; shape changes every frame
            # like a real person, so background subtraction keeps it.
            amt = max(0.2, float(self.motion_amount))
            bw = max(12, int(self.width * 0.0625 * amt))
            bh = max(16, int(self.height * 0.217 * amt))
            max_x = max(1, self.width - bw - 1)
            x = self._x + max(2.0, self.width * 0.0125)
            if x > max_x:
                x = 0.0  # wrap to the left edge like a new person entering
            self._x = x
            xi = int(round(x))
            yi = int(self.height * 0.39)
            color = (245, 245, 245)
            head = max(3, bw // 3)
            cv2.ellipse(frame, (xi + bw // 2, yi - head), (head, head + 1), 0, 0, 360, color, -1)
            cv2.rectangle(frame, (xi, yi), (xi + bw - 1, yi + bh), color, -1)
            swing = max(2, bw // 4) if (p % 2) else -max(2, bw // 4)
            leg_h = max(4, int(bh * 0.34))
            leg_w = max(2, bw // 4)
            cv2.rectangle(frame, (xi + 1, yi + bh), (xi + leg_w + swing, yi + bh + leg_h), color, -1)
            cv2.rectangle(frame, (xi + bw - 1 - leg_w, yi + bh), (xi + bw - 2 - swing, yi + bh + leg_h), color, -1)
        return frame

    def factory(self, device: int, width: int, height: int, fps: int):
        return _SyntheticSource(self, fps)

    # -- test helpers ------------------------------------------------------
    def wait_motion_on(self, seconds: float) -> None:
        """Keep the moving object visible for ``seconds`` (blocking)."""
        self.motion = True
        time.sleep(seconds)
        self.motion = False

    def wait_for_opens(self, count: int, timeout: float = 5.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if self.opens >= count:
                    return True
            time.sleep(0.02)
        return False


class _SyntheticSource:
    backend_name = "Synthetic Camera"

    def __init__(self, controller: SyntheticCamera, fps: float):
        self.ctrl = controller
        self.fps = max(1.0, float(fps))
        self.opened = False
        self._next_frame: float | None = None

    def open(self) -> bool:
        ctrl = self.ctrl
        if ctrl.camera_off:
            return False
        with ctrl._lock:
            if ctrl._open_sources >= 1:
                ctrl.max_concurrent_open = max(ctrl.max_concurrent_open, ctrl._open_sources + 1)
            ctrl._open_sources += 1
            ctrl.max_concurrent_open = max(ctrl.max_concurrent_open, ctrl._open_sources)
            ctrl.opens += 1
        self.opened = True
        return True

    def read(self):
        ctrl = self.ctrl
        if not self.opened or ctrl.camera_off:
            return False, None
        now = time.monotonic()
        interval = 1.0 / self.fps
        if self._next_frame is None or self._next_frame < now - 0.5:
            self._next_frame = now
        wait = self._next_frame - now
        self._next_frame += interval
        if wait > 0:
            time.sleep(min(wait, 0.2))
        if not self.opened or ctrl.camera_off:
            return False, None
        return True, ctrl.render()

    def release(self) -> None:
        if self.opened:
            self.opened = False
            with self.ctrl._lock:
                self.ctrl._open_sources = max(0, self.ctrl._open_sources - 1)


def create_ready_event(
    db,
    storage,
    *,
    started_at: float | None = None,
    duration: float = 5.0,
    size_bytes: int | None = None,
    telegram_status: str = "pending",
    status: str = "ready",
    camera: str = "Test Camera",
    payload: bytes | None = None,
):
    """Insert an event row (and its video file) directly for storage/notification tests."""
    import time as _time

    started = _time.time() if started_at is None else float(started_at)
    final_path, rel_path = storage.allocate_path(started)
    data = payload if payload is not None else (b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)
    final_path.write_bytes(data)
    event_id = db.create_recording(
        rel_path=rel_path,
        started_at=started,
        width=1280,
        height=720,
        fps=20,
        camera=camera,
    )
    if status == "ready":
        db.mark_ready(
            event_id,
            ended_at=started + duration,
            duration_sec=duration,
            size_bytes=len(data) if size_bytes is None else int(size_bytes),
            telegram_status=telegram_status,
            width=1280,
            height=720,
        )
    return db.get(event_id)


def wait_until(predicate, timeout: float = 10.0, interval: float = 0.05) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())
