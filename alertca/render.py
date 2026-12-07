"""Turn a folder of archived frames (<unix_ts>.jpg) into a finished highlight timelapse.

Pipeline:
  1. analyse every frame (drama score, night mode, edge map)
  2. group frames by camera view: PTZ cameras patrol and come back, so only the
     dominant view is kept and frames from other directions are dropped. The status
     bar's pan/tilt/zoom readout decides first (same readout = same view, same place,
     whatever fog, rain or a sunset did to the picture); edges place new readouts
  3. pick the highlight segment from the smoothed drama curve; drop it when the camera spent
     much of it inside a cloud (blank frames), otherwise leave the blank frames out
  4. stabilise: coarse shift from the view grouping, then one translation per frame
     solved jointly from phase correlation between frames 1-21 apart, on the static
     parts of the scene only (terrain, masts), never on clouds or overlays, measured
     tile by tile so one swaying mast or patch of glare can't drag the whole frame
  5. smooth exposure and white balance: per-channel gains that follow a smoothed trend,
     so auto-exposure / auto-WB jumps go away but the sunset still gets darker and redder
  6. crop the wobble margin and the status bar, stamp time + credit, encode H.264
  7. shake check: measure what is left of frame-to-frame motion in the finished frames
     and record it in the sidecar ("shake"), so a badly stabilised clip shows up
"""

from __future__ import annotations

import json
import logging
import math
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import cv2
import numpy as np

from .judge import Judge, Verdict, context_line
from .score import bottom_bar_height, frame_metrics, is_night_mode, is_privacy_masked, overlay_mask

log = logging.getLogger(__name__)

CLUSTER_W, CLUSTER_H = 320, 180
ALIGN_W, ALIGN_H = 960, 540
SAME_VIEW_NCC = 0.45      # edge-map correlation above which two frames show the same view
MAX_VIEW_SHIFT = 0.05     # larger jumps (fraction of width) count as a different view
KEYFRAME_MIN_RESPONSE = 0.2  # re-key a view when phase correlation to its keyframe gets this weak
BAR_SAME_MAX = 0.2        # status-bar text differing less than this in every character cell = same pose
BAR_TAIL = 560            # px (1080p) at the end of the status bar holding "© ALERTCalifornia <date time>"
TRANSIT_MAX = 2           # a readout seen this few times in a view was the camera passing through
MIN_FRAMES = 12
# Frames a minute apart (backfills from the site's 1-minute pool): the highlight takes at
# least SPARSE_MIN_FRAMES of the main view (PTZ patrols leave gaps, so that's more than
# 40 minutes) and plays at SPARSE_FPS, slower down to 5 fps when the window has fewer
# frames, so a clip lasts at least 5 s instead of a second or two.
SPARSE_CADENCE_S = 45
SPARSE_MIN_FRAMES = 40
SPARSE_FPS = 8

# Whiteout: a camera inside a cloud or thick fog sees a flat grey or tan wall. Scene detail
# (mean edge strength after a blur that hides noise and JPEG grain, at DETAIL_W wide) is ~2
# there; hazy views with just a ridge line still read ~3, clear ones 6 and up.
DETAIL_W = 480
WHITEOUT_DETAIL = 2.5                 # a bright frame below this shows nothing
WHITEOUT_MIN_LUMA = 60                # darker frames are twilight, not whiteout
WHITEOUT_MAX_SHARE = 0.4              # this share of blank frames in the highlight drops it

# Partner badge some cameras carry in the top-right corner ("IMAGE COURTESY OF PG&E",
# CAL FIRE): burned in like the logo, so it never moves and would pin alignment to zero.
BADGE_W, BADGE_H = 0.12, 0.17         # fraction of width / height

# Stabiliser (ALIGN scale)
STAB_LAGS = (1, 2, 3, 5, 8, 13, 21)   # frame pairs this far apart are compared
STAB_TILES = (6, 4)                   # columns, rows: each pair is measured tile by tile
STAB_TILE_MIN_MASK = 0.04             # share of static scene a tile needs to take part
STAB_TILE_RESPONSE = 0.1              # phase-correlation peak a tile needs to vote
STAB_AGREE = 1.0                      # px: tiles this close to the consensus agree with it
STAB_MIN_AGREE = 0.3                  # share of tile weight that must agree to use a pair
STAB_MAX_SHIFT = 25.0                 # px left between a pair after the coarse shift
STAB_FEAT_CLIP = 6.0                  # caps very strong edges so no single mast dominates
STAB_SOFT = 0.7                       # px: pairs off the fit by much more than this lose weight
STAB_PRIOR = 0.02                     # pulls frames without good pairs back to the coarse shift
MASK_NOISE_K = 3.0                    # static edges must be this many times the frame's noise floor

# Shake check on the finished video (output px, 1080p)
SHAKE_W = 960                         # frames are measured at this width
SHAKE_JUMP = 2.0                      # a frame-to-frame move above this is a visible jump
SHAKE_MAX_P95 = 1.0                   # p95 of frame-to-frame moves above this = shaky
SHAKE_MAX_JUMPS = 0                   # more jumps than this = shaky
SHAKE_MIN_TILES = 3                   # a pair is read only when this many tiles agree on its move
SHAKE_CLOSE = 1.0                     # px: a move counts only if the two-frame move confirms it this
SHAKE_CLOSE_REL = 0.15                #   closely (or within this share of the move, for big ones)
SHAKE_MIN_READ = 0.5                  # share of pairs that must be read to call a clip steady


@dataclass
class Frame:
    ts: int
    path: Path
    metrics: dict
    edges: np.ndarray
    view: int = -1
    off: tuple[float, float] = (0.0, 0.0)   # offset vs. the view's first frame, CLUSTER px
    bar: np.ndarray | None = None           # binarised pan/tilt/zoom part of the status bar
    pose: int = -1                          # index of its readout in the view's poses


# ---------------------------------------------------------------------------- helpers

def list_frames(directory: Path) -> list[tuple[int, Path]]:
    out = []
    for p in directory.glob("*.jpg"):
        try:
            out.append((int(p.stem), p))
        except ValueError:
            continue
    out.sort()
    return out


def scene_mask(h: int, w: int) -> np.ndarray:
    """overlay_mask, also without the partner badge some cameras carry top-right."""
    m = overlay_mask(h, w)
    m[: int(round(h * BADGE_H)), w - int(round(w * BADGE_W)):] = 0
    return m


