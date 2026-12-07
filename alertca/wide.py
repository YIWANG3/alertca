"""Wide timelapses facing the sun, from cameras that sweep 360° panoramas.

A handful of ALERTCalifornia cameras patrol: every few minutes they swing through 12
headings 30° apart. The site publishes the newest frame at every other heading (0°, 60°,
... 300°) as panogrid/latest-pg-{slot}.jpg: 1920x1080 at ~60.6° FOV, so neighbours share
~19 px. Those frames never enter the site's frame history, so the only way to get a
timelapse out of them is to fetch each new sweep while it is up.

Three neighbouring tiles centred on the sun's bearing make a 180° view (5.5:1). Per sweep:
  - remove the burned-in logo (inpaint) and the status bar from every tile
  - align each tile to the same heading in a reference sweep (PTZ repeatability is a few px)
  - even out exposure between tiles: a gain per tile (smoothed over time so seams don't
    flicker), then a per-row correction spread a few hundred px either side of each seam
  - feather the overlaps
Across sweeps: exposure smoothing as for normal timelapses, and a crossfade between
sweeps (they are minutes apart), with the time stamped on every frame.
"""

from __future__ import annotations

import json
import logging
import math
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import cv2
import numpy as np

from . import api
from .api import Camera
from .judge import Judge, Verdict, context_line
from .render import _gain_lut, _smooth, _stamp, exposure_gains, pick_segment
from .score import frame_metrics, is_night_mode, is_privacy_masked

log = logging.getLogger(__name__)

SLOTS = (0, 2, 4, 6, 8, 10)        # published slots; heading = 30 * slot degrees
TILE_W, TILE_H = 1920, 1080
OVERLAP = 19                        # px neighbouring tiles share (60.6° FOV, 60° apart)
LOGO_W, LOGO_H = 0.32, 0.15         # burned-in logo, fraction of the tile, top-left
BAR = 0.04                          # status bar, fraction of the height, bottom
MAX_SHIFT = 40                      # px; larger alignment answers are ignored
MIN_SWEEPS = 6
# Some cameras stop at fewer positions than the six published slots (El Mirage 2 stops at
# three, 120° apart) and publish each view under two slots. Their views have gaps between
# them, so they can't make a wide view. The status bar prints the camera's pan, tilt and
# zoom: two tiles whose bars differ nowhere by a character were taken in the same pose.
DUP_BAR = 0.4
DUP_DETAIL = 0.8                    # when rendering, the pictures must agree as well


def heading(slot: int) -> int:
    return 30 * slot


def slots_for(sun_az: float, n: int = 3) -> list[int]:
    """n neighbouring slots, left to right, centred on a bearing."""
    centre = round((sun_az % 360) / 60) % 6
    half = n // 2
    return [SLOTS[(centre + k) % 6] for k in range(-half, n - half)]


def _gray(img: np.ndarray | Path) -> np.ndarray:
    if isinstance(img, Path):
        img = cv2.imread(str(img), cv2.IMREAD_GRAYSCALE)
    elif img is not None and img.ndim == 3:
        img = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    if img is None:
        raise ValueError("unreadable tile")
    if img.shape != (TILE_H, TILE_W):
        img = cv2.resize(img, (TILE_W, TILE_H), interpolation=cv2.INTER_AREA)
    return img


def same_pose(a: np.ndarray | Path, b: np.ndarray | Path) -> bool | None:
    """Whether two tiles' status bars read the same up to the clock (camera, elevation,
    pan, tilt, zoom). None when there is no bar text to compare."""
    ba, bb = (_gray(g)[TILE_H - _BAR:, : int(TILE_W * 0.45)] > 160 for g in (a, b))
    if (ba | bb).sum() < 500:
        return None
    k = np.ones(24, np.float32)                                   # about one character wide
    diff = np.convolve((ba ^ bb).sum(0).astype(np.float32), k, "same")
    ink = np.convolve((ba | bb).sum(0).astype(np.float32), k, "same")
    return float((diff / np.maximum(ink, 40)).max()) < DUP_BAR


