"""OpenCV motion detection.

Uses a Gaussian Mixture Model background subtractor (MOG2) on a downscaled
grayscale copy of each frame.  Shadows are discarded, the mask is cleaned with
morphology, tiny speckles are ignored and whole-frame brightness jumps
(lights switching, auto exposure) are filtered out as illumination changes.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

import cv2
import numpy as np

ANALYSIS_WIDTH = 480
WARMUP_FRAMES = 12
SHADOW_CUTOFF = 200  # MOG2 marks shadows as 127; real foreground is 255
BRIGHTNESS_JUMP = 18.0  # grey levels; larger mean-brightness jumps are global
GLOBAL_FOREGROUND_LIMIT = 65.0  # % of frame changed at once -> exposure/lighting


@dataclass(frozen=True)
class MotionResult:
    ts: float
    detected: bool  # confirmed motion (consecutive frames reached)
    raw: bool  # motion signal on this single frame
    area_percent: float  # qualifying moving area, % of analysis frame
    foreground_percent: float  # raw MOG2 foreground, % of analysis frame
    global_change: bool  # whole-frame illumination jump suppressed
    warmup: bool
    components: int = 0


def sensitivity_to_var_threshold(sensitivity: float) -> float:
    """Map sensitivity 1..100 to a MOG2 variance threshold (64 -> 2, log scale).

    Higher sensitivity means a lower threshold, so subtler pixel changes count
    as foreground.  The default (55) lands around 10, slightly more sensitive
    than OpenCV's default of 16, while 100 still ignores ordinary sensor noise
    in normal lighting.
    """
    s = min(100.0, max(1.0, float(sensitivity)))
    return 64.0 * (2.0 / 64.0) ** ((s - 1.0) / 99.0)


class MotionDetector:
    """Stateful background-subtraction detector. One instance per monitor."""

    def __init__(
        self,
        sensitivity: float = 55.0,
        min_area_percent: float = 0.6,
        confirm_frames: int = 2,
        analysis_width: int = ANALYSIS_WIDTH,
        warmup_frames: int = WARMUP_FRAMES,
    ):
        self._lock = threading.Lock()
        self._analysis_width = int(analysis_width)
        self._warmup_frames = int(warmup_frames)
        self._sensitivity = float(sensitivity)
        self._min_area_percent = float(min_area_percent)
        self._confirm_frames = max(1, int(confirm_frames))
        self._var_threshold = sensitivity_to_var_threshold(self._sensitivity)
        self._k_open = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        self._k_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        self._bg: cv2.BackgroundSubtractorMOG2 | None = None
        self._bg_shape: tuple[int, int] | None = None
        self._analyzed = 0
        self._consecutive = 0
        self._brightness_ema: float | None = None

    # ---------------------------------------------------------------- config
    def set_params(
        self,
        *,
        sensitivity: float | None = None,
        min_area_percent: float | None = None,
        confirm_frames: int | None = None,
    ) -> None:
        with self._lock:
            if sensitivity is not None:
                self._sensitivity = float(sensitivity)
                new_threshold = sensitivity_to_var_threshold(self._sensitivity)
                if abs(new_threshold - self._var_threshold) > 1e-6:
                    self._var_threshold = new_threshold
                    if self._bg is not None:
                        self._bg.setVarThreshold(self._var_threshold)
            if min_area_percent is not None:
                self._min_area_percent = float(min_area_percent)
            if confirm_frames is not None:
                self._confirm_frames = max(1, int(confirm_frames))

    def params(self) -> dict[str, float]:
        with self._lock:
            return {
                "sensitivity": self._sensitivity,
                "min_area_percent": self._min_area_percent,
                "confirm_frames": self._confirm_frames,
                "var_threshold": round(self._var_threshold, 2),
            }

    def reset(self) -> None:
        """Drop the learned background model and re-enter warm-up."""
        with self._lock:
            self._bg = None
            self._bg_shape = None
            self._analyzed = 0
            self._consecutive = 0
            self._brightness_ema = None

    # ------------------------------------------------------------------ core
    def process(self, frame_bgr: np.ndarray, ts: float) -> MotionResult:
        with self._lock:
            return self._process_locked(frame_bgr, ts)

    def _process_locked(self, frame_bgr: np.ndarray, ts: float) -> MotionResult:
        if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0 or frame_bgr.ndim != 3:
            return MotionResult(ts, False, False, 0.0, 0.0, False, True, 0)

        h, w = frame_bgr.shape[:2]
        if w > self._analysis_width:
            scale = self._analysis_width / float(w)
            small = cv2.resize(
                frame_bgr,
                (self._analysis_width, max(2, int(round(h * scale)))),
                interpolation=cv2.INTER_AREA,
            )
        else:
            small = frame_bgr
        sh, sw = small.shape[:2]

        if self._bg is None or self._bg_shape != (sh, sw):
            self._bg = cv2.createBackgroundSubtractorMOG2(
                history=300,
                varThreshold=float(self._var_threshold),
                detectShadows=True,
            )
            self._bg_shape = (sh, sw)
            self._analyzed = 0
            self._consecutive = 0
            self._brightness_ema = None

        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (5, 5), 0)

        # Whole-frame brightness jump detection (lights on/off, auto exposure).
        mean = float(gray.mean())
        if self._brightness_ema is None:
            self._brightness_ema = mean
        delta = mean - self._brightness_ema
        self._brightness_ema = self._brightness_ema * 0.9 + mean * 0.1

        fg = self._bg.apply(gray)
        mask = np.where(fg > SHADOW_CUTOFF, 255, 0).astype(np.uint8)
        frame_area = float(mask.size)
        foreground_percent = float(cv2.countNonZero(mask)) * 100.0 / frame_area
        global_change = abs(delta) > BRIGHTNESS_JUMP or foreground_percent > GLOBAL_FOREGROUND_LIMIT
        self._analyzed += 1

        if self._analyzed <= self._warmup_frames:
            self._consecutive = 0
            return MotionResult(ts, False, False, 0.0, foreground_percent, global_change, True, 0)

        if global_change:
            self._consecutive = 0
            return MotionResult(ts, False, False, 0.0, foreground_percent, True, False, 0)

        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, self._k_open)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, self._k_close)
        mask = cv2.dilate(mask, self._k_close)

        count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)
        noise_floor = max(8, int(frame_area * 0.0001))
        if count > 1:
            areas = stats[1:, cv2.CC_STAT_AREA]
            significant = areas[areas >= noise_floor]
            area = float(significant.sum()) if significant.size else 0.0
            components = int(significant.size)
        else:
            area = 0.0
            components = 0
        area_percent = area * 100.0 / frame_area
        raw = area_percent >= self._min_area_percent

        if raw:
            self._consecutive += 1
        else:
            self._consecutive = 0
        detected = raw and self._consecutive >= self._confirm_frames
        return MotionResult(
            ts=ts,
            detected=detected,
            raw=raw,
            area_percent=round(area_percent, 3),
            foreground_percent=round(foreground_percent, 3),
            global_change=False,
            warmup=False,
            components=components,
        )
