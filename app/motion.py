"""OpenCV motion detection hardened for outdoor / sun-exposed cameras.

Classic computer vision only - no neural networks, no cloud, no training data.

Pipeline
--------
1.  Downscale to 480 px wide, convert to grayscale and blur lightly.
2.  Robust illumination normalisation: every frame is affine-normalised
    (median brightness + inter-quartile contrast) to a slowly adapting
    reference.  Auto-exposure ramps, clouds passing, lights switching and
    white-balance changes therefore produce almost the same normalised image
    instead of triggering the detector.
3.  Frame-to-frame mean brightness jumps additionally pause model learning and
    suppress triggers while the exposure settles.
4.  MOG2 background subtraction on the normalised frames.  Shadows are dropped
    (MOG2 marks them 127; only values above 200 count).
5.  Whole-frame foreground above 65 % is treated as a global lighting change.
6.  Connected components are kept only when they look like a moving figure /
    major object, not like tiny flicker or light patches:

    * enough qualifying area (user's minimum motion area),
    * figure-sized bounding box (height >= 7 % of frame, width >= 2 %),
    * upright/figure-like aspect ratio (0.6 - 4.5) and fill >= 0.35,
    * not a single component covering more than half the frame,
    * **spatial tracking**: at least 5 % of the blob must overlap the previous
      frame's foreground; random flicker / jumping light patches fail,
    * **continuous movement**: at least 4 % of the blob's pixels must have
      changed by >= 5 grey levels since the previous analysed frame.  A newly
      sunlit patch or a light flicker is static after appearing and is
      rejected; a walking person / moving figure keeps changing every frame,
    * **texture-preservation guard**: when the background patch has texture
      and the foreground patch is essentially the same texture scaled or
      shifted in brightness (correlation >= 0.88), it is treated as a lighting
      change (sun patches, shadows) rather than an object.
7.  ``confirm_frames`` consecutive qualifying frames are still required before
    motion is reported as detected.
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

# Figure / major-movement gates (ratios relative to the analysis frame).
MIN_FIGURE_HEIGHT_RATIO = 0.07
MIN_FIGURE_WIDTH_RATIO = 0.02
MIN_FIGURE_ASPECT = 0.6  # bbox height / width; allows crouching, rejects flat streaks
MAX_FIGURE_ASPECT = 4.5  # rejects thin poles / branches / window-edge strips
MIN_FIGURE_FILL = 0.35  # component area / bbox area; rejects thin scattered edges
MAX_COMPONENT_AREA_PERCENT = 50.0  # single blob larger than this is suspicious

# Continuous-movement verification (rejects static light patches / flashes).
FRAME_DIFF_THRESHOLD = 5  # grey levels between consecutive normalised frames
MIN_MOVING_FRACTION = 0.04  # share of the blob's pixels that must change
MIN_TRACK_OVERLAP = 0.05  # share of the blob overlapping last frame's foreground

# Texture-preservation guard for local illumination patches.
TEXTURE_MIN_BG_STD = 2.0
TEXTURE_MIN_CUR_STD = 1.5
TEXTURE_LIGHTING_CORR = 0.88

# Illumination normalisation.
REF_ADAPT = 0.002  # slow adaptation of the reference brightness / contrast
NORM_GAIN_MIN = 0.5
NORM_GAIN_MAX = 2.0
MIN_CONTRAST = 8.0  # floor for the robust contrast statistic (grey levels)


@dataclass(frozen=True)
class MotionResult:
    ts: float
    detected: bool  # confirmed motion (consecutive frames reached)
    raw: bool  # qualifying motion signal on this single frame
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
        confirm_frames: int = 5,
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
        self._k_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
        self._bg: cv2.BackgroundSubtractorMOG2 | None = None
        self._bg_shape: tuple[int, int] | None = None
        self._analyzed = 0
        self._consecutive = 0
        self._brightness_ema: float | None = None
        self._ref_median: float | None = None
        self._ref_contrast: float | None = None
        self._prev_norm: np.ndarray | None = None
        self._prev_fg_mask: np.ndarray | None = None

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
            self._ref_median = None
            self._ref_contrast = None
            self._prev_norm = None
            self._prev_fg_mask = None

    # ------------------------------------------------------------------ core
    def process(self, frame_bgr: np.ndarray, ts: float) -> MotionResult:
        with self._lock:
            return self._process_locked(frame_bgr, ts)

    def _normalise(
        self, gray: np.ndarray, raw_mean: float
    ) -> tuple[np.ndarray, bool]:
        """Affine-normalise illumination using robust quartile statistics."""
        sample = gray[::2, ::2]
        p25, p50, p75 = np.percentile(sample, (25, 50, 75))
        contrast = max(float(p75 - p25), MIN_CONTRAST)

        if self._brightness_ema is None:
            self._brightness_ema = raw_mean
        # Compare with the previous frame (not a lagging average): sudden
        # switches / exposure steps freeze the model for a frame, while smooth
        # auto-exposure swings are normalised away without suppressing motion.
        delta = raw_mean - self._brightness_ema
        self._brightness_ema = raw_mean
        brightness_jump = abs(delta) > BRIGHTNESS_JUMP

        if self._ref_median is None or self._ref_contrast is None:
            self._ref_median = float(p50)
            self._ref_contrast = contrast
        else:
            # Adapt the reference very slowly so a permanent lighting change
            # eventually becomes the new normal, while exposure ramps are
            # cancelled out in the meantime.
            self._ref_median += REF_ADAPT * (float(p50) - self._ref_median)
            self._ref_contrast += REF_ADAPT * (contrast - self._ref_contrast)

        gain = float(self._ref_contrast) / contrast
        gain = min(NORM_GAIN_MAX, max(NORM_GAIN_MIN, gain))
        norm = (gray.astype(np.float32) - float(p50)) * gain + float(self._ref_median)
        np.clip(norm, 0, 255, out=norm)
        return norm.astype(np.uint8), brightness_jump

    @staticmethod
    def _is_lighting_only(
        cur_crop: np.ndarray, bg_crop: np.ndarray, comp_mask: np.ndarray
    ) -> bool:
        """True when the patch is just the background texture scaled in brightness."""
        values_cur = cur_crop[comp_mask].astype(np.float32)
        values_bg = bg_crop[comp_mask].astype(np.float32)
        if values_cur.size < 30:
            return False
        std_cur = float(values_cur.std())
        std_bg = float(values_bg.std())
        if std_bg < TEXTURE_MIN_BG_STD or std_cur < TEXTURE_MIN_CUR_STD:
            return False  # flat patch: cannot judge by texture
        a = values_cur - float(values_cur.mean())
        b = values_bg - float(values_bg.mean())
        denom = float(np.sqrt(float((a * a).sum()) * float((b * b).sum())))
        if denom <= 1e-6:
            return False
        corr = float((a * b).sum()) / denom
        return corr >= TEXTURE_LIGHTING_CORR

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
            self._ref_median = None
            self._ref_contrast = None
            self._prev_norm = None
            self._prev_fg_mask = None

        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (5, 5), 0)
        raw_mean = float(gray.mean())

        norm, brightness_jump = self._normalise(gray, raw_mean)

        # During a sudden exposure / brightness jump, freeze the model so the
        # lighting change is not learned as a foreground object.
        if brightness_jump:
            fg = self._bg.apply(norm, learningRate=0.0)
        else:
            fg = self._bg.apply(norm)
        mask = np.where(fg > SHADOW_CUTOFF, 255, 0).astype(np.uint8)
        raw_fg_mask = mask
        frame_area = float(mask.size)
        foreground_percent = float(cv2.countNonZero(mask)) * 100.0 / frame_area
        global_change = brightness_jump or foreground_percent > GLOBAL_FOREGROUND_LIMIT

        prev = self._prev_norm
        self._prev_norm = norm
        self._analyzed += 1

        if self._analyzed <= self._warmup_frames:
            self._consecutive = 0
            self._prev_fg_mask = raw_fg_mask.copy()
            return MotionResult(
                ts, False, False, 0.0, foreground_percent, global_change, True, 0
            )

        if global_change:
            self._consecutive = 0
            self._prev_fg_mask = None  # lighting jump: do not link across it
            return MotionResult(ts, False, False, 0.0, foreground_percent, True, False, 0)

        prev_fg = self._prev_fg_mask

        bg_img = self._bg.getBackgroundImage()
        if bg_img is not None and (bg_img.shape[:2] != norm.shape or bg_img.ndim != 2):
            bg_img = None

        moving: np.ndarray | None = None
        if prev is not None and prev.shape == norm.shape:
            moving = cv2.absdiff(norm, prev) > FRAME_DIFF_THRESHOLD

        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, self._k_open)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, self._k_close)

        count, labels, stats, _centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)
        noise_floor = max(8, int(frame_area * 0.0001))
        prev_has_fg = prev_fg is not None and cv2.countNonZero(prev_fg) > 0
        qualifying_area = 0.0
        components = 0
        if count > 1:
            for idx in range(1, count):
                area_px = int(stats[idx, cv2.CC_STAT_AREA])
                if area_px < noise_floor:
                    continue
                area_percent = area_px * 100.0 / frame_area
                if area_percent < self._min_area_percent:
                    continue
                if area_percent > MAX_COMPONENT_AREA_PERCENT:
                    continue
                x = int(stats[idx, cv2.CC_STAT_LEFT])
                y = int(stats[idx, cv2.CC_STAT_TOP])
                bw = int(stats[idx, cv2.CC_STAT_WIDTH])
                bh = int(stats[idx, cv2.CC_STAT_HEIGHT])
                if bh <= 0 or bw <= 0:
                    continue
                if bh / float(sh) < MIN_FIGURE_HEIGHT_RATIO:
                    continue  # too small / short to be a person or figure
                if bw / float(sw) < MIN_FIGURE_WIDTH_RATIO:
                    continue
                aspect = bh / float(bw)
                if aspect < MIN_FIGURE_ASPECT or aspect > MAX_FIGURE_ASPECT:
                    continue
                fill = area_px / float(bw * bh)
                if fill < MIN_FIGURE_FILL:
                    continue

                crop_mask = labels[y : y + bh, x : x + bw] == idx

                # Spatial continuity: a real figure/blob tracks from the
                # previous frame; random flickering light patches jump around.
                if prev_has_fg and prev_fg.shape == (sh, sw):
                    overlap = int(
                        np.count_nonzero(
                            prev_fg[y : y + bh, x : x + bw] & crop_mask
                        )
                    )
                    if overlap < max(6, int(area_px * MIN_TRACK_OVERLAP)):
                        continue

                # Continuous-movement check: static light patches fail here.
                if moving is not None:
                    changed = int(
                        np.count_nonzero(moving[y : y + bh, x : x + bw] & crop_mask)
                    )
                    if changed < max(6, int(area_px * MIN_MOVING_FRACTION)):
                        continue

                # Texture-preservation check: illumination changes keep the
                # background texture, objects occlude / replace it.
                if bg_img is not None:
                    if self._is_lighting_only(
                        norm[y : y + bh, x : x + bw],
                        bg_img[y : y + bh, x : x + bw],
                        crop_mask,
                    ):
                        continue

                qualifying_area += area_px
                components += 1

        self._prev_fg_mask = mask.copy()
        area_percent = qualifying_area * 100.0 / frame_area
        raw = components > 0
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
