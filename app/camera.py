"""Webcam discovery, capture and frame distribution.

A single capture thread per selected camera owns the device.  Frames are
encoded to JPEG once, pushed into a bounded :class:`FrameHub` ring buffer and
shared by the live preview, the motion detector and the recording engine, so
no other process or browser ever opens the camera directly.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Protocol

import cv2
import numpy as np

log = logging.getLogger(__name__)

# Camera states exposed through the API
CAM_STOPPED = "stopped"
CAM_CONNECTING = "connecting"
CAM_STREAMING = "streaming"
CAM_UNAVAILABLE = "unavailable"

_INTEGRATED_KEYWORDS = (
    "integrated",
    "built-in",
    "builtin",
    "internal",
    "facetime",
    "easycamera",
    "truevision",
    "user facing",
    "front camera",
    "laptop",
    "ir camera",
)


@dataclass(frozen=True)
class Frame:
    """One compressed captured frame. Raw pixels are never stored in the ring."""

    seq: int
    ts: float  # wall-clock time (time.time()) when the frame was captured
    mono: float  # monotonic clock (time.monotonic()) for gap-free pacing
    jpeg: bytes
    width: int
    height: int


class CameraSource(Protocol):
    """Minimal capture source interface (pluggable for tests)."""

    def open(self) -> bool: ...
    def read(self) -> tuple[bool, np.ndarray | None]: ...
    def release(self) -> None: ...


class OpenCVCameraSource:
    """OpenCV capture source with DirectShow -> Media Foundation fallback."""

    def __init__(self, device: int, width: int, height: int, fps: int):
        self.device = int(device)
        self.width = int(width)
        self.height = int(height)
        self.fps = int(fps)
        self._cap: cv2.VideoCapture | None = None
        self.backend_name = ""

    def _backends(self) -> list[tuple[str, int]]:
        if os.name == "nt":
            return [("DirectShow", cv2.CAP_DSHOW), ("MediaFoundation", cv2.CAP_MSMF)]
        if sys.platform == "darwin":
            return [("AVFoundation", cv2.CAP_AVFOUNDATION)]
        return [("V4L2", cv2.CAP_V4L2), ("Any", cv2.CAP_ANY)]

    def open(self) -> bool:
        self.release()
        for name, backend in self._backends():
            cap = cv2.VideoCapture(self.device, backend)
            if not cap.isOpened():
                cap.release()
                continue
            try:
                # MJPG keeps USB bandwidth low and allows higher resolutions/fps.
                cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
                cap.set(cv2.CAP_PROP_FPS, self.fps)
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            except cv2.error:  # pragma: no cover - backend specific quirks
                pass
            self._cap = cap
            self.backend_name = name
            return True
        return False

    def read(self) -> tuple[bool, np.ndarray | None]:
        if self._cap is None:
            return False, None
        try:
            ok, frame = self._cap.read()
        except cv2.error:  # pragma: no cover - camera unplugged mid-read
            return False, None
        if not ok or frame is None or getattr(frame, "size", 0) == 0:
            return False, None
        return True, frame

    def release(self) -> None:
        cap, self._cap = self._cap, None
        if cap is not None:
            try:
                cap.release()
            except Exception:  # pragma: no cover
                pass


class FrameHub:
    """Thread-safe shared frame buffer between capture, preview and consumers."""

    def __init__(self, pre_roll_seconds: float = 3.0, fps: float = 20.0):
        self._cond = threading.Condition()
        self._pre_roll_seconds = float(pre_roll_seconds)
        self._fps = max(1.0, float(fps))
        self._frames: deque[Frame] = deque(maxlen=self._maxlen())
        self._seq = 0
        self._session = 0
        self._streaming = False
        self._latest: Frame | None = None
        self._latest_raw: np.ndarray | None = None
        self._latest_raw_seq = -1
        self._latest_raw_ts = 0.0

    def _maxlen(self) -> int:
        # Pre-roll window plus one extra second of slack for the recorder writer.
        return max(4, int(round(self._pre_roll_seconds * self._fps)) + int(self._fps) + 4)

    # ------------------------------------------------------------ structure
    def configure(self, pre_roll_seconds: float, fps: float) -> None:
        with self._cond:
            self._pre_roll_seconds = max(0.0, float(pre_roll_seconds))
            self._fps = max(1.0, float(fps))
            self._frames = deque(maxlen=self._maxlen())

    def reset(self) -> int:
        """Start a new capture session (camera connected or reconfigured)."""
        with self._cond:
            self._frames = deque(maxlen=self._maxlen())
            self._latest = None
            self._latest_raw = None
            self._latest_raw_seq = -1
            self._streaming = True
            self._session += 1
            self._cond.notify_all()
            return self._session

    def clear(self) -> None:
        """Camera stopped or lost: drop buffered frames but keep the sequence."""
        with self._cond:
            self._streaming = False
            self._frames.clear()
            self._latest = None
            self._latest_raw = None
            self._cond.notify_all()

    def wake(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def wait_change(self, timeout: float) -> None:
        """Block until a frame/state change is published or the timeout expires."""
        with self._cond:
            self._cond.wait(timeout)

    # -------------------------------------------------------------- publish
    def publish(self, jpeg: bytes, raw: np.ndarray, ts: float, mono: float | None = None) -> int:
        with self._cond:
            self._seq += 1
            frame = Frame(self._seq, ts, time.monotonic() if mono is None else mono, jpeg,
                          int(raw.shape[1]), int(raw.shape[0]))
            self._frames.append(frame)
            self._latest = frame
            self._latest_raw = raw
            self._latest_raw_seq = self._seq
            self._latest_raw_ts = ts
            self._cond.notify_all()
            return self._seq

    # ----------------------------------------------------------------- read
    @property
    def session(self) -> int:
        with self._cond:
            return self._session

    @property
    def seq(self) -> int:
        with self._cond:
            return self._seq

    @property
    def streaming(self) -> bool:
        with self._cond:
            return self._streaming

    def latest_jpeg(self) -> Frame | None:
        with self._cond:
            return self._latest

    def latest_raw(self) -> tuple[int, np.ndarray | None, float]:
        with self._cond:
            return self._latest_raw_seq, self._latest_raw, self._latest_raw_ts

    def last_frames(self, count: int) -> list[Frame]:
        with self._cond:
            if count <= 0:
                return []
            return list(self._frames)[-count:]

    def frames_after(self, seq: int) -> list[Frame]:
        with self._cond:
            return [f for f in self._frames if f.seq > seq]

    def wait_for_frames(self, after_seq: int, timeout: float) -> list[Frame]:
        with self._cond:
            pending = [f for f in self._frames if f.seq > after_seq]
            if not pending and timeout > 0:
                self._cond.wait(timeout)
                pending = [f for f in self._frames if f.seq > after_seq]
            return pending

    def wait_latest_jpeg(self, after_seq: int, timeout: float) -> Frame | None:
        with self._cond:
            frame = self._latest
            if frame is not None and frame.seq > after_seq:
                return frame
            if timeout > 0:
                self._cond.wait(timeout)
            frame = self._latest
            if frame is not None and frame.seq > after_seq:
                return frame
            return None

    def wait_raw_after(self, after_seq: int, timeout: float) -> tuple[int, np.ndarray | None, float]:
        with self._cond:
            if self._latest_raw_seq <= after_seq and timeout > 0:
                self._cond.wait(timeout)
            return self._latest_raw_seq, self._latest_raw, self._latest_raw_ts


# --------------------------------------------------------------------------
# Device discovery
# --------------------------------------------------------------------------
def _dshow_device_names(timeout: float = 7.0) -> list[str]:
    """Return DirectShow capture device names in index order (Windows only).

    Runs in a short-lived subprocess so a broken COM registration can never
    take the server down, and the subprocess can be killed on timeout.
    """
    if os.name != "nt":
        return []
    code = (
        "import json,sys\n"
        "try:\n"
        "    from pygrabber.dshow_graph import FilterGraph\n"
        "    sys.stdout.write(json.dumps(FilterGraph().get_input_devices() or []))\n"
        "except Exception:\n"
        "    sys.stdout.write('[]')\n"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        data = json.loads((proc.stdout or "[]").strip() or "[]")
        if isinstance(data, list):
            return [str(item) for item in data]
    except Exception as exc:  # pragma: no cover - optional enrichment
        log.debug("Camera name enumeration unavailable: %s", type(exc).__name__)
    return []


def is_external_camera_name(name: str | None) -> bool | None:
    """Heuristic: is this capture device an external USB camera?"""
    if not name:
        return None
    lower = name.lower()
    return not any(keyword in lower for keyword in _INTEGRATED_KEYWORDS)


def pick_primary_camera(devices: list[dict[str, Any]]) -> int | None:
    """Prefer an available external USB camera; fall back to the first available."""
    available = [d for d in devices if d.get("available")]
    if not available:
        return None
    external = [d for d in available if d.get("external") is True]
    return int((external or available)[0]["index"])


def probe_devices(
    source_factory: Callable[[int, int, int, int], CameraSource] | None = None,
    max_devices: int = 5,
    include_names: bool = True,
) -> list[dict[str, Any]]:
    """Enumerate capture devices and check which ones can actually deliver frames.

    Only call this while no capture thread is using the cameras.
    """
    factory = source_factory or OpenCVCameraSource
    names = _dshow_device_names() if include_names else []
    index_count = max(max_devices, len(names))
    devices: list[dict[str, Any]] = []
    for index in range(index_count):
        name = names[index] if index < len(names) and names[index] else None
        source = factory(index, 640, 480, 15)
        available = False
        backend = ""
        width = height = 0
        try:
            if source.open():
                for attempt in range(8):
                    ok, frame = source.read()
                    if ok and frame is not None and getattr(frame, "size", 0):
                        available = True
                        height, width = frame.shape[:2]
                        break
                    time.sleep(0.12)
                backend = str(getattr(source, "backend_name", "") or "")
        except Exception as exc:  # pragma: no cover - defective driver
            log.debug("Probe of camera %s failed: %s", index, type(exc).__name__)
        finally:
            try:
                source.release()
            except Exception:  # pragma: no cover
                pass
        if not available and name is None:
            continue
        devices.append(
            {
                "index": index,
                "name": name,
                "label": f"Camera {index}" + (f" - {name}" if name else ""),
                "available": available,
                "external": is_external_camera_name(name),
                "backend": backend,
                "width": width,
                "height": height,
            }
        )
    return devices


def describe_device(index: int, devices: list[dict[str, Any]] | None = None) -> str:
    for device in devices or []:
        if int(device.get("index", -1)) == int(index) and device.get("name"):
            return f"Camera {index} ({device['name']})"
    return f"Camera {index}"


# --------------------------------------------------------------------------
# Capture manager
# --------------------------------------------------------------------------
class CameraManager:
    """Owns the single capture thread and publishes frames into a FrameHub."""

    def __init__(
        self,
        hub: FrameHub,
        activity: Any,
        source_factory: Callable[[int, int, int, int], CameraSource] | None = None,
        retry_interval: float = 2.0,
        jpeg_quality: int | None = None,
    ):
        self.hub = hub
        self.activity = activity
        self._custom_factory = source_factory is not None
        self._factory = source_factory or OpenCVCameraSource
        self._retry_interval = float(retry_interval)
        self._jpeg_quality = jpeg_quality
        self._lock = threading.RLock()
        self._state_cond = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = CAM_STOPPED
        self._error: str | None = None
        self._device = -1
        self._req_w, self._req_h, self._req_fps = 1280, 720, 20
        self._actual_w, self._actual_h = 0, 0
        self._measured_fps = 0.0
        self._fps_window: deque[float] = deque(maxlen=40)
        self._connected_since: float | None = None
        self._backend = ""
        self._last_frame_ts: float | None = None
        self._frames_published = 0

    # ---------------------------------------------------------------- state
    def _set_state(self, state: str, error: str | None = None, **fields: Any) -> None:
        with self._state_cond:
            changed = (state != self._state) or (error != self._error)
            self._state = state
            self._error = error
            for key, value in fields.items():
                setattr(self, key, value)
            self._state_cond.notify_all()

    @property
    def is_streaming(self) -> bool:
        with self._lock:
            return self._state == CAM_STREAMING

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def info(self) -> dict[str, Any]:
        with self._lock:
            return {
                "state": self._state,
                "error": self._error,
                "device_index": self._device,
                "requested_width": self._req_w,
                "requested_height": self._req_h,
                "requested_fps": self._req_fps,
                "width": self._actual_w,
                "height": self._actual_h,
                "measured_fps": round(self._measured_fps, 1),
                "connected_since": self._connected_since,
                "backend": self._backend,
                "last_frame_ts": self._last_frame_ts,
            }

    def wait_until_streaming(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._state_cond:
            while self._state != CAM_STREAMING:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._state_cond.wait(min(remaining, 0.25))
            return True

    # ------------------------------------------------------------ discovery
    def probe(self) -> list[dict[str, Any]]:
        """Enumerate and test cameras. Only call while the camera is not in use."""
        return probe_devices(
            source_factory=self._factory,
            include_names=not self._custom_factory,
        )

    # ------------------------------------------------------------ lifecycle
    def start(self, device: int, width: int, height: int, fps: int) -> None:
        self.stop()
        with self._lock:
            self._device = int(device)
            self._req_w, self._req_h, self._req_fps = int(width), int(height), int(fps)
            self._actual_w = self._actual_h = 0
            self._measured_fps = 0.0
            self._connected_since = None
            self._backend = ""
            self._last_frame_ts = None
            self._fps_window.clear()
            self._state = CAM_CONNECTING
            self._error = None
            self._stop = threading.Event()
            self._thread = threading.Thread(
                target=self._run,
                args=(self._device, self._req_w, self._req_h, self._req_fps, self._stop),
                name="camera-capture",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 6.0) -> None:
        with self._lock:
            thread = self._thread
            stop_event = self._stop
        stop_event.set()
        self.hub.wake()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
            if thread.is_alive():  # pragma: no cover - stuck driver read
                log.warning("Camera capture thread did not stop within %.1fs", timeout)
        with self._lock:
            self._thread = None
        self.hub.clear()
        self._set_state_stopped()

    def _set_state_stopped(self) -> None:
        with self._state_cond:
            self._state = CAM_STOPPED
            self._error = None
            self._measured_fps = 0.0
            self._connected_since = None
            self._actual_w = 0
            self._actual_h = 0
            self._state_cond.notify_all()

    # --------------------------------------------------------------- capture
    def _publish(self, frame: np.ndarray, fps: int) -> None:
        ts = time.time()
        h, w = frame.shape[:2]
        quality = self._jpeg_quality
        if quality is None:
            quality = 88 if w * h <= 1280 * 720 else 84
        try:
            ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
        except cv2.error:  # pragma: no cover
            return
        if not ok:
            return
        jpeg = buf.tobytes()
        self.hub.publish(jpeg, frame, ts, time.monotonic())
        with self._lock:
            window = self._fps_window
            window.append(ts)
            while window and ts - window[0] > 3.0:
                window.popleft()
            if len(window) >= 2 and window[-1] > window[0]:
                self._measured_fps = (len(window) - 1) / (window[-1] - window[0])
            self._last_frame_ts = ts
            self._actual_w, self._actual_h = w, h
            self._frames_published += 1

    def _run(self, device: int, width: int, height: int, fps: int, stop: threading.Event) -> None:
        retry = self._retry_interval
        first_cycle = True
        while not stop.is_set():
            source = self._factory(device, width, height, fps)
            opened = False
            try:
                opened = bool(source.open())
            except Exception as exc:  # pragma: no cover - driver failure
                log.warning("Opening camera %s raised %s", device, type(exc).__name__)
            if stop.is_set():
                try:
                    source.release()
                except Exception:
                    pass
                break
            if not opened:
                try:
                    source.release()
                except Exception:
                    pass
                self.hub.clear()
                self._set_state(
                    CAM_UNAVAILABLE,
                    f"Camera {device} is not available (unplugged or in use by another app). Retrying...",
                )
                if first_cycle:
                    self.activity.add(
                        "warning",
                        f"Camera {device} not available - retrying every {retry:g}s",
                    )
                first_cycle = False
                stop.wait(retry)
                continue

            # Verify that the opened camera actually delivers frames.
            first_frame: np.ndarray | None = None
            for _ in range(12):
                if stop.is_set():
                    break
                try:
                    ok, frame = source.read()
                except Exception:  # pragma: no cover
                    ok, frame = False, None
                if ok and frame is not None and getattr(frame, "size", 0):
                    first_frame = frame
                    break
                time.sleep(0.12)
            if stop.is_set():
                try:
                    source.release()
                except Exception:
                    pass
                break
            if first_frame is None:
                try:
                    source.release()
                except Exception:
                    pass
                self.hub.clear()
                self._set_state(
                    CAM_UNAVAILABLE,
                    f"Camera {device} opened but returned no video. Retrying...",
                )
                first_cycle = False
                stop.wait(retry)
                continue

            backend = str(getattr(source, "backend_name", "") or "")
            with self._lock:
                self._fps_window.clear()
                self._backend = backend
            self.hub.reset()
            self._set_state(CAM_STREAMING, None, _connected_since=time.time(), _backend=backend)
            self._publish(first_frame, fps)
            h, w = first_frame.shape[:2]
            self.activity.add(
                "success",
                f"Camera {device} connected ({w}x{h} @ {fps} fps via {backend or 'default backend'})",
            )

            failures = 0
            while not stop.is_set():
                try:
                    ok, frame = source.read()
                except Exception:  # pragma: no cover
                    ok, frame = False, None
                if stop.is_set():
                    break
                if not ok or frame is None or getattr(frame, "size", 0) == 0 or frame.ndim != 3:
                    failures += 1
                    if failures >= 10:
                        break
                    time.sleep(0.04)
                    continue
                failures = 0
                self._publish(frame, fps)

            try:
                source.release()
            except Exception:
                pass
            self.hub.clear()
            if stop.is_set():
                break
            self._set_state(CAM_UNAVAILABLE, "Camera stream lost. Reconnecting...")
            self.activity.add("warning", f"Camera {device} disconnected - waiting for it to reconnect")
            first_cycle = False
            stop.wait(retry)
