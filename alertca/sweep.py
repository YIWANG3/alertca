"""Full-day timelapses (白天) for one region plus the mountains, made every evening.

1. list    every online camera in sweep.bbox, and every camera at least
           sweep.high_elevation_m high anywhere (snow): its 1-minute frames for the day. The site
           only lists the last 12 hours, so the list is taken at midday and again in the
           evening and merged (long summer days are longer than 12 hours).
2. sample  a few frames per camera, spread over the daylight hours.
3. judge   the vision model rates each camera's day from its samples.
4. pick    the best: rating at least sweep.min_drama, one camera per site, at most
           sweep.max_clips.
5. render  each pick: download all of its daylight frames, render the main view whole,
           register the clip (which uploads it when storage is set up), delete the frames.

A day's working files live in data/sweep/<day>/ (lists, samples, verdicts), so a restart
carries on where it stopped; cameras that already have a 白天 clip that day are skipped.
Requests stay sequential or a few at a time, and a run of refusals stops the sweep.
"""

from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

import cv2

from . import api, db
from .config import data_dir
from .judge import Judge, Verdict
from .render import render_dir
from .score import frame_metrics, is_privacy_masked
from .site import register_clip
from .sun import sun_event

log = logging.getLogger(__name__)

LIST_GAP_S = 0.3        # pause between frame-list requests
SAMPLE_SLACK_S = 900    # a sample may sit this far from its target time
EDGE_MIN = 20           # frames kept from this long before sunrise to after sunset
REFUSED_RUN = 8         # this many refusals in a row (S3 says 403) = being blocked
JUDGE_WORKERS = 4       # judge calls in flight at once


class Blocked(RuntimeError):
    pass


@dataclass
class Pick:
    cam_id: str
    name: str
    site: str
    verdict: Verdict
    colour: float


def region_center(cfg: dict) -> tuple[float, float]:
    la0, lo0, la1, lo1 = cfg["sweep"]["bbox"]
    return (la0 + la1) / 2, (lo0 + lo1) / 2


def daylight(cfg: dict, day: date, lat: float | None = None,
             lon: float | None = None) -> tuple[float, float]:
    """Sunrise and sunset (unix seconds) on the local day, at a point (default: the box's centre)."""
    if lat is None or lon is None:
        lat, lon = region_center(cfg)
    tz = cfg["general"]["timezone"]
    rise = sun_event(day, lat, lon, tz, "sunrise")
    sset = sun_event(day, lat, lon, tz, "sunset")
    if rise is None or sset is None:
        raise ValueError(f"no sunrise/sunset on {day} at {lat}, {lon}")
    return rise.timestamp(), sset.timestamp()


def sweep_dir(cfg: dict, day: date) -> Path:
    return data_dir(cfg) / "sweep" / day.isoformat()


def _in_box(cfg: dict, lat: float, lon: float) -> bool:
    la0, lo0, la1, lo1 = cfg["sweep"]["bbox"]
    return la0 <= lat <= la1 and lo0 <= lon <= lo1


def _high(cfg: dict, cam: api.Camera) -> bool:
    """High enough for snow (sweep.high_elevation_m; 0 = off), wherever it is."""
    high = float(cfg["sweep"].get("high_elevation_m") or 0)
    return high > 0 and (cam.elev_m or 0) >= high


def wanted(cfg: dict, cam: api.Camera) -> bool:
    return _in_box(cfg, cam.lat, cam.lon) or _high(cfg, cam)


# ---------------------------------------------------------------------------- 1. lists

