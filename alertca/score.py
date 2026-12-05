"""Per-frame "drama" metrics: how much of the sky is lit up in fiery colours."""

from __future__ import annotations

import cv2
import numpy as np

ANALYSIS_SIZE = (480, 270)   # (w, h)
SKY_FRACTION = 0.42          # top part of the frame treated as sky


def overlay_mask(h: int, w: int) -> np.ndarray:
    """255 where the image is real scene, 0 over ALERTCalifornia's burned-in overlays
    (logo top-left, status bar along the bottom)."""
    m = np.full((h, w), 255, np.uint8)
    m[: int(h * 0.17), : int(w * 0.33)] = 0
    m[h - bottom_bar_height(h):, :] = 0
    return m


def bottom_bar_height(h: int) -> int:
    return int(round(h * 0.04))


def frame_metrics(img_bgr: np.ndarray) -> dict:
    small = cv2.resize(img_bgr, ANALYSIS_SIZE, interpolation=cv2.INTER_AREA)
    h, w = small.shape[:2]
    mask = overlay_mask(h, w) > 0
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    hue, sat, val = hsv[..., 0], hsv[..., 1], hsv[..., 2]

    sky = np.zeros((h, w), bool)
    sky[: int(h * SKY_FRACTION)] = True
    sky &= mask
    lit = sky & (val >= 40)

    # Red / orange / pink / magenta (OpenCV hue is 0-180).
    fiery = sky & ((hue <= 22) | (hue >= 145)) & (sat >= 80) & (val >= 60)
    warm_pct = 100.0 * fiery.sum() / max(int(sky.sum()), 1)
    sky_sat = float(sat[lit].mean()) if lit.any() else 0.0

    scene = mask
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    return {
        "warm": round(float(warm_pct), 2),
        "sky_sat": round(sky_sat, 1),
        "luma": round(float(gray[scene].mean()), 1),
        "sat": round(float(sat[scene].mean()), 1),
        "score": drama_score(float(warm_pct), sky_sat),
    }


def drama_score(warm_pct: float, sky_sat: float) -> float:
    """0-10. Mostly driven by the share of fiery sky, with a little credit for saturation."""
    warm_part = min(warm_pct / 45.0, 1.0)
    sat_part = min(max(sky_sat - 50.0, 0.0) / 110.0, 1.0)
    return round(float(10.0 * (0.75 * warm_part + 0.25 * sat_part)), 2)


def is_night_mode(metrics: dict) -> bool:
    """Axis cameras switch to black-and-white in the dark."""
    return metrics.get("sat", 255) < 6