def same_view(a: np.ndarray | Path, b: np.ndarray | Path) -> bool:
    """Same pose and the same picture. (Raindrops on the dome sit in the same place in
    every tile, so the picture alone can't tell.)"""
    a, b = _gray(a), _gray(b)
    if not same_pose(a, b):
        return False

    def detail(g):
        g = g[int(TILE_H * 0.16): TILE_H - _BAR]
        g = cv2.resize(g, (240, round(240 * g.shape[0] / TILE_W)), interpolation=cv2.INTER_AREA).astype(np.float32)
        g -= cv2.GaussianBlur(g, (0, 0), 6)
        return (g - g.mean()) / (g.std() + 1e-6)

    return float((detail(a) * detail(b)).mean()) >= DUP_DETAIL


def repeated_pairs(sweeps: list[list[Path]], slots: list[int], sample: int = 7) -> set[frozenset]:
    """Neighbouring slots whose tiles are the same view in most of a few sweeps."""
    if not sweeps:
        return set()
    pick = sweeps if len(sweeps) <= sample else [sweeps[round(i * (len(sweeps) - 1) / (sample - 1))]
                                                 for i in range(sample)]
    votes = [0] * (len(slots) - 1)
    for paths in pick:
        try:
            tiles = [_gray(p) for p in paths]
        except ValueError:
            continue
        for k in range(len(slots) - 1):
            votes[k] += same_view(tiles[k], tiles[k + 1])
    return {frozenset((slots[k], slots[k + 1])) for k, v in enumerate(votes) if v * 2 > len(pick)}


def ring_repeats(cam_id: str) -> set[frozenset] | None:
    """Neighbouring slots of the camera's newest sweep taken in the same pose (status bars
    only, so it works in the dark too). None when it can't tell."""
    try:
        ts = api.panogrid(cam_id)
        stamps = {ts[s] for s in SLOTS}
        if None in stamps or len(stamps) != 1:
            return None
        stamp = stamps.pop()
        tiles = {}
        for s in SLOTS:
            data = api._request(api.panogrid_tile_url(cam_id, s, stamp), timeout=20, retries=1)
            tiles[s] = _gray(cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE))
    except Exception as e:
        log.debug("%s: pose check failed: %s", cam_id, e)
        return None
    ring = list(SLOTS) + [SLOTS[0]]
    return {frozenset((a, b)) for a, b in zip(ring, ring[1:]) if same_pose(tiles[a], tiles[b])}


def sweeping(cam_id: str, max_age: float = 900) -> int | None:
    """Timestamp of the camera's newest panorama sweep, if it's recent."""
    try:
        ts = [t for t in api.panogrid(cam_id) if t]
    except Exception:
        return None
    if ts and time.time() - max(ts) < max_age:
        return max(ts)
    return None


def find_pano_cameras(cams: list[Camera], workers: int = 16) -> list[Camera]:
    """Cameras sweeping six evenly spaced headings right now, one per site."""
    with ThreadPoolExecutor(workers) as pool:
        fresh = [(c, ts) for c, ts in pool.map(lambda c: (c, sweeping(c.id)), cams) if ts]
        repeats = list(pool.map(lambda x: ring_repeats(x[0].id), fresh))
    best: dict[str, tuple[Camera, int]] = {}
    for (c, ts), rep in zip(fresh, repeats):
        if rep:
            log.info("%s: stops at fewer than six headings (slots %s repeat), no wide view", c.id,
                     ", ".join("/".join(map(str, sorted(p))) for p in sorted(rep, key=min)))
            continue
        if c.site not in best or ts > best[c.site][1]:
            best[c.site] = (c, ts)
    return [c for c, _ in sorted(best.values(), key=lambda x: -x[0].elev_m)]


# ------------------------------------------------------------------ capture

