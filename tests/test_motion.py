"""Unit tests for the OpenCV motion detector (sun/lighting-hardened)."""

from __future__ import annotations

import math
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


def make_textured_background(w=480, h=360, seed=11):
    """Outdoor-like textured scene (brick / grass / foliage grain)."""
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:h, 0:w]
    img = np.zeros((h, w, 3), np.uint8)
    img[..., 0] = np.clip(150 + 40 * y / h + 20 * x / w, 0, 255).astype(np.uint8)
    img[..., 1] = np.clip(165 + 25 * y / h + 15 * x / w, 0, 255).astype(np.uint8)
    img[..., 2] = np.clip(185 + 15 * y / h + 10 * x / w, 0, 255).astype(np.uint8)
    cv2.rectangle(img, (40, 90), (190, 250), (105, 110, 140), -1)
    cv2.rectangle(img, (70, 120), (120, 175), (170, 200, 220), -1)
    noise = rng.normal(0, 9, size=(h // 2, w // 2, 3)).astype(np.float32)
    noise_img = cv2.resize(noise, (w, h), interpolation=cv2.INTER_LINEAR)
    img = np.clip(img.astype(np.float32) + noise_img, 0, 255).astype(np.uint8)
    return img


def person_frame(bg, x, y=165, w=30, h=78, color=(35, 35, 50)):
    """Simple walking figure: head, torso, offset leg phase."""
    f = bg.copy()
    cv2.ellipse(f, (x + w // 2, y - 9), (10, 11), 0, 0, 360, color, -1)
    cv2.rectangle(f, (x, y), (x + w, y + h), color, -1)
    leg = 6 if (x // 4) % 2 else 0
    cv2.rectangle(f, (x + 2 + leg, y + h), (x + w - 2 + leg, y + h + 24), color, -1)
    return f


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


def test_tiny_movements_are_ignored_even_with_low_min_area():
    bg = make_background()
    det = MotionDetector(sensitivity=95, min_area_percent=0.03, confirm_frames=1)
    warm_up(det, bg)
    detected = False
    for i in range(10):
        frame = bg.copy()
        x = 60 + i * 12
        cv2.rectangle(frame, (x, 60), (x + 14, 78), (250, 250, 250), -1)  # tiny glint
        detected = detected or det.process(frame, 10 + i * 0.066).detected
    assert not detected


def test_minimum_area_gates_figure_sized_object():
    bg = make_background()

    def run(min_area: float) -> bool:
        det = MotionDetector(sensitivity=60, min_area_percent=min_area, confirm_frames=2)
        warm_up(det, bg)
        hit = False
        for i in range(10):
            frame = bg.copy()
            x = 30 + i * 30
            cv2.rectangle(frame, (x, 100), (x + 80, 230), (250, 250, 250), -1)
            hit = hit or det.process(frame, 10 + i * 0.066).detected
        return hit

    assert run(0.4) is True
    assert run(10.0) is False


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


def test_gradual_exposure_changes_are_normalised_away():
    bg = make_textured_background()
    det = MotionDetector(sensitivity=40, min_area_percent=0.4, confirm_frames=3)
    warm_up(det, bg, 20)
    triggered = False
    for i in range(70):
        t = i / 15.0
        gain = 1.0 + 0.22 * math.sin(2 * math.pi * t / 4.0)
        offset = 26 * math.sin(2 * math.pi * t / 3.0)
        frame = np.clip(bg.astype(np.float32) * gain + offset, 0, 255).astype(np.uint8)
        triggered = triggered or det.process(frame, 20 + t).detected
    assert not triggered


def test_static_sun_patch_is_ignored():
    bg = make_textured_background()
    det = MotionDetector(sensitivity=40, min_area_percent=0.4, confirm_frames=3)
    warm_up(det, bg, 20)
    triggered = False
    for i in range(25):
        frame = bg.copy()
        if i >= 5:
            patch = frame[100:260, 240:350].astype(np.float32) * 1.15 + 25
            frame[100:260, 240:350] = np.clip(patch, 0, 255).astype(np.uint8)
        triggered = triggered or det.process(frame, 20 + i * 0.066).detected
    assert not triggered


def test_moving_sun_patch_that_preserves_texture_is_ignored():
    bg = make_textured_background()
    det = MotionDetector(sensitivity=40, min_area_percent=0.4, confirm_frames=3)
    warm_up(det, bg, 20)
    triggered = False
    for i in range(60):
        frame = bg.copy()
        x = 150 + i * 2
        y = 100
        if x + 95 <= bg.shape[1]:
            patch = frame[y : y + 170, x : x + 95].astype(np.float32) * 1.16 + 22
            frame[y : y + 170, x : x + 95] = np.clip(patch, 0, 255).astype(np.uint8)
        triggered = triggered or det.process(frame, 20 + i * 0.066).detected
    assert not triggered


def test_dappled_light_flicker_is_ignored():
    bg = make_textured_background()
    h, w = bg.shape[:2]
    det = MotionDetector(sensitivity=40, min_area_percent=0.4, confirm_frames=3)
    warm_up(det, bg, 20)
    triggered = False
    for i in range(50):
        frame = bg.copy()
        for k in range(4):
            x = (i * 37 + k * 91) % (w - 45)
            y = (i * 23 + k * 53) % (h - 55)
            patch = frame[y : y + 48, x : x + 38].astype(np.float32) * 1.15 + 20
            frame[y : y + 48, x : x + 38] = np.clip(patch, 0, 255).astype(np.uint8)
        triggered = triggered or det.process(frame, 20 + i * 0.066).detected
    assert not triggered


def test_sensor_noise_is_ignored_even_at_high_sensitivity():
    bg = make_background()
    for sensitivity in (5, 100):
        det = MotionDetector(sensitivity=sensitivity, min_area_percent=0.4, confirm_frames=2)
        warm_up(det, bg)
        rng = np.random.default_rng(42)
        hit = False
        for i in range(20):
            frame = np.clip(
                bg.astype(np.int16) + rng.integers(-10, 11, size=bg.shape, dtype=np.int16),
                0,
                255,
            ).astype(np.uint8)
            hit = hit or det.process(frame, 30 + i * 0.066).detected
        assert hit is False


def test_walking_figure_is_detected_through_exposure_swing():
    bg = make_textured_background()
    det = MotionDetector(sensitivity=40, min_area_percent=0.6, confirm_frames=5)
    warm_up(det, bg, 20)
    detected = False
    for i in range(40):
        frame = person_frame(bg, 40 + i * 5)
        t = i / 15.0
        frame = np.clip(
            frame.astype(np.float32) * (1.0 + 0.12 * math.sin(2 * math.pi * t / 2.0))
            + 15 * math.sin(2 * math.pi * t / 2.7),
            0,
            255,
        ).astype(np.uint8)
        detected = detected or det.process(frame, 20 + t).detected
    assert detected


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