def snapshot(cfg: dict, day: date, stop: threading.Event | None = None) -> dict:
    """Fetch (or refresh) the day's 1-minute frame lists for every online camera in the
    box or in the mountains, and merge them into lists.json. Returns the merged lists."""
    root = sweep_dir(cfg, day)
    root.mkdir(parents=True, exist_ok=True)
    path = root / "lists.json"
    lists: dict = json.loads(path.read_text()) if path.exists() else {}
    now = time.time()
    cams = [c for c in api.list_cameras()
            if wanted(cfg, c) and now - c.last_frame_ts < 3 * 3600]
    log.info("sweep %s: %d online cameras to list (%d in the box, %d high in the mountains)",
             day, len(cams), sum(_in_box(cfg, c.lat, c.lon) for c in cams),
             sum(not _in_box(cfg, c.lat, c.lon) for c in cams))
    got = 0
    for cam in cams:
        if stop is not None and stop.is_set():
            break
        try:
            rise, sset = daylight(cfg, day, cam.lat, cam.lon)
        except ValueError:
            continue
        lo, hi = rise - EDGE_MIN * 60, sset + EDGE_MIN * 60
        try:
            frames = api.frame_list(cam.id, "1min", "12-hour")
        except Exception as e:
            log.info("sweep: no frame list for %s (%s)", cam.id, e)
            time.sleep(LIST_GAP_S)
            continue
        entry = lists.setdefault(cam.id, {"name": cam.name, "site": cam.site, "lat": cam.lat,
                                          "lon": cam.lon, "frames": {}})
        entry["frames"].update({str(ts): url for ts, url in frames if lo <= ts <= hi})
        got += 1
        time.sleep(LIST_GAP_S)
    path.write_text(json.dumps(lists))
    log.info("sweep %s: frame lists for %d of %d cameras (%d frames listed)", day, got,
             len(cams), sum(len(v["frames"]) for v in lists.values()))
    return lists


# ---------------------------------------------------------------------------- downloads

class _Fetcher:
    """Downloads a batch a few at a time; a run of refusals raises Blocked."""

    def __init__(self, workers: int):
        self.workers = workers
        self.refused = 0
        self.lock = threading.Lock()

    def _one(self, url: str, dest: Path) -> bool:
        try:
            api.download(url, dest)
            with self.lock:
                self.refused = 0
            return True
        except HTTPError as e:
            if e.code in (403, 404):        # S3 answers 403 for a frame that is gone
                with self.lock:
                    self.refused += 1
                    if self.refused >= REFUSED_RUN:
                        raise Blocked(f"{self.refused} refusals in a row") from e
                return False
            log.info("sweep: download failed %s (%s)", dest.name, e)
            return False
        except Exception as e:
            log.info("sweep: download failed %s (%s)", dest.name, e)
            return False

    def fetch(self, items: list[tuple[str, Path]]) -> int:
        with ThreadPoolExecutor(self.workers, thread_name_prefix="sweep-fetch") as ex:
            return sum(ex.map(lambda it: self._one(*it), items))


# ---------------------------------------------------------------------------- 2-3. judge

def _sample_times(rise: float, sset: float, n: int) -> list[float]:
    a, b = rise + 45 * 60, sset - 20 * 60
    if n <= 1:
        return [(a + b) / 2]
    return [a + (b - a) * i / (n - 1) for i in range(n)]


def _context(name: str, day: date, times: list[datetime]) -> str:
    when = ", ".join(t.strftime("%H:%M") for t in times)
    return (f"Camera: {name}. {len(times)} frames from {day.isoformat()} at {when} local: "
            "the whole day, hours apart. Rate the day as a full-day timelapse played sped up: "
            "weather that moves and changes (fog rolling through, rain or storms passing, "
            "clouds building or clearing, snow, shafts of light) can score high without warm "
            "colour; a steady clear or uniformly grey day is plain.")