class WideRecorder:
    """Keeps <dir>/<sweep ts>/pg<slot>.jpg for the sun-facing slots, plus scores.jsonl
    (colour metrics of the centre tile)."""

    def __init__(self, cam: Camera, kind: str, event: datetime, start: datetime, end: datetime,
                 sun_az: float, directory: Path, cfg: dict):
        self.cam = cam
        self.kind = kind
        self.start_ts = start.timestamp()
        self.end_ts = end.timestamp()
        self.slots = slots_for(sun_az, cfg["wide"]["tiles"])
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)
        self.have = {int(p.name) for p in self.dir.iterdir() if p.is_dir() and p.name.isdigit()}
        self.scores: dict[int, dict] = {}
        (self.dir / "meta.json").write_text(json.dumps({
            "camera": {"id": cam.id, "name": cam.name, "lat": cam.lat, "lon": cam.lon, "elev_m": cam.elev_m},
            "kind": kind, "event": event.isoformat(), "start": start.isoformat(), "end": end.isoformat(),
            "sun_az": round(sun_az, 1), "slots": self.slots, "headings": [heading(s) for s in self.slots],
        }, indent=2, ensure_ascii=False))

    def finished(self, now: float) -> bool:
        return now > self.end_ts + 60

    def poll(self, pool: ThreadPoolExecutor | None = None) -> int:
        """Fetch the newest sweep, then any recent ones still missing."""
        now = time.time()
        if now < self.start_ts - 30 or now > self.end_ts + 60:
            return 0
        got = 0
        try:
            ts = api.panogrid(self.cam.id)
        except Exception as e:
            log.debug("%s: panogrid failed: %s", self.cam.id, e)
            ts = None
        if ts:
            stamps = [ts[s] for s in self.slots]
            # tiles of one sweep share a timestamp
            if all(stamps) and len(set(stamps)) == 1:
                got += self._save(stamps[0], pool)
        got += self.backfill(pool)
        return got

    def backfill(self, pool: ThreadPoolExecutor | None = None) -> int:
        """Recover sweeps from the last 30 minutes. While the camera sweeps, its 10-second
        frame list pauses for ~30 s, and the sweep's timestamp falls 1-8 s before the pause
        ends. The tile URL answers only to the exact timestamp (404 otherwise), so a few
        probes per pause find it."""
        try:
            frames = sorted(t for t, _ in api.frame_list(self.cam.id, "10sec", "30-min"))
        except Exception as e:
            log.debug("%s: frame list failed: %s", self.cam.id, e)
            return 0
        centre = self.slots[len(self.slots) // 2]
        got = 0
        for a, b in zip(frames, frames[1:]):
            if b - a < 20 or not (self.start_ts - 120 <= b <= self.end_ts + 120):
                continue
            if any(a - 2 <= h <= b + 2 for h in self.have):
                continue
            for cand in range(b - 1, max(a, b - 10), -1):
                try:
                    data = api._request(api.panogrid_tile_url(self.cam.id, centre, cand), timeout=15, retries=1)
                except Exception:
                    continue
                if data.startswith(b"\xff\xd8"):
                    got += self._save(cand, pool, have={centre: data})
                    break
        return got

    def _save(self, key: int, pool: ThreadPoolExecutor | None, have: dict | None = None) -> int:
        now = time.time()
        if key in self.have or not (self.start_ts - 120 <= key <= self.end_ts + 120) or key > now + 60:
            return 0
        tmp = self.dir / f".{key}"
        tmp.mkdir(parents=True, exist_ok=True)
        for s, data in (have or {}).items():
            (tmp / f"pg{s}.jpg").write_bytes(data)
        todo = [s for s in self.slots if not (tmp / f"pg{s}.jpg").exists()]
        try:
            fetch = lambda s: api.download(api.panogrid_tile_url(self.cam.id, s, key), tmp / f"pg{s}.jpg")
            list(pool.map(fetch, todo) if pool else map(fetch, todo))
        except Exception as e:
            log.warning("%s: sweep %d download failed: %s", self.cam.id, key, e)
            shutil.rmtree(tmp, ignore_errors=True)
            return 0
        tmp.rename(self.dir / str(key))
        self.have.add(key)
        centre = cv2.imread(str(self.dir / str(key) / f"pg{self.slots[len(self.slots) // 2]}.jpg"))
        if centre is not None:
            m = frame_metrics(centre)
            self.scores[key] = m
            with (self.dir / "scores.jsonl").open("a") as fh:
                fh.write(json.dumps({"ts": key, **m}) + "\n")
        log.info("%s: wide sweep %s (%d so far)", self.cam.id,
                 datetime.fromtimestamp(key).strftime("%H:%M:%S"), len(self.have))
        return 1


# ------------------------------------------------------------------ stitching

def _logo_mask() -> np.ndarray:
    m = np.zeros((TILE_H, TILE_W), np.uint8)
    m[: int(TILE_H * LOGO_H), : int(TILE_W * LOGO_W)] = 255
    return m


_LOGO = _logo_mask()
_BAR = round(TILE_H * BAR)
_SRGB = np.arange(256, dtype=np.float32) / 255.0
_TO_LIN = np.where(_SRGB <= 0.04045, _SRGB / 12.92, ((_SRGB + 0.055) / 1.055) ** 2.4).astype(np.float32)


def _to_srgb(lin: np.ndarray) -> np.ndarray:
    lin = np.clip(lin, 0, 1)
    out = np.where(lin <= 0.0031308, lin * 12.92, 1.055 * np.power(lin, 1 / 2.4) - 0.055)
    return (out * 255 + 0.5).astype(np.uint8)


def _raw(p: Path) -> np.ndarray:
    img = cv2.imread(str(p))
    if img is None:
        raise ValueError(f"unreadable tile {p}")
    if img.shape[:2] != (TILE_H, TILE_W):
        img = cv2.resize(img, (TILE_W, TILE_H), interpolation=cv2.INTER_AREA)
    return img


def clean_tile(img: np.ndarray) -> np.ndarray:
    """Inpaint the logo (at half size: smoother and faster) and drop the status bar."""
    h, w = img.shape[:2]
    if (w, h) != (TILE_W, TILE_H):
        img = cv2.resize(img, (TILE_W, TILE_H), interpolation=cv2.INTER_AREA)
    small = cv2.resize(img, (TILE_W // 2, TILE_H // 2), interpolation=cv2.INTER_AREA)
    m = cv2.resize(_LOGO, (TILE_W // 2, TILE_H // 2), interpolation=cv2.INTER_NEAREST)
    fixed = cv2.resize(cv2.inpaint(small, m, 9, cv2.INPAINT_TELEA), (TILE_W, TILE_H), interpolation=cv2.INTER_CUBIC)
    img = np.where(_LOGO[..., None] > 0, fixed, img)
    return img[: TILE_H - _BAR]


def _ground_grad(img: np.ndarray) -> np.ndarray:
    """Gradient magnitude of the lower part of a tile at half size (terrain, not clouds,
    not the logo or the status bar)."""
    if img.shape[0] == TILE_H:
        img = img[: TILE_H - _BAR]
    g = cv2.cvtColor(cv2.resize(img, (TILE_W // 2, (TILE_H - _BAR) // 2), interpolation=cv2.INTER_AREA),
                     cv2.COLOR_BGR2GRAY).astype(np.float32)
    g = cv2.GaussianBlur(g, (0, 0), 1.2)
    mag = cv2.magnitude(cv2.Sobel(g, cv2.CV_32F, 1, 0), cv2.Sobel(g, cv2.CV_32F, 0, 1))
    mag[: int(mag.shape[0] * 0.45)] = 0
    return mag / (mag.mean() + 1e-6)


def tile_shift(img: np.ndarray, ref_grad: np.ndarray, win: np.ndarray) -> tuple[float, float]:
    (dx, dy), resp = cv2.phaseCorrelate(ref_grad.copy(), _ground_grad(img), win)
    dx, dy = 2 * dx, 2 * dy
    if resp < 0.08 or abs(dx) > MAX_SHIFT or abs(dy) > MAX_SHIFT:
        return 0.0, 0.0
    return dx, dy


def tile_log_gains(tiles: list[np.ndarray], band: int = 80) -> np.ndarray:
    """Per-tile log gains (n x 3) that make neighbouring edges match, mean zero."""
    n = len(tiles)
    w = tiles[0].shape[1]
    A = np.zeros((n, n))
    rhs = np.zeros((n, 3))
    for k in range(n - 1):
        a = tiles[k][:, w - band:].reshape(-1, 3).mean(0)
        b = tiles[k + 1][:, :band].reshape(-1, 3).mean(0)
        A[k, k + 1], A[k, k] = 1, -1
        rhs[k] = np.log(a + 1e-4) - np.log(b + 1e-4)
    A[n - 1] = 1
    return np.linalg.lstsq(A, rhs, rcond=None)[0]


def join(tiles: list[np.ndarray], edge: int = 40, reach: int = 420) -> np.ndarray:
    """Level the seams row by row and feather the overlaps. Tiles are linear float."""
    tiles = [t.copy() for t in tiles]
    w = tiles[0].shape[1]
    xs = np.arange(w, dtype=np.float32)
    wa = np.clip((xs - (w - reach)) / reach, 0, 1)[None, :, None]
    wb = np.clip((reach - xs) / reach, 0, 1)[None, :, None]
    for k in range(len(tiles) - 1):
        a, b = tiles[k], tiles[k + 1]
        d = np.log(a[:, w - edge:].mean(1) + 1e-4) - np.log(b[:, :edge].mean(1) + 1e-4)
        d = cv2.GaussianBlur(d.astype(np.float32), (1, 0), sigmaX=0.1, sigmaY=24)
        tiles[k] = a * np.exp(-0.5 * d[:, None, :] * wa)
        tiles[k + 1] = b * np.exp(0.5 * d[:, None, :] * wb)
    step = w - OVERLAP
    h = tiles[0].shape[0]
    out = np.zeros((h, step * (len(tiles) - 1) + w, 3), np.float32)
    wsum = np.zeros((h, out.shape[1], 1), np.float32)
    ramp = np.ones(w, np.float32)
    ramp[:OVERLAP] = np.linspace(0, 1, OVERLAP)
    ramp[w - OVERLAP:] = np.linspace(1, 0, OVERLAP)
    for k, t in enumerate(tiles):
        r = ramp.copy()
        if k == 0:
            r[:OVERLAP] = 1
        if k == len(tiles) - 1:
            r[w - OVERLAP:] = 1
        out[:, k * step: k * step + w] += t * r[None, :, None]
        wsum[:, k * step: k * step + w] += r[None, :, None]
    return out / np.maximum(wsum, 1e-6)


# ------------------------------------------------------------------ render

@dataclass
class Sweep:
    ts: int
    paths: list[Path]
    metrics: dict


def list_sweeps(wdir: Path, slots: list[int]) -> list[Sweep]:
    scores = {}
    sf = wdir / "scores.jsonl"
    if sf.exists():
        for line in sf.read_text().splitlines():
            try:
                d = json.loads(line)
                scores[int(d.pop("ts"))] = d
            except (ValueError, KeyError):
                continue
    out = []
    for d in sorted(p for p in wdir.iterdir() if p.is_dir() and p.name.isdigit()):
        paths = [d / f"pg{s}.jpg" for s in slots]
        if not all(p.exists() for p in paths):
            continue
        ts = int(d.name)
        m = scores.get(ts)
        if m is None:
            img = cv2.imread(str(paths[len(paths) // 2]))
            if img is None:
                continue
            m = frame_metrics(img)
        out.append(Sweep(ts, paths, m))
    return out


def _judge(judge: Judge, sweeps: list[Sweep], peak_i: int, cam_name: str, meta: dict, tz: ZoneInfo,
           wdir: Path) -> Verdict | None:
    near = [sweeps[i] for i in sorted({max(0, peak_i - 2), peak_i, min(len(sweeps) - 1, peak_i + 2)})]
    centre = len(near[0].paths) // 2
    when = datetime.fromtimestamp(sweeps[peak_i].ts, timezone.utc).astimezone(tz)
    rel = None
    if meta.get("event"):
        rel = (sweeps[peak_i].ts - datetime.fromisoformat(meta["event"]).timestamp()) / 60
    ctx = context_line(cam_name, when.strftime("%Y-%m-%d %H:%M"), meta.get("kind"), rel)
    return judge.judge([s.paths[centre] for s in near], ctx, cache=wdir / "judge.json")


def render_wide(wdir: Path, out_path: Path, cfg: dict, *, judge: Judge | None = None,
                full: bool = False) -> dict | None:
    rcfg, wcfg = cfg["render"], cfg["wide"]
    tz = ZoneInfo(cfg["general"]["timezone"])
    meta = json.loads((wdir / "meta.json").read_text())
    cam_name = meta["camera"]["name"]
    slots = meta["slots"]
    sweeps = [s for s in list_sweeps(wdir, slots)
              if not is_night_mode(s.metrics) and not is_privacy_masked(s.metrics)]
    if len(sweeps) < MIN_SWEEPS:
        log.info("%s: only %d usable sweeps, skipping", wdir.name, len(sweeps))
        return None
    if len(slots) > 1 and repeated_pairs([s.paths for s in sweeps], slots):
        # The camera stops at fewer headings than it publishes, so its tiles aren't next to
        # each other: keep the sun-facing one alone rather than join views with gaps between.
        slots = [slots[len(slots) // 2]]
        log.info("%s: tiles repeat (camera stops at fewer headings), rendering slot %d alone",
                 wdir.name, slots[0])
        sweeps = [s for s in list_sweeps(wdir, slots)
                  if not is_night_mode(s.metrics) and not is_privacy_masked(s.metrics)]
        if len(sweeps) < MIN_SWEEPS:
            log.info("%s: only %d usable sweeps on lone slot, skipping", wdir.name, len(sweeps))
            return None

    use_judge = judge is not None and judge.enabled and not full
    gate = judge.gate_score if use_judge else rcfg["highlight_threshold"]
    picked = pick_segment(sweeps, {**rcfg, "highlight_threshold": gate}, full)
    verdict = None
    if picked is not None and use_judge:
        seg, peak_i, _ = picked
        peak_global = sweeps.index(seg[peak_i])
        verdict = _judge(judge, sweeps, peak_global, cam_name, meta, tz, wdir)
        if verdict is None:
            picked = pick_segment(sweeps, rcfg, full)
        elif verdict.drama < judge.min_drama:
            log.info("%s: judge says %s %d/10, below %d", wdir.name, verdict.category, verdict.drama, judge.min_drama)
            picked = None
    if picked is None and rcfg["always_render"] and not full:
        picked = pick_segment(sweeps, rcfg, True)
    if picked is None:
        if verdict is None:
            log.info("%s: no wide highlight (peak below %.1f)", wdir.name, gate)
        return None
    seg, peak_i, peak = picked
    if len(seg) < MIN_SWEEPS:
        log.info("%s: wide highlight has only %d sweeps, skipping", wdir.name, len(seg))
        return None

    # 1. cheap pass on the raw tiles: alignment to the middle sweep (terrain only) and
    #    per-tile gains (edge bands below the logo and above the status bar), smoothed in time
    n = len(slots)
    ref = seg[len(seg) // 2]
    if any(is_privacy_masked(frame_metrics(_raw(p))) for p in ref.paths):
        log.info("%s: wide tiles carry a privacy mask, skipping", wdir.name)
        return None
    win = cv2.createHanningWindow((TILE_W // 2, (TILE_H - _BAR) // 2), cv2.CV_32F)
    ref_grads = [_ground_grad(_raw(p)) for p in ref.paths]
    shifts, gains = [], []
    lo, hi = int(TILE_H * LOGO_H) + 4, TILE_H - _BAR
    for s in seg:
        tiles = [_raw(p) for p in s.paths]
        shifts.append([tile_shift(t, rg, win) for t, rg in zip(tiles, ref_grads)])
        gains.append(tile_log_gains([_TO_LIN[t[lo:hi]] for t in tiles]))
    gains = np.array(gains)                                     # (sweeps, tiles, 3)
    if len(seg) >= 3:
        gains = np.transpose(np.array([[_smooth(gains[:, t, c], 3, 1.0) for c in range(3)]
                                       for t in range(n)]), (2, 0, 1))
    sx = np.array([[abs(d[0]) for d in sh] for sh in shifts])
    sy = np.array([[abs(d[1]) for d in sh] for sh in shifts])
    mx = int(math.ceil(np.percentile(sx, 95))) + 2
    my = int(math.ceil(np.percentile(sy, 95))) + 2

    # 2. stitch every sweep, shrink it to the output size straight away (a full-size float
    #    panorama is ~70 MB), and keep its linear mean for exposure smoothing
    out_w = int(wcfg["width"]) if n > 1 else TILE_W              # a lone tile stays 16:9
    frames, means = [], []
    out_h = None
    for i, s in enumerate(seg):
        tiles = []
        for t, (p, (dx, dy)) in enumerate(zip(s.paths, shifts[i])):
            # a lone tile keeps its logo, like an ordinary timelapse
            img = clean_tile(_raw(p)) if n > 1 else _raw(p)[: TILE_H - _BAR]
            if dx or dy:
                img = cv2.warpAffine(img, np.float32([[1, 0, -dx], [0, 1, -dy]]), (img.shape[1], img.shape[0]),
                                     flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            tiles.append(_TO_LIN[img] * np.exp(gains[i, t])[None, None, :])
        wide = join(tiles)
        wide = wide[my: wide.shape[0] - my, mx: wide.shape[1] - mx]
        if out_h is None:
            out_h = int(round(wide.shape[0] * out_w / wide.shape[1] / 2) * 2)
        means.append(wide.reshape(-1, 3).mean(0))
        frames.append(cv2.resize(_to_srgb(wide), (out_w, out_h), interpolation=cv2.INTER_AREA))
        del wide, tiles
    cadence = float(np.median(np.diff([s.ts for s in seg])))
    eg = exposure_gains(np.array(means), cadence) if len(seg) >= 5 else np.ones((len(seg), 3))
    frames = [cv2.LUT(f, _gain_lut(g)) for f, g in zip(frames, eg)]

    # 3. crossfade sweeps into a video; every output frame carries the nearer sweep's time
    fps = int(wcfg["fps"])
    hold = min(1.0, max(float(wcfg["hold"]), float(wcfg["min_seconds"]) / len(frames)))
    per = max(2, int(round(hold * fps)))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".part.mp4")
    poster = out_path.with_suffix(".jpg")
    vf = [rcfg["denoise"]] if rcfg.get("denoise") else []
    vf.append("format=yuv420p")
    cmd = [shutil.which("ffmpeg") or "ffmpeg", "-y", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{out_w}x{out_h}", "-r", str(fps), "-i", "-",
           "-vf", ",".join(vf), "-c:v", "libx264", "-preset", "medium", "-crf", str(rcfg["crf"]),
           "-movflags", "+faststart", str(tmp)]
    credit = f"{cam_name}  |  ALERTCalifornia | UC San Diego"
    stamp_h = max(out_h, 540)                                    # keep the caption readable on a short frame
    when = lambda ts: datetime.fromtimestamp(ts, timezone.utc).astimezone(tz).strftime("%Y-%m-%d %H:%M")
    if n > 1:
        stamp = lambda img, ts: _stamp_wide(img, credit, when(ts), stamp_h)
    else:
        stamp = lambda img, ts: _stamp(img, credit, when(ts))
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    written = 0
    try:
        for i in range(len(frames)):
            a = frames[i].astype(np.float32)
            b = frames[i + 1].astype(np.float32) if i + 1 < len(frames) else a
            for j in range(per):
                t = j / per if i + 1 < len(frames) else 0.0
                img = np.ascontiguousarray((a * (1 - t) + b * t + 0.5).astype(np.uint8))
                stamp(img, seg[i].ts if t < 0.5 else seg[i + 1].ts)
                if i == peak_i and j == 0:
                    cv2.imwrite(str(poster), img, [cv2.IMWRITE_JPEG_QUALITY, 92])
                proc.stdin.write(img.tobytes())
                written += 1
    finally:
        proc.stdin.close()
        rc = proc.wait()
    if rc != 0 or written == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed (exit {rc}) for {wdir}")
    tmp.replace(out_path)
    share = _share(out_path, int(wcfg["share_width"]), rcfg.get("share_crf", 25))

    to_local = lambda t: datetime.fromtimestamp(t, timezone.utc).astimezone(tz)
    hd = [heading(s) for s in slots]
    info = {
        "video": str(out_path), "share": str(share) if share else None, "poster": str(poster),
        "format": "wide" if n > 1 else "normal", "view_deg": 60 * len(hd),
        "headings": [(hd[0] - 30) % 360, (hd[-1] + 30) % 360],
        "camera": cam_name, "camera_id": meta["camera"]["id"], "kind": meta.get("kind"),
        "lat": meta["camera"]["lat"], "lon": meta["camera"]["lon"],
        "start": to_local(seg[0].ts).isoformat(), "end": to_local(seg[-1].ts).isoformat(),
        "peak_time": to_local(seg[peak_i].ts).isoformat(), "peak_score": round(peak, 2),
        "judge": verdict.to_dict() if verdict else None,
        "frames": written, "sweeps": len(seg), "cadence_s": round(cadence, 1),
        "duration_s": round(written / fps, 1), "size": [out_w, out_h],
    }
    out_path.with_suffix(".json").write_text(json.dumps(info, indent=2, ensure_ascii=False))
    log.info("rendered %s: %d sweeps, %.1fs, %dx%d, peak %.1f", out_path.name, len(seg),
             info["duration_s"], out_w, out_h, peak)
    return info


def _stamp_wide(img: np.ndarray, left: str, right: str, ref_h: int) -> None:
    """Like render._stamp, but sized from a reference height so a 5.5:1 frame's caption
    isn't tiny."""
    h, w = img.shape[:2]
    # ~4% of the height: a 3840-wide strip is usually shown at a third of its size
    scale = h / 520
    thick = max(2, int(round(scale * 1.6)))
    font = cv2.FONT_HERSHEY_SIMPLEX
    margin = int(h * 0.03)
    (rw, _), _ = cv2.getTextSize(right, font, scale, thick)
    y = h - margin
    for text, x in ((left, margin), (right, w - margin - rw)):
        cv2.putText(img, text, (x + 2, y + 2), font, scale, (0, 0, 0), thick + 2, cv2.LINE_AA)
        cv2.putText(img, text, (x, y), font, scale, (255, 255, 255), thick, cv2.LINE_AA)


def _share(master: Path, width: int, crf: int) -> Path | None:
    if not width:
        return None
    out = master.with_name(f"{master.stem}_{width}w.mp4")
    cmd = [shutil.which("ffmpeg") or "ffmpeg", "-y", "-loglevel", "error", "-i", str(master),
           "-vf", f"scale={width}:-2", "-c:v", "libx264", "-preset", "medium", "-crf", str(crf),
           "-movflags", "+faststart", str(out)]
    return out if subprocess.run(cmd).returncode == 0 else None


def render_wide_session(wroot: Path, videos: Path, session_name: str, cfg: dict,
                        judge: Judge | None = None, full: bool = False) -> list[dict]:
    results = []
    if not wroot.exists():
        return results
    for d in sorted(p for p in wroot.iterdir() if p.is_dir() and (p / "meta.json").exists()):
        try:
            info = render_wide(d, videos / f"{session_name}_{d.name}_wide.mp4", cfg, judge=judge, full=full)
        except Exception:
            log.exception("wide render failed for %s", d)
            continue
        if info:
            results.append(info)
    return results
