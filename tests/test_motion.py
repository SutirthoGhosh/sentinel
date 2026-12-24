"""Unit tests for the OpenCV motion detector."""

from __future__ import annotations

import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.motion import MotionDetector, sensitivity_to_var_threshold  # noqa: E402


def make_background(w=480, h=360, seed=7):
    rng = np.random.default_rng(seed)
    base = rng.integers(50, 110, size=(h // 8, w // 8, 3), dtype=np.uint8)
    img = cv2.resize(base, (w, h), interpolation=cv2.INTER_LINEAR)
    cv2.rectangle(img, (40, 40), (140, 120), (190, 180, 170), -1)
    cv2.circle(img, (360, 270), 40, (120, 200, 230), -1)
    return img


def warm_up(det: MotionDetector, bg: np.ndarray, frames: int = 15, start: float = 0.0) -> list:
    results = []
    for i in range(frames):
        results.append(det.process(bg.copy(), start + i * 0.066))
    return results


def test_sensitivity_mapping_is_monotonic():
    values = [sensitivity_to_var_threshold(s) for s in (1, 25, 50, 75, 100)]
    assert all(a > b for a, b in zip(values, values[1:]))
    assert values[0] == 64.0 and values[-1] == 2.0


def test_static_scene_never_triggers():
    bg = make_background()
    det = MotionDetector(sensitivity=60, min_area_percent=0.4, confirm_frames=2)
    results = warm_up(det, bg, 40)
    assert all(not r.detected and not r.raw for r in results)
    assert results[0].warmup is True
    assert results[-1].warmup is False
    assert results[-1].area_percent == 0.0


def test_moving_object_is_detected_after_confirmation():
    bg = make_background()
    det = MotionDetector(sensitivity=60, min_area_percent=0.4, confirm_frames=3)
    warm_up(det, bg)
    flags = []
    for i in range(8):
        frame = bg.copy()
        x = 30 + i * 45
        cv2.rectangle(frame, (x, 150), (x + 110, 260), (250, 250, 250), -1)
        flags.append(det.process(frame, 10 + i * 0.066))
    assert flags[0].raw is True and flags[0].detected is False  # confirmation pending
    assert flags[1].detected is False
    assert flags[2].detected is True
    assert flags[2].area_percent > 2.0
    assert flags[2].components >= 1
    assert all(not f.warmup for f in flags)


def test_confirmation_needs_two_consecutive_signal_frames():
    bg = make_background()
    det = MotionDetector(sensitivity=60, min_area_percent=0.4, confirm_frames=2)
    warm_up(det, bg)
    first = None
    for i in range(6):
        frame = bg.copy()
        x = 30 + i * 40
        cv2.rectangle(frame, (x, 120), (x + 120, 260), (250, 250, 250), -1)
        r = det.process(frame, 5.0 + i * 0.066)
        if first is None:
            first = r
            # The first frame above threshold signals motion but is not yet confirmed.
            assert r.raw is True and r.detected is False
        elif i == 1:
            assert r.detected is True  # second consecutive frame confirms it
    assert first is not None


def test_small_object_respects_minimum_area():
    bg = make_background()
    det = MotionDetector(sensitivity=60, min_area_percent=1.5, confirm_frames=1)
    warm_up(det, bg)
    detected = False
    for i in range(10):
        frame = bg.copy()
        x = 60 + i * 12
        cv2.rectangle(frame, (x, 60), (x + 9, 70), (250, 250, 250), -1)  # ~90 px = 0.05 %
        if det.process(frame, 10 + i * 0.066).detected:
            detected = True
    assert not detected

    # The same object is detected once the minimum area is lowered.
    det_low = MotionDetector(sensitivity=95, min_area_percent=0.03, confirm_frames=1)
    warm_up(det_low, bg)
    results = []
    for i in range(10):
        frame = bg.copy()
        x = 60 + i * 12
        cv2.rectangle(frame, (x, 60), (x + 14, 78), (250, 250, 250), -1)
        results.append(det_low.process(frame, 10 + i * 0.066))
    assert any(r.detected for r in results)


def test_whole_frame_lighting_change_is_ignored():
    bg = make_background()
    det = MotionDetector(sensitivity=60, min_area_percent=0.4, confirm_frames=2)
    warm_up(det, bg)
    triggered = False
    # Lights switch on (brightness jumps by +40) and stay on.
    bright = np.clip(bg.astype(np.int16) + 40, 0, 255).astype(np.uint8)
    for i in range(20):
        r = det.process(bright.copy(), 20 + i * 0.066)
        triggered = triggered or r.detected
    # Lights switch off again.
    for i in range(20):
        r = det.process(bg.copy(), 22 + i * 0.066)
        triggered = triggered or r.detected
    assert not triggered


def test_sensitivity_controls_noise_tolerance():
    bg = make_background()
    rng = np.random.default_rng(42)
    noise = rng.integers(-7, 8, size=bg.shape, dtype=np.int16)

    def run(sensitivity: int) -> bool:
        det = MotionDetector(sensitivity=sensitivity, min_area_percent=0.4, confirm_frames=2)
        warm_up(det, bg)
        hit = False
        for i in range(12):
            frame = np.clip(
                bg.astype(np.int16) + rng.integers(-10, 11, size=bg.shape, dtype=np.int16), 0, 255
            ).astype(np.uint8)
            hit = hit or det.process(frame, 30 + i * 0.066).detected
        return hit

    assert run(5) is False  # low sensitivity ignores sensor-like noise
    assert run(100) is True  # high sensitivity reacts to the same noise


def test_shadow_only_changes_are_ignored():
    bg = make_background()
    det = MotionDetector(sensitivity=60, min_area_percent=0.4, confirm_frames=2)
    warm_up(det, bg)
    triggered = False
    # A moderately darker copy of a moving rectangle is treated as a shadow by MOG2.
    for i in range(12):
        frame = bg.copy()
        x = 40 + i * 25
        patch = frame[140:260, x : x + 100].astype(np.float32) * 0.65
        frame[140:260, x : x + 100] = patch.astype(np.uint8)
        triggered = triggered or det.process(frame, 40 + i * 0.066).detected
    assert not triggered


def test_reset_discards_learned_background():
    bg = make_background()
    det = MotionDetector(sensitivity=60, min_area_percent=0.4, confirm_frames=1)
    warm_up(det, bg)
    det.reset()
    r = det.process(bg.copy(), 1.0)
    assert r.warmup is True and not r.detected