_detail_masks: dict[tuple[int, int], np.ndarray] = {}


def scene_detail(img: np.ndarray) -> float:
    """Mean edge strength of the scene (overlays masked) after a 3 px blur, at DETAIL_W wide:
    about 2 for a camera inside a cloud, 6 and up for a clear view (see WHITEOUT_DETAIL)."""
    h, w = img.shape[:2]
    size = (DETAIL_W, max(1, round(DETAIL_W * h / w)))
    gray = cv2.cvtColor(cv2.resize(img, size, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    mask = _detail_masks.get(size)
    if mask is None:
        mask = _detail_masks[size] = scene_mask(size[1], size[0]) > 0
    g = cv2.GaussianBlur(gray.astype(np.float32), (0, 0), 3.0)
    mag = cv2.magnitude(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3),
                        cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3))
    return float(mag[mask].mean())


def is_blank(f: "Frame") -> bool:
    return f.metrics.get("detail", 99.0) < WHITEOUT_DETAIL and f.metrics["luma"] >= WHITEOUT_MIN_LUMA


def is_masked(f: "Frame") -> bool:
    return is_privacy_masked(f.metrics)


def _cadence(frames: list["Frame"]) -> float:
    return float(np.median(np.diff([f.ts for f in frames]))) if len(frames) > 1 else 10.0


def _sparse_rcfg(rcfg: dict, main: list["Frame"]) -> dict:
    diffs = [d for d in np.diff([f.ts for f in main]) if d >= SPARSE_CADENCE_S]
    mean_gap = float(np.mean(diffs)) if diffs else (main[-1].ts - main[0].ts) / max(1, len(main) - 1)
    return {**rcfg, "min_minutes": max(rcfg["min_minutes"], SPARSE_MIN_FRAMES * mean_gap / 60)}


def _grad(gray: np.ndarray, mask: np.ndarray, sigma: float = 1.0) -> np.ndarray:
    """Gradient magnitude, overlays zeroed, normalised to mean 1 (exposure-robust)."""
    g = cv2.GaussianBlur(gray.astype(np.float32), (0, 0), sigma)
    mag = cv2.magnitude(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3),
                        cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3))
    mag[mask == 0] = 0
    return mag / (float(mag[mask > 0].mean()) + 1e-6)


def _shifted_ncc(a: np.ndarray, b: np.ndarray, dx: float, dy: float, mask: np.ndarray) -> float:
    """Correlation of a with b moved back by (dx, dy), on the valid overlap only."""
    h, w = a.shape
    bb = cv2.warpAffine(b, np.float32([[1, 0, -dx], [0, 1, -dy]]), (w, h), flags=cv2.INTER_LINEAR)
    mx, my = int(math.ceil(abs(dx))) + 2, int(math.ceil(abs(dy))) + 2
    sel = mask[my:h - my, mx:w - mx] > 0
    x = a[my:h - my, mx:w - mx][sel]
    y = bb[my:h - my, mx:w - mx][sel]
    if x.size < 100 or x.std() < 1e-6 or y.std() < 1e-6:
        return 0.0
    return float(np.corrcoef(x, y)[0, 1])


def _bar_signature(img: np.ndarray) -> np.ndarray | None:
    """The burned-in status bar ("axis-<cam> elev:... X:+26.29 Y:-0.57 Z:1.0 <operator>
    © ALERTCalifornia <date time>") thresholded, minus the date and time at its end:
    identical text means the camera sits at the same pan/tilt/zoom. The readout comes
    from the camera itself, unlike the S3 metadata, which can lag a move."""
    h, w = img.shape[:2]
    if h < 360:
        return None
    k = h / 1080
    gray = cv2.cvtColor(img[h - int(round(31 * k)): h - int(round(3 * k))], cv2.COLOR_BGR2GRAY)
    bar = gray > 170
    # The text sits on a black box that does not always span the frame: the end of the
    # text is the last inked column on dark background, not a bright patch of scene.
    cols = np.flatnonzero(bar.any(0) & (np.median(gray, 0) < 60))
    if cols.size == 0:
        return None
    end = int(cols[-1]) - int(round(BAR_TAIL * k))
    if end < 300 * k:
        return None
    return bar[:, :end]