def judge_cameras(cfg: dict, day: date, lists: dict, judge: Judge, fetcher: _Fetcher,
                  skip: set[str], stop: threading.Event | None = None) -> list[Pick]:
    """Download each camera's samples (all cameras in one batch, a few at a time), then
    ask the judge about each camera, a few at a time."""
    tz = ZoneInfo(cfg["general"]["timezone"])
    n = int(cfg["sweep"]["samples"])
    need = max(2, n - 1)
    root = sweep_dir(cfg, day) / "samples"
    plan: dict[str, list[Path]] = {}
    todo: list[tuple[str, Path]] = []
    for cam_id, entry in sorted(lists.items()):
        if cam_id in skip or not entry["frames"]:
            continue
        try:
            rise, sset = daylight(cfg, day, entry["lat"], entry["lon"])
        except ValueError:
            continue
        frames = sorted((int(t), u) for t, u in entry["frames"].items())
        chosen: dict[int, str] = {}
        for target in _sample_times(rise, sset, n):
            ts, url = min(frames, key=lambda f: abs(f[0] - target))
            if abs(ts - target) <= SAMPLE_SLACK_S:
                chosen[ts] = url
        if len(chosen) < need:
            continue
        cdir = root / cam_id
        plan[cam_id] = [cdir / f"{ts}.jpg" for ts in sorted(chosen)]
        todo += [(u, cdir / f"{ts}.jpg") for ts, u in chosen.items() if not (cdir / f"{ts}.jpg").exists()]
    log.info("sweep %s: %d cameras to rate, %d sample frames to fetch", day, len(plan), len(todo))
    fetcher.fetch(todo)

    def rate(cam_id: str) -> Pick | None:
        if stop is not None and stop.is_set():
            return None
        entry = lists[cam_id]
        paths = [p for p in plan[cam_id] if p.exists()]
        if len(paths) < need:
            return None
        colour = 0.0
        masked = 0
        loaded = 0
        for p in paths:
            img = cv2.imread(str(p), cv2.IMREAD_REDUCED_COLOR_4)
            if img is not None:
                m = frame_metrics(img)
                loaded += 1
                if is_privacy_masked(m):
                    masked += 1
                else:
                    colour = max(colour, float(m["score"]))
        if loaded and masked * 2 >= loaded:
            log.info("sweep: %s has a privacy mask, skipping", cam_id)
            return None
        times = [datetime.fromtimestamp(int(p.stem), timezone.utc).astimezone(tz) for p in paths]
        v = judge.judge(paths, _context(entry["name"], day, times), cache=paths[0].parent / "judge.json")
        if v is None:
            return None
        return Pick(cam_id, entry["name"], entry.get("site") or cam_id.split("-cam")[0],
                    v, round(colour, 2))

    with ThreadPoolExecutor(JUDGE_WORKERS, thread_name_prefix="sweep-judge") as ex:
        return [p for p in ex.map(rate, sorted(plan)) if p is not None]


def choose(cfg: dict, picks: list[Pick]) -> list[Pick]:
    scfg = cfg["sweep"]
    good = [p for p in picks if p.verdict.drama >= int(scfg["min_drama"])
            and p.verdict.category not in ("plain", "obstructed")]
    good.sort(key=lambda p: (-p.verdict.drama, -p.colour))
    out, sites = [], set()
    for p in good:
        if p.site in sites:
            continue
        sites.add(p.site)
        out.append(p)
        if len(out) >= int(scfg["max_clips"]):
            break
    return out


# ---------------------------------------------------------------------------- 5. render

