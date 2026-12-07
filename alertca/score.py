"""Per-frame "drama" metrics: how much of the sky is lit up in fiery colours."""

from __future__ import annotations

import cv2
import numpy as np

ANALYSIS_SIZE = (480, 270)   # (w, h)
SKY_FRACTION = 0.42          # top part of the frame treated as sky
PRIVACY_MASK_MAX = 0.05      # scene share of solid digital privacy-mask blocks that disqualifies a view
_FLAT_KERNEL = np.ones((5, 5), np.uint8)


def overlay_mask(h: int, w: int) -> np.ndarray:
    """255 where the image is real scene, 0 over ALERTCalifornia's burned-in overlays
    (logo top-left, status bar along the bottom)."""
    m = np.full((h, w), 255, np.uint8)
    m[: int(h * 0.17), : int(w * 0.33)] = 0
    m[h - bottom_bar_height(h):, :] = 0
    return m


def bottom_bar_height(h: int) -> int:
    return int(round(h * 0.04))


def privacy_mask_share(img_bgr: np.ndarray, *, resized: bool = False) -> float:
    """Fraction of the visible scene (0.0-1.0) covered by Axis digital privacy-mask blocks.

    Firmware privacy masks are opaque, axis-aligned solid grey/black rectangles burned into
    the frame before JPEG encoding: zero texture (5x5 luma range <= 1.5), neutral colour
    (RGB spread <= 5), constant grey across the block (std <= 1.2), and luminance well below
    blown-out sun glare (<= 190).
    """
    s = img_bgr if resized and img_bgr.shape[:2] == (ANALYSIS_SIZE[1], ANALYSIS_SIZE[0]) \
        else cv2.resize(img_bgr, ANALYSIS_SIZE, interpolation=cv2.INTER_AREA)
    sh, sw = s.shape[:2]
    valid = np.ones((sh, sw), bool)
    valid[int(sh * 0.94):, :] = False
    valid[: int(sh * 0.17), : int(sw * 0.33)] = False
    valid[: int(sh * 0.17), int(sw * 0.88):] = False

    b = s[..., 0].astype(np.float32)
    g = s[..., 1].astype(np.float32)
    r = s[..., 2].astype(np.float32)
    gray = cv2.cvtColor(s, cv2.COLOR_BGR2GRAY).astype(np.float32)
    chroma = np.maximum(np.maximum(r, g), b) - np.minimum(np.minimum(r, g), b)
    local_range = cv2.dilate(gray, _FLAT_KERNEL) - cv2.erode(gray, _FLAT_KERNEL)
    flat = valid & (local_range <= 1.5) & (chroma <= 5.0) & (gray <= 190.0)

    num, labels, stats, _ = cv2.connectedComponentsWithStats(flat.astype(np.uint8), connectivity=4)
    denom = float(valid.sum())
    min_px = int(0.015 * denom)
    masked_px = 0
    scene_luma = float(gray[valid].mean())
    for i in range(1, num):
        area = int(stats[i, cv2.CC_STAT_AREA])
        if area < min_px:
            continue
        vals = gray[labels == i]
        bw, bh = int(stats[i, cv2.CC_STAT_WIDTH]), int(stats[i, cv2.CC_STAT_HEIGHT])
        fill = area / max(1, bw * bh)
        if vals.std() > 1.2 or fill < 0.35:
            continue
        if float(vals.mean()) < 20.0 and (fill < 0.75 or scene_luma < 40.0):
            continue
        masked_px += area
    return round(masked_px / denom, 4)


def is_privacy_masked(metrics: dict) -> bool:
    """True when solid digital privacy-mask blocks cover at least PRIVACY_MASK_MAX of the scene."""
    return metrics.get("mask", 0.0) >= PRIVACY_MASK_MAX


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
        "mask": privacy_mask_share(small, resized=True),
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