def _bar_diff(a: np.ndarray, b: np.ndarray) -> float:
    """Largest share of differing ink in any character-wide window (sliding by a few px),
    so a single changed digit stands out instead of averaging away."""
    n = min(a.shape[1], b.shape[1])
    cell = max(6, int(round(a.shape[0] / 2)))      # ~ one character
    if n < 4 * cell:
        return 1.0
    a, b = a[:, :n], b[:, :n]
    diff = np.concatenate([[0], np.cumsum((a ^ b).sum(0))])
    ink = np.concatenate([[0], np.cumsum((a | b).sum(0))])
    starts = np.arange(0, n - cell + 1, max(1, cell // 4))
    d = diff[starts + cell] - diff[starts]
    u = ink[starts + cell] - ink[starts]
    used = u > 0.05 * a.shape[0] * cell
    if used.sum() < 8:          # no readable text
        return 1.0
    return float((d[used] / u[used]).max())


def _same_bar(a: np.ndarray | None, b: np.ndarray | None) -> bool:
    """True when two status bars read the same pan/tilt/zoom."""
    if a is None or b is None or a.shape[0] != b.shape[0]:
        return False
    return _bar_diff(a, b) < BAR_SAME_MAX


def _smooth(x: np.ndarray, median: int, sigma: float) -> np.ndarray:
    """Median filter (kills single-frame spikes) followed by a Gaussian."""
    n = len(x)
    if n == 0:
        return x
    k = max(1, median | 1)
    pad = np.pad(x, k // 2, mode="edge")
    med = np.array([np.median(pad[i:i + k]) for i in range(n)])
    if sigma <= 0:
        return med
    r = int(math.ceil(3 * sigma))
    kern = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    kern /= kern.sum()
    return np.convolve(np.pad(med, r, mode="edge"), kern, mode="valid")


_SRGB = np.arange(256) / 255.0
SRGB_TO_LIN = np.where(_SRGB <= 0.04045, _SRGB / 12.92, ((_SRGB + 0.055) / 1.055) ** 2.4)


def _lin_to_srgb(lin: np.ndarray) -> np.ndarray:
    lin = np.clip(lin, 0, 1)
    return np.where(lin <= 0.0031308, lin * 12.92, 1.055 * np.power(lin, 1 / 2.4) - 0.055)


def _gain_lut(gains_bgr: np.ndarray) -> np.ndarray:
    lut = np.empty((1, 256, 3), np.uint8)
    for c in range(3):
        lut[0, :, c] = np.clip(_lin_to_srgb(SRGB_TO_LIN * gains_bgr[c]) * 255 + 0.5, 0, 255)
    return lut


# ---------------------------------------------------------------------------- stages

def analyse(paths: list[tuple[int, Path]]) -> list[Frame]:
    frames: list[Frame] = []
    mask = scene_mask(CLUSTER_H, CLUSTER_W)
    for ts, p in paths:
        full = cv2.imread(str(p))
        if full is None:
            continue
        h, w = full.shape[:2]
        img = cv2.resize(full, (max(1, w // 4), max(1, h // 4)), interpolation=cv2.INTER_AREA)
        m = frame_metrics(img)
        if is_night_mode(m):
            continue
        m["detail"] = round(scene_detail(img), 2)
        small = cv2.resize(img, (CLUSTER_W, CLUSTER_H), interpolation=cv2.INTER_AREA)
        edges = _grad(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), mask)
        frames.append(Frame(ts, p, m, edges, bar=_bar_signature(full)))
    return frames


def group_views(frames: list[Frame]) -> list[list[Frame]]:
    """Split frames into camera views, largest first, with each frame's offset (CLUSTER px)
    against its view's first frame.

    The status bar's pan/tilt/zoom readout decides first: a frame reading the same as one
    already in a view belongs there at exactly that frame's offset, since the camera has
    not moved, however much fog, rain or the light changed the picture. Only a readout not
    seen before is placed by matching edges against the views, most recent first."""
    win = cv2.createHanningWindow((CLUSTER_W, CLUSTER_H), cv2.CV_32F)
    mask = scene_mask(CLUSTER_H, CLUSTER_W)
    max_shift = MAX_VIEW_SHIFT * CLUSTER_W
    views: list[dict] = []
    for i, f in enumerate(frames):
        home = _view_by_pose(views, f)
        if home is not None:
            view, f.pose = home
            f.off = view["poses"][f.pose][1]
        else:
            view = _view_by_edges(views, f, win, mask, max_shift)
            if view is None:
                view = {"id": len(views), "key": f, "members": [], "poses": []}
                views.append(view)
            if f.bar is not None:
                f.pose = len(view["poses"])
                view["poses"].append((f.bar, f.off))
        f.view = view["id"]
        view["last"], view["last_i"] = f, i
        view["members"].append(f)
    out = []
    for v in views:
        # A readout that turns up only once or twice inside a view is the camera caught
        # mid-move (smeared, between presets): those frames would jump, so drop them.
        seen = np.bincount([f.pose for f in v["members"] if f.pose >= 0],
                           minlength=len(v["poses"]))
        has_bars = sum(f.pose >= 0 for f in v["members"]) > len(v["members"]) // 2
        keep = [f for f in v["members"]
                if (f.pose >= 0 and seen[f.pose] > TRANSIT_MAX) or (not has_bars and f.pose < 0)]
        if len(keep) > len(v["members"]) // 2:
            out.append(keep)
        else:
            out.append(v["members"])
    return sorted(out, key=len, reverse=True)


def _view_by_pose(views: list[dict], f: Frame) -> tuple[dict, int] | None:
    """The view holding a frame with f's readout, and that readout's index there."""
    if f.bar is None:
        return None
    for v in views:
        for k, (bar, _) in enumerate(v["poses"]):
            if _same_bar(bar, f.bar):
                return v, k
    return None


def _view_by_edges(views: list[dict], f: Frame, win: np.ndarray, mask: np.ndarray,
                   max_shift: float) -> dict | None:
    """The most recent view whose last frame matches f's edges; sets f.off."""
    for v in sorted(views, key=lambda v: -v["last_i"]):
        last: Frame = v["last"]
        # phaseCorrelate windows its inputs in place (OpenCV 4.13), so hand it copies.
        (dx, dy), _ = cv2.phaseCorrelate(last.edges.copy(), f.edges.copy(), win)
        if abs(dx) > max_shift or abs(dy) > max_shift:
            continue
        if _shifted_ncc(last.edges, f.edges, dx, dy, mask) < SAME_VIEW_NCC:
            continue
        # Chaining frame-to-frame offsets drifts (moving clouds bias every step a
        # little), so measure against the view's keyframe instead. A weak keyframe
        # match can return a wrong peak, so it is only trusted when it agrees with
        # the chained estimate; otherwise take the chain and make this the keyframe.
        chained = (last.off[0] + dx, last.off[1] + dy)
        key: Frame = v["key"]
        (kdx, kdy), kresp = cv2.phaseCorrelate(key.edges.copy(), f.edges.copy(), win)
        via_key = (key.off[0] + kdx, key.off[1] + kdy)
        if (kresp >= KEYFRAME_MIN_RESPONSE
                and math.hypot(via_key[0] - chained[0], via_key[1] - chained[1]) <= 3):
            f.off = via_key
        else:
            f.off = chained
            v["key"] = f
        return v
    return None


def pick_segment(frames: list[Frame], rcfg: dict, full: bool) -> tuple[list[Frame], int, float] | None:
    """Return (segment frames, index of peak within segment, peak score)."""
    ts = np.array([f.ts for f in frames], float)
    raw = np.array([f.metrics["score"] for f in frames], float)
    cadence = float(np.median(np.diff(ts))) if len(ts) > 1 else 60.0
    # About one minute of median filtering, two minutes of Gaussian, whatever the cadence.
    sm = _smooth(raw, median=max(3, int(round(60 / cadence)) | 1), sigma=max(1.0, 120 / cadence / 2))
    peak_i = int(np.argmax(sm))
    peak = float(sm[peak_i])
    threshold = rcfg["highlight_threshold"]
    if full:
        lo_ts, hi_ts = ts[0], ts[-1]
    else:
        if peak < threshold:
            return None
        floor = max(threshold * 0.6, peak * 0.45)
        i0 = peak_i
        while i0 > 0 and sm[i0 - 1] >= floor:
            i0 -= 1
        i1 = peak_i
        while i1 < len(sm) - 1 and sm[i1 + 1] >= floor:
            i1 += 1
        pad = rcfg["pad_minutes"] * 60
        lo_ts, hi_ts = ts[i0] - pad, ts[i1] + pad
        short = rcfg["min_minutes"] * 60 - (hi_ts - lo_ts)
        if short > 0:
            lo_ts -= short / 2
            hi_ts += short / 2
            # Against an end of the window, the other side makes up the difference.
            if lo_ts < ts[0]:
                hi_ts += ts[0] - lo_ts
            if hi_ts > ts[-1]:
                lo_ts -= hi_ts - ts[-1]
    seg = [f for f in frames if lo_ts <= f.ts <= hi_ts]
    if not seg:
        return None
    peak_ts = frames[peak_i].ts
    seg_peak = min(range(len(seg)), key=lambda i: abs(seg[i].ts - peak_ts))
    return seg, seg_peak, peak


def _align_feat(img_half: np.ndarray, mask: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(img_half, cv2.COLOR_BGR2GRAY)
    return _grad(gray, mask, sigma=1.5)


def _load_half(p: Path) -> np.ndarray | None:
    img = cv2.imread(str(p), cv2.IMREAD_REDUCED_COLOR_2)
    if img is None:
        return None
    if img.shape[1] != ALIGN_W or img.shape[0] != ALIGN_H:
        img = cv2.resize(img, (ALIGN_W, ALIGN_H), interpolation=cv2.INTER_AREA)
    return img


def static_mask(seg: list[Frame], ref: Frame) -> np.ndarray:
    """Pixels with strong, steady edges across the segment: terrain and structures,
    not clouds, sky gradients or the burned-in overlays.

    Edge maps are blurred a little first, so a ridge line the coarse shift left a pixel
    or two off still counts as steady. In fog almost nothing has edges and the usual
    "top 45 %" would be sensor noise and JPEG blocks, which never move with the scene:
    edges must also stand MASK_NOISE_K times above the frame's flattest tenth."""
    ov = scene_mask(ALIGN_H, ALIGN_W)
    scale = ALIGN_W / CLUSTER_W
    step = max(1, len(seg) // 24)
    stack = []
    for f in seg[::step]:
        img = _load_half(f.path)
        if img is None:
            continue
        d = ((f.off[0] - ref.off[0]) * scale, (f.off[1] - ref.off[1]) * scale)
        feat = cv2.GaussianBlur(_align_feat(img, ov), (0, 0), 2)
        stack.append(cv2.warpAffine(feat, np.float32([[1, 0, d[0]], [0, 1, d[1]]]), (ALIGN_W, ALIGN_H),
                                    flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP))
    st = np.stack(stack)
    mean, std = st.mean(0), st.std(0)
    valid = ov > 0
    floor = MASK_NOISE_K * np.percentile(mean[valid], 10)
    strong = mean > max(np.percentile(mean[valid], 55), floor)
    steady = std < 0.6 * mean
    m = (strong & steady & valid).astype(np.uint8) * 255
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    m = cv2.dilate(m, np.ones((5, 5), np.uint8))
    m[ov == 0] = 0
    if (m > 0).mean() < 0.015:
        log.info("static mask too small, falling back to the lower half of the frame")
        m = ov.copy()
        m[: int(ALIGN_H * 0.45)] = 0
    return m


def _fft_even(n: int) -> int:
    """Largest size <= n that cv2.phaseCorrelate uses as is and that is even: it pads
    other sizes up to the next 2^a 3^b 5^c, and an odd padded size reads the shift
    half a pixel off (134 rows pad to 135)."""
    while n > 2 and (n % 2 or cv2.getOptimalDFTSize(n) != n):
        n -= 1
    return n


def _tiles(weight: np.ndarray, cols: int, rows: int, min_share: float) -> list[tuple[int, int, int, int, float]]:
    """Grid tiles (x, y, w, h, static share) holding at least min_share of static scene."""
    h, w = weight.shape
    cw, ch = w // cols, h // rows
    tw, th = _fft_even(cw), _fft_even(ch)
    out = []
    for r in range(rows):
        for c in range(cols):
            x, y = c * cw + (cw - tw) // 2, r * ch + (ch - th) // 2
            share = float(weight[y:y + th, x:x + tw].mean())
            if share >= min_share:
                out.append((x, y, tw, th, share))
    return out


def _tile_shift(a: np.ndarray, b: np.ndarray, tiles: list, win: np.ndarray,
                max_shift: float, min_tiles: int = 2) -> tuple[float, float, float] | None:
    """How far b moved against a, as the shift most tiles agree on: (dx, dy, confidence).

    One phase correlation over the whole frame follows whatever has the most edges; a
    mast swaying on its own, sun glare, a cloud bank or water on the lens can win it.
    Measured tile by tile, those stay in their own tiles and get outvoted by the rest
    of the scene. None when fewer than min_tiles tiles, or under STAB_MIN_AGREE of the
    tile weight, agree (fog, a different scene)."""
    need = min(min_tiles, len(tiles))
    votes = []
    for x, y, tw, th, share in tiles:
        (dx, dy), resp = cv2.phaseCorrelate(a[y:y + th, x:x + tw].copy(), b[y:y + th, x:x + tw].copy(), win)
        if resp >= STAB_TILE_RESPONSE and math.hypot(dx, dy) <= max_shift:
            votes.append((dx, dy, resp * share))
    if len(votes) < need:
        return None
    v = np.array(votes)
    s, wt = v[:, :2], v[:, 2]
    near = np.hypot(s[:, None, 0] - s[None, :, 0], s[:, None, 1] - s[None, :, 1]) <= STAB_AGREE
    c = s[int(np.argmax(near @ wt))]
    for _ in range(2):                           # refine on the tiles that agree
        inl = np.hypot(*(s - c).T) <= STAB_AGREE
        c = (wt[inl, None] * s[inl]).sum(0) / wt[inl].sum()
    inl = np.hypot(*(s - c).T) <= STAB_AGREE
    total = sum(t[4] for t in tiles)
    agree = float(wt[inl].sum() / wt.sum())
    if agree < STAB_MIN_AGREE or inl.sum() < need:
        return None
    # confidence: how much of the static scene voted for this shift, and how sharply
    conf = float(wt[inl].sum() / total)
    return float(c[0]), float(c[1]), conf


def align(seg: list[Frame], ref: Frame, mask: np.ndarray) -> tuple[list[np.ndarray], np.ndarray]:
    """Per-frame 2x3 translations (ALIGN scale, inverse-map convention) and per-frame
    linear per-channel means (for exposure smoothing).

    Each frame is first moved by its coarse view offset. What is left is solved jointly:
    phase correlation between frames STAB_LAGS apart, on edge maps of the static scene
    only and tile by tile (_tile_shift), then a robust least-squares fit of one
    translation per frame to all those pairs. Long lags stop slow drift, short ones stop
    frame-to-frame jitter, and the robust weights let pairs fooled by rain or cloud
    shadows drop out."""
    ov = scene_mask(ALIGN_H, ALIGN_W)
    weight = cv2.GaussianBlur(mask.astype(np.float32) / 255.0, (0, 0), 4)
    tiles = _tiles(weight, *STAB_TILES, STAB_TILE_MIN_MASK)
    if len(tiles) < 3:                           # too little static scene to vote: one tile
        tiles = [(0, 0, ALIGN_W, ALIGN_H, 1.0)]
    win = cv2.createHanningWindow((tiles[0][2], tiles[0][3]), cv2.CV_32F)
    scale = ALIGN_W / CLUSTER_W
    n = len(seg)
    coarse = np.array([((f.off[0] - ref.off[0]) * scale, (f.off[1] - ref.off[1]) * scale)
                       for f in seg], np.float64)
    longest = max(STAB_LAGS)
    feats: dict[int, np.ndarray] = {}
    pairs: list[tuple[int, int, float, float, float]] = []
    means: list[np.ndarray | None] = []
    for j, f in enumerate(seg):
        feats.pop(j - longest - 1, None)
        img = _load_half(f.path)
        if img is None:
            means.append(None)
            continue
        means.append(SRGB_TO_LIN[img][ov > 0].mean(0))
        feat = np.minimum(_align_feat(img, ov), STAB_FEAT_CLIP)
        d = coarse[j]
        feat = cv2.warpAffine(feat, np.float32([[1, 0, d[0]], [0, 1, d[1]]]), (ALIGN_W, ALIGN_H),
                              flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP) * weight
        for lag in STAB_LAGS:
            prev = feats.get(j - lag)
            if prev is None:
                continue
            got = _tile_shift(prev, feat, tiles, win, STAB_MAX_SHIFT)
            if got is not None:
                pairs.append((j - lag, j, *got))
        feats[j] = feat

    x = np.zeros((n, 2))
    if pairs:
        P = np.array(pairs)
        I, J, D, R = P[:, 0].astype(int), P[:, 1].astype(int), P[:, 2:4], P[:, 4]
        w = R.copy()
        for _ in range(6):                       # iteratively reweighted least squares
            A = np.zeros((n, n))
            np.add.at(A, (I, I), w)
            np.add.at(A, (J, J), w)
            np.add.at(A, (I, J), -w)
            np.add.at(A, (J, I), -w)
            A[np.diag_indices(n)] += STAB_PRIOR
            b = np.zeros((n, 2))
            np.add.at(b, J, w[:, None] * D)
            np.add.at(b, I, -w[:, None] * D)
            x = np.linalg.solve(A, b)
            res = np.hypot(*(x[J] - x[I] - D).T)
            w = R / (1 + (res / STAB_SOFT) ** 2)
        loose = n - len(set(I) | set(J))
        log.info("stabiliser: %d pairs over %d frames, %d without a pair, %d pairs off by >1.5 px",
                 len(pairs), n, loose, int((res > 1.5).sum()))
    else:
        log.info("stabiliser: no usable pairs, keeping the coarse shift")
    t = coarse + x
    t -= np.median(t, axis=0)                    # centre the wobble so the crop stays small
    warps = [np.float32([[1, 0, tx], [0, 1, ty]]) for tx, ty in t]

    good = [m for m in means if m is not None]
    fill = good[0] if good else np.full(3, 0.2)
    out = []
    for m in means:                              # unreadable frames borrow the previous mean
        fill = m if m is not None else fill
        out.append(fill)
    return warps, np.array(out)


def exposure_gains(means: np.ndarray, cadence: float) -> np.ndarray:
    """Per-frame BGR gains pulling each frame onto a smoothed exposure/WB trend."""
    logm = np.log(np.maximum(means, 1e-5))
    k = max(5, int(round(90 / cadence)) | 1)        # ~1.5 min median
    sigma = max(1.5, 60 / cadence)                   # ~1 min Gaussian
    trend = np.stack([_smooth(logm[:, c], k, sigma) for c in range(3)], 1)
    return np.clip(np.exp(trend - logm), 0.6, 1.7)


def crop_box(warps: list[np.ndarray], w: int, h: int, out_w: int, out_h: int) -> tuple[int, int, int, int]:
    s = w / ALIGN_W
    tx = np.array([abs(m[0, 2]) * s for m in warps])
    ty = np.array([abs(m[1, 2]) * s for m in warps])
    rot = np.array([abs(math.atan2(m[1, 0], m[0, 0])) for m in warps])
    corner = float(np.percentile(rot, 95)) * max(w, h) / 2
    mx = int(math.ceil(np.percentile(tx, 95) + corner)) + 6
    my = int(math.ceil(np.percentile(ty, 95) + corner)) + 6
    x0, x1 = mx, w - mx
    y0, y1 = my, h - max(my, bottom_bar_height(h) + 2)
    target = out_w / out_h
    cw, ch = x1 - x0, y1 - y0
    if cw / ch > target:
        new_w = int(round(ch * target))
        x0 += (cw - new_w) // 2
        x1 = x0 + new_w
    else:
        y1 = y0 + int(round(cw / target))   # trim the ground, keep the sky
    return x0, y0, x1, y1


class ShakeMeter:
    """Leftover frame-to-frame motion of the static scene in the finished frames.

    Every pair of consecutive output frames is compared tile by tile on the static mask
    (terrain and structures, never sky or overlays), like the stabiliser compares its
    pairs, but a pair is read only when at least SHAKE_MIN_TILES tiles agree on one move,
    and only when it adds up: moving i -> i+1 and then i+1 -> i+2 must land where
    comparing i with i+2 directly says (or the same with i-1). The scene really stepping
    sideways passes that test; fog drifting over a ridge, smoke, lens flare or droplets
    bending a mast give readings that don't add up, and so give no reading rather than a
    false jump. Moves are in output px."""

    def __init__(self, mask: np.ndarray, box: tuple[int, int, int, int], full_w: int, full_h: int,
                 out_w: int, out_h: int):
        x0, y0, x1, y1 = box
        mw = cv2.resize(mask, (full_w, full_h), interpolation=cv2.INTER_NEAREST)[y0:y1, x0:x1]
        self.w = min(SHAKE_W, out_w)
        self.h = int(round(out_h * self.w / out_w))
        self.k = out_w / self.w                  # measured px -> output px
        m = cv2.resize(mw, (self.w, self.h), interpolation=cv2.INTER_NEAREST)
        self.valid = np.full((self.h, self.w), 255, np.uint8)
        self.weight = cv2.GaussianBlur(m.astype(np.float32) / 255.0, (0, 0), 4)
        self.tiles = _tiles(self.weight, *STAB_TILES, STAB_TILE_MIN_MASK)
        if len(self.tiles) < 3:
            self.tiles = [(0, 0, self.w, self.h, 1.0)]
        self.win = cv2.createHanningWindow((self.tiles[0][2], self.tiles[0][3]), cv2.CV_32F)
        self.feats: list[np.ndarray] = []        # the last two frames
        self.d1: list[np.ndarray | None] = []    # d1[i]: move from frame i to i+1
        self.d2: list[np.ndarray | None] = []    # d2[i]: move from frame i to i+2

    def _move(self, a: np.ndarray, b: np.ndarray) -> np.ndarray | None:
        got = _tile_shift(a, b, self.tiles, self.win, STAB_MAX_SHIFT, SHAKE_MIN_TILES)
        return None if got is None else np.array(got[:2]) * self.k

    def add(self, img: np.ndarray) -> None:
        small = cv2.resize(img, (self.w, self.h), interpolation=cv2.INTER_AREA)
        self.feats.append(np.minimum(_grad(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), self.valid, 1.5),
                                     STAB_FEAT_CLIP) * self.weight)
        if len(self.feats) >= 2:
            self.d1.append(self._move(self.feats[-2], self.feats[-1]))
        if len(self.feats) == 3:
            self.d2.append(self._move(self.feats[0], self.feats[2]))
        self.feats = self.feats[-2:]

    def _step(self, i: int) -> float | None:
        """Size of the move from frame i to i+1, if a two-frame move confirms it."""
        s = self.d1[i]
        if s is None:
            return None
        size = math.hypot(*s)
        tol = max(SHAKE_CLOSE, SHAKE_CLOSE_REL * size)
        get = lambda L, j: L[j] if 0 <= j < len(L) else None
        for other, both in ((get(self.d1, i - 1), get(self.d2, i - 1)),   # i-1 -> i -> i+1
                            (get(self.d1, i + 1), get(self.d2, i))):      # i -> i+1 -> i+2
            if other is not None and both is not None and math.hypot(*(s + other - both)) <= tol:
                return size
        return None

    def summary(self) -> dict:
        steps = [self._step(i) for i in range(len(self.d1))]
        s = np.array([v for v in steps if v is not None])
        if len(s) == 0:
            return {"pairs": len(steps), "read": 0, "ok": None}
        worst = sorted(((v, i + 1) for i, v in enumerate(steps) if v is not None), reverse=True)
        p95 = float(np.percentile(s, 95))
        jumps = int((s > SHAKE_JUMP).sum())
        read = len(s) / len(steps)
        # shaky if what could be read is shaky; steady only if enough of the clip was read
        ok = (p95 <= SHAKE_MAX_P95 and jumps <= SHAKE_MAX_JUMPS) and (True if read >= SHAKE_MIN_READ else None)
        return {
            "pairs": len(steps),
            "read": round(read, 2),                          # share of pairs with a reading
            "p50": round(float(np.median(s)), 2),
            "p95": round(p95, 2),
            "max": round(float(s.max()), 1),
            "jumps": jumps,                                  # moves over SHAKE_JUMP px
            "worst": [[i, round(v, 1)] for v, i in worst[:5] if v > SHAKE_JUMP],
            "ok": ok,                                        # None: too little scene to tell
        }


def _stamp(img: np.ndarray, left: str, right: str) -> None:
    h, w = img.shape[:2]
    scale = 0.62 * h / 1080
    thick = max(1, int(round(2 * h / 1080)))
    font = cv2.FONT_HERSHEY_SIMPLEX
    margin = int(18 * h / 1080)
    (rw, rh), _ = cv2.getTextSize(right, font, scale, thick)
    y = h - margin
    for text, x in ((left, margin), (right, w - margin - rw)):
        cv2.putText(img, text, (x + 2, y + 2), font, scale, (0, 0, 0), thick + 2, cv2.LINE_AA)
        cv2.putText(img, text, (x, y), font, scale, (255, 255, 255), thick, cv2.LINE_AA)


def auto_fps(n_frames: int, cadence: float = 10.0) -> int:
    """About 8 s of video, between 12 and 24 fps: long days run longer, short ones stay smooth.
    Frames a minute apart go down to SPARSE_FPS, or to 5 fps when there are fewer than 40:
    they aren't smooth anyway, and a short backfill should still last 5 s."""
    lo = max(5, min(SPARSE_FPS, n_frames // 5)) if cadence >= SPARSE_CADENCE_S else 12
    return int(min(24, max(lo, round(n_frames / 8))))


def _share_copy(master: Path, rcfg: dict) -> Path | None:
    """Smaller copy for push notifications. Timelapse frames all differ, so a 1080p
    master runs ~30 Mbit/s, far over Telegram's 50 MB / ntfy's 15 MB for a 15 s clip."""
    width = rcfg.get("share_width")
    if not width or width >= rcfg["width"]:
        return None
    out = master.with_name(f"{master.stem}_{width}w.mp4")
    cmd = [shutil.which("ffmpeg") or "ffmpeg", "-y", "-loglevel", "error", "-i", str(master),
           "-vf", f"scale={width}:-2", "-c:v", "libx264", "-preset", "medium",
           "-crf", str(rcfg.get("share_crf", 25)), "-movflags", "+faststart", str(out)]
    if subprocess.run(cmd).returncode != 0:
        log.warning("share copy failed for %s", master.name)
        return None
    return out


def _judge_frames(frames: list[Frame], peak_ts: int, spread: int = 240) -> list[Path]:
    """The peak frame plus one a few minutes either side, from the same view."""
    out: list[Path] = []
    for t in (peak_ts - spread, peak_ts, peak_ts + spread):
        f = min(frames, key=lambda f: abs(f.ts - t))
        if f.path not in out:
            out.append(f.path)
    return out


def _judge_segment(judge: Judge, frame_dir: Path, main: list[Frame], peak_ts: int,
                   cam_name: str, meta: dict, tz: ZoneInfo) -> Verdict | None:
    when = datetime.fromtimestamp(peak_ts, timezone.utc).astimezone(tz)
    rel = None
    if meta.get("event"):
        rel = (peak_ts - datetime.fromisoformat(meta["event"]).timestamp()) / 60
    ctx = context_line(cam_name, when.strftime("%Y-%m-%d %H:%M"), meta.get("kind"), rel)
    return judge.judge(_judge_frames(main, peak_ts), ctx, cache=frame_dir / "judge.json")


# ---------------------------------------------------------------------------- entry point

def render_dir(frame_dir: Path, out_path: Path, cfg: dict, *, cam_name: str | None = None,
               full: bool = False, judge: Judge | None = None, whole: bool = False,
               min_drama: int | None = None, outcome: dict | None = None,
               fps: int | str | None = None) -> dict | None:
    """With a judge, any window whose colour score reaches judge.gate_score is shown to the
    vision model, and its rating decides. Without one (or when it has no answer), the
    colour score must reach render.highlight_threshold.

    whole: render every frame of the main view (a followed camera's episode, already cut
    to the interesting stretch), still subject to the judge. Only when the judge gives no
    rating (switched off, or no answer) must the colour score reach
    render.highlight_threshold, so a foggy or blank episode isn't kept unseen.
    min_drama: the judge rating needed (default judge.min_drama).
    outcome: filled with {"verdict": ..., "reason": ...} so callers can say why nothing
    was rendered.
    fps: frames per second of the video, or "auto" to pick it from the frame count
    (auto_fps); default render.fps."""
    outcome = {} if outcome is None else outcome
    rcfg = cfg["render"]
    tz = ZoneInfo(cfg["general"]["timezone"])
    meta_file = frame_dir / "meta.json"
    meta = json.loads(meta_file.read_text()) if meta_file.exists() else {}
    if cam_name is None:
        cam_name = meta.get("camera", {}).get("name", frame_dir.name)

    paths = list_frames(frame_dir)
    frames = analyse(paths)
    if len(frames) < MIN_FRAMES:
        log.info("%s: only %d usable frames, skipping", frame_dir, len(frames))
        outcome["reason"] = f"只有 {len(frames)} 帧"
        return None

    views = group_views(frames)
    main = next((v for v in views if len(v) >= MIN_FRAMES
                 and sum(is_masked(f) for f in v) < WHITEOUT_MAX_SHARE * len(v)), views[0])
    log.info("%s: %d frames, %d views; main view keeps %d", frame_dir.name, len(frames),
             len(views), len(main))
    main_cadence = _cadence(main)
    if main_cadence >= SPARSE_CADENCE_S:
        rcfg = _sparse_rcfg(rcfg, main)
    use_judge = judge is not None and judge.enabled and not full
    need = (judge.min_drama if judge is not None else 0) if min_drama is None else min_drama
    gate = judge.gate_score if use_judge else rcfg["highlight_threshold"]
    verdict = None
    if whole:
        picked = pick_segment(main, rcfg, True)
        if picked is not None and use_judge:
            seg, peak_i, peak = picked
            verdict = _judge_segment(judge, frame_dir, main, seg[peak_i].ts, cam_name, meta, tz)
        bar = rcfg["highlight_threshold"]
        if picked is not None and verdict is None and not full and picked[2] < bar:
            log.info("%s: no judge rating and peak %.1f below %.1f", frame_dir.name, picked[2], bar)
            outcome["reason"] = f"没有评委打分，色彩分 {picked[2]:.1f} 低于 {bar:g}"
            picked = None
    else:
        picked = pick_segment(main, {**rcfg, "highlight_threshold": gate}, full)
        if (picked is not None and main_cadence < SPARSE_CADENCE_S
                and _cadence(picked[0]) >= SPARSE_CADENCE_S):
            rcfg = _sparse_rcfg(rcfg, main)
            picked = pick_segment(main, {**rcfg, "highlight_threshold": gate}, full)
        if picked is not None and use_judge:
            seg, peak_i, peak = picked
            verdict = _judge_segment(judge, frame_dir, main, seg[peak_i].ts, cam_name, meta, tz)
            if verdict is None:
                picked = pick_segment(main, rcfg, full)  # no opinion: colour threshold decides
    outcome["verdict"] = verdict.to_dict() if verdict else None
    if verdict is not None and verdict.drama < need:
        log.info("%s: judge says %s %d/10 「%s」, below %d", frame_dir.name, verdict.category,
                 verdict.drama, verdict.caption, need)
        outcome["reason"] = f"{verdict.label} {verdict.drama}/10 · {verdict.caption}"
        picked = None
    if picked is None and rcfg["always_render"] and not full:
        picked = pick_segment(main, rcfg, True)
    if picked is None:
        if verdict is None and "reason" not in outcome:
            log.info("%s: no highlight (peak below %.1f)", frame_dir.name, gate)
            outcome["reason"] = f"色彩分低于 {gate:g}"
        return None
    seg, peak_i, peak = picked
    masked = [is_masked(f) for f in seg]
    if sum(masked) >= WHITEOUT_MAX_SHARE * len(seg):
        pct = round(100 * float(np.median([f.metrics.get("mask", 0.0) for f, m in zip(seg, masked) if m])))
        log.info("%s: %d of %d frames carry a privacy mask (~%d%%), skipping",
                 frame_dir.name, sum(masked), len(seg), pct)
        outcome["reason"] = f"画面有大块隐私打码（约 {pct}%）"
        return None
    if any(masked):
        log.info("%s: left out %d privacy-masked frames of %d", frame_dir.name, sum(masked), len(seg))
        peak_ts = seg[peak_i].ts
        seg = [f for f, m in zip(seg, masked) if not m]
        peak_i = min(range(len(seg)), key=lambda i: abs(seg[i].ts - peak_ts))
    blank = [is_blank(f) for f in seg]
    if sum(blank) >= WHITEOUT_MAX_SHARE * len(seg):
        log.info("%s: %d of %d frames blank (camera inside cloud or fog), skipping",
                 frame_dir.name, sum(blank), len(seg))
        outcome["reason"] = f"镜头在云雾里，{round(100 * sum(blank) / len(seg))}% 的画面一片白"
        return None
    if any(blank):                       # fog drifting past: a grey flash shows nothing
        log.info("%s: left out %d blank frames of %d", frame_dir.name, sum(blank), len(seg))
        peak_ts = seg[peak_i].ts
        seg = [f for f, b in zip(seg, blank) if not b]
        peak_i = min(range(len(seg)), key=lambda i: abs(seg[i].ts - peak_ts))
    if len(seg) < MIN_FRAMES:
        log.info("%s: highlight has only %d frames, skipping", frame_dir.name, len(seg))
        return None

    cadence = _cadence(seg)
    if fps is None:
        cfg_fps = rcfg["fps"]
        fps = auto_fps(len(seg), cadence) if (cfg_fps == "auto" or cadence >= SPARSE_CADENCE_S) else int(cfg_fps)
    else:
        fps = auto_fps(len(seg), cadence) if fps == "auto" else int(fps)
    ref = seg[len(seg) // 2]
    mask = static_mask(seg, ref)
    warps, means = align(seg, ref, mask)
    gains = exposure_gains(means, cadence)

    full_img = cv2.imread(str(ref.path))
    h, w = full_img.shape[:2]
    out_w, out_h = rcfg["width"], rcfg["height"]
    x0, y0, x1, y1 = crop_box(warps, w, h, out_w, out_h)
    s = w / ALIGN_W

    out_path.parent.mkdir(parents=True, exist_ok=True)
    poster = out_path.with_suffix(".jpg")
    tmp = out_path.with_suffix(".part.mp4")
    vf = ["deflicker=mode=pm:size=5"] if rcfg["deflicker"] else []
    if rcfg.get("denoise"):
        vf.append(rcfg["denoise"])
    vf.append("format=yuv420p")
    cmd = [shutil.which("ffmpeg") or "ffmpeg", "-y", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{out_w}x{out_h}", "-r", str(fps),
           "-i", "-", "-vf", ",".join(vf), "-c:v", "libx264", "-preset", "medium",
           "-crf", str(rcfg["crf"]), "-movflags", "+faststart", str(tmp)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    credit = f"{cam_name}  |  ALERTCalifornia | UC San Diego"
    meter = ShakeMeter(mask, (x0, y0, x1, y1), w, h, out_w, out_h)
    written = 0
    try:
        for i, (f, warp, g) in enumerate(zip(seg, warps, gains)):
            img = cv2.imread(str(f.path))
            if img is None or img.shape[:2] != (h, w):
                continue
            m = warp.copy()
            m[:, 2] *= s
            img = cv2.LUT(img, _gain_lut(g))
            img = cv2.warpAffine(img, m, (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                                 borderMode=cv2.BORDER_REPLICATE)
            img = img[y0:y1, x0:x1]
            interp = cv2.INTER_AREA if img.shape[1] > out_w else cv2.INTER_LANCZOS4
            img = np.ascontiguousarray(cv2.resize(img, (out_w, out_h), interpolation=interp))
            meter.add(img)                       # before the stamp, which never moves
            stamp = datetime.fromtimestamp(f.ts, timezone.utc).astimezone(tz).strftime("%Y-%m-%d %H:%M")
            _stamp(img, credit, stamp)
            if i == peak_i:
                cv2.imwrite(str(poster), img, [cv2.IMWRITE_JPEG_QUALITY, 92])
            proc.stdin.write(img.tobytes())
            written += 1
    finally:
        proc.stdin.close()
        rc = proc.wait()
    if rc != 0 or written == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed (exit {rc}) for {frame_dir}")
    tmp.replace(out_path)
    share = _share_copy(out_path, rcfg)

    to_local = lambda t: datetime.fromtimestamp(t, timezone.utc).astimezone(tz)
    info = {
        "video": str(out_path),
        "share": str(share) if share else None,
        "poster": str(poster),
        "camera": cam_name,
        "camera_id": meta.get("camera", {}).get("id", frame_dir.name),
        "kind": meta.get("kind"),
        "lat": meta.get("camera", {}).get("lat"),
        "lon": meta.get("camera", {}).get("lon"),
        "start": to_local(seg[0].ts).isoformat(),
        "end": to_local(seg[-1].ts).isoformat(),
        "peak_time": to_local(seg[peak_i].ts).isoformat(),
        "peak_score": round(peak, 2),
        "judge": verdict.to_dict() if verdict else None,
        "frames": written,
        "frames_total": len(paths),
        "views": len(views),
        "cadence_s": round(cadence, 1),
        "fps": fps,
        "duration_s": round(written / fps, 1),
        "crop": [x0, y0, x1, y1],
        "shake": meter.summary(),
    }
    out_path.with_suffix(".json").write_text(json.dumps(info, indent=2, ensure_ascii=False))
    log.info("rendered %s: %d frames, %.1fs, peak %.1f", out_path.name, written,
             info["duration_s"], peak)
    _log_shake(out_path.name, info["shake"])
    return info


def _log_shake(name: str, sh: dict) -> None:
    if "p95" not in sh:
        log.info("shake check %s: no reading (%d pairs, no static scene to measure)", name, sh["pairs"])
        return
    line = ("shake check %s: p95 %.2f px, max %.1f px, %d jumps over %.0f px, %d%% of pairs read"
            % (name, sh["p95"], sh["max"], sh["jumps"], SHAKE_JUMP, round(100 * sh["read"])))
    if sh["ok"] is None:
        log.info("%s - too little steady scene to vouch for it", line)
    elif sh["ok"]:
        log.info(line)
    else:
        log.warning("%s - SHAKY, worst frames %s", line, sh["worst"])