def make_clip(cfg: dict, day: date, pick: Pick, entry: dict, fetcher: _Fetcher,
              con) -> dict | None:
    frame_dir = data_dir(cfg) / "archive" / f"{day.isoformat()}_day" / pick.cam_id
    out = data_dir(cfg) / "videos" / f"{day.isoformat()}_day_{pick.cam_id}.mp4"
    frames = sorted((int(t), u) for t, u in entry["frames"].items())
    start, end = frames[0][0], frames[-1][0]
    jid = db.add_job(con, camera_id=pick.cam_id, camera_name=pick.name, source="sweep",
                     kind="day", start_ts=start, end_ts=end, status="recording",
                     dir=str(frame_dir))
    try:
        frame_dir.mkdir(parents=True, exist_ok=True)
        (frame_dir / "meta.json").write_text(json.dumps({
            "camera": {"id": pick.cam_id, "name": pick.name, "lat": entry["lat"], "lon": entry["lon"]},
            "kind": "day", "start": datetime.fromtimestamp(start, timezone.utc).isoformat(),
            "end": datetime.fromtimestamp(end, timezone.utc).isoformat()}, ensure_ascii=False))
        got = fetcher.fetch([(u, frame_dir / f"{ts}.jpg") for ts, u in frames
                             if not (frame_dir / f"{ts}.jpg").exists()])
        log.info("sweep %s: %s, %d frames fetched (%d listed)", day, pick.cam_id, got, len(frames))
        db.update_job(con, jid, status="rendering")
        outcome: dict = {}
        info = render_dir(frame_dir, out, cfg, cam_name=pick.name, full=True, judge=None,
                          fps="auto", outcome=outcome)
        reason = None
        if info is None:
            reason = outcome.get("reason") or "没有可用的画面"
        else:
            hours = (datetime.fromisoformat(info["end"]) - datetime.fromisoformat(info["start"])
                     ).total_seconds() / 3600
            need = float(cfg["sweep"]["min_hours"])
            if hours < need or info["frames"] < need * 30:
                reason = f"主画面只有 {hours:.1f} 小时 / {info['frames']} 帧"
                for k in ("video", "share", "poster"):
                    if info.get(k):
                        Path(info[k]).unlink(missing_ok=True)
                out.with_suffix(".json").unlink(missing_ok=True)
                info = None
        if info is None:
            db.update_job(con, jid, status="discarded", judge=pick.verdict.to_dict(),
                          reason=f"全天扫描 · {reason}")
            return None
        info["judge"] = pick.verdict.to_dict()
        info["source"] = "sweep"
        out.with_suffix(".json").write_text(json.dumps(info, indent=2, ensure_ascii=False))
        clip = register_clip(cfg, info, "sweep", jid)
        db.update_job(con, jid, status="kept", clip_id=clip["id"] if clip else None,
                      judge=info["judge"], peak_score=info.get("peak_score"),
                      reason=f"全天扫描 · {pick.verdict.caption}")
        return info
    except Blocked:
        db.update_job(con, jid, status="failed", reason="全天扫描 · 下载被拒，稍后再试")
        raise
    except Exception:
        log.exception("sweep %s: %s failed", day, pick.cam_id)
        db.update_job(con, jid, status="failed", reason="全天扫描 · 渲染失败")
        return None
    finally:
        shutil.rmtree(frame_dir, ignore_errors=True)


# ---------------------------------------------------------------------------- whole day

def run(cfg: dict, day: date, judge: Judge, stop: threading.Event | None = None,
        max_clips: int | None = None) -> list[dict]:
    """The evening sweep for one day. Returns the infos of the videos made."""
    if max_clips is not None:
        cfg = {**cfg, "sweep": {**cfg["sweep"], "max_clips": max_clips}}
    if not judge.enabled:
        log.warning("sweep %s: the vision judge is off, nothing to pick with", day)
        return []
    lists = snapshot(cfg, day, stop)
    con = db.connect(cfg)
    fetcher = _Fetcher(int(cfg["record"]["workers"]))
    made: list[dict] = []
    try:
        have = {c["camera_id"] for c in db.list_clips(con, day=day.isoformat(), kind="day",
                                                      include_hidden=True, limit=1000)}
        picks = judge_cameras(cfg, day, lists, judge, fetcher, have, stop)
        chosen = choose(cfg, picks)
        root = sweep_dir(cfg, day)
        (root / "verdicts.json").write_text(json.dumps(
            [{"camera_id": p.cam_id, "name": p.name, "colour": p.colour, **p.verdict.to_dict(),
              "picked": p in chosen} for p in sorted(picks, key=lambda p: -p.verdict.drama)],
            indent=1, ensure_ascii=False))
        log.info("sweep %s: %d cameras rated, %d picked: %s", day, len(picks), len(chosen),
                 ", ".join(f"{p.cam_id} {p.verdict.drama}" for p in chosen) or "none")
        for p in chosen:
            if stop is not None and stop.is_set():
                break
            info = make_clip(cfg, day, p, lists[p.cam_id], fetcher, con)
            if info:
                made.append(info)
        shutil.rmtree(root / "samples", ignore_errors=True)
    except Blocked as e:
        log.warning("sweep %s stopped: %s", day, e)
    finally:
        con.close()
    return made


def prune(cfg: dict, keep_days: int = 7) -> None:
    root = data_dir(cfg) / "sweep"
    if not root.exists():
        return
    cutoff = date.today() - timedelta(days=keep_days)
    for d in root.iterdir():
        try:
            if date.fromisoformat(d.name) < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except ValueError:
            continue
