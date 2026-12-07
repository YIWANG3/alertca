"""Scheduling and running sunrise/sunset sessions end to end."""

from __future__ import annotations

import json
import logging
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import cv2
import numpy as np

from . import api, db
from .cameras import Pick, camera_window, select_cameras
from .config import data_dir
from .judge import Judge, Verdict, context_line
from .notify import Notifier
from .recorder import CamRecorder
from .render import render_dir
from .score import frame_metrics, is_privacy_masked
from .site import build_index, iso, register_clip, write_live
from .slots import Slots
from .wide import WideRecorder, find_pano_cameras, render_wide, render_wide_session
from .sun import solar_position, sun_event

log = logging.getLogger(__name__)

# Cameras spread across the state see the sun set up to ~25 min apart; widen the
# home-based session window so every camera's own window fits inside it.
SESSION_PAD = timedelta(minutes=30)
KIND_ZH = {"sunrise": "日出", "sunset": "日落"}


@dataclass(frozen=True)
class Session:
    day: date
    kind: str
    event: datetime
    start: datetime
    end: datetime

    @property
    def key(self) -> str:
        return f"{self.day.isoformat()}_{self.kind}"


def upcoming_sessions(cfg: dict, now: datetime | None = None, days: int = 2) -> list[Session]:
    now = now or datetime.now(timezone.utc)
    tz = cfg["general"]["timezone"]
    lat, lon = cfg["general"]["home"]
    today = now.astimezone(ZoneInfo(tz)).date()
    out = []
    for d in range(-1, days + 1):
        day = today + timedelta(days=d)
        for kind in cfg["schedule"]["events"]:
            ev = sun_event(day, lat, lon, tz, kind)
            if ev is None:
                continue
            before, after = cfg["schedule"][f"{kind}_window"]
            s = Session(day, kind, ev, ev + timedelta(minutes=before) - SESSION_PAD,
                        ev + timedelta(minutes=after) + SESSION_PAD)
            if s.end > now:
                out.append(s)
    return sorted(out, key=lambda s: s.start)


class State:
    """Remembers finished sessions so a restart doesn't redo them."""

    def __init__(self, path: Path):
        self.path = path
        self.data = json.loads(path.read_text()) if path.exists() else {"done": []}

    def done(self, key: str) -> bool:
        return key in self.data["done"]

    def mark(self, key: str) -> None:
        self.data["done"] = (self.data["done"] + [key])[-60:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2))


def thumb(cam_id: str) -> tuple[float, np.ndarray | None] | None:
    """A camera's current 480x270 thumbnail (~25 KB) and its colour score (0 when a
    large digital privacy mask blocks the view)."""
    try:
        data = api._request(api.latest_frame_url(cam_id, "thumb"), timeout=20)
    except Exception as e:
        log.debug("%s: thumb failed: %s", cam_id, e)
        return None
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return None
    m = frame_metrics(img)
    if is_privacy_masked(m):
        return (0.0, None)
    return (m["score"], img)


class Discovery:
    """One sunrise/sunset session of automatic discovery, driven a step at a time by the
    worker (which also watches followed cameras in between).

    Many sun-facing cameras are scanned cheaply through their thumbnails, and full
    10-second frames are archived only for the ones that light up. A promoted camera
    backfills from its window start (the site keeps 30 min of 10-second frames), so
    promoting late loses nothing. Cameras listed in cameras.ids are always recorded.
    Followed cameras are left out: their own watcher records them."""

    def __init__(self, session: Session, cfg: dict, notifier: Notifier,
                 judge: Judge | None = None, exclude: set[str] | None = None,
                 con=None):
        self.session = session
        self.cfg = cfg
        self.notifier = notifier
        self.judge = judge
        self.con = con
        self.root = data_dir(cfg)
        self.sdir = self.root / "archive" / session.key
        ccfg = cfg["cameras"]
        self.pinned = bool(ccfg["ids"])
        cams = [c for c in api.list_cameras() if c.id not in (exclude or set())]
        self.candidates = select_cameras(cams, session.day, session.kind, cfg,
                                         limit=None if self.pinned else ccfg["scan_max"])
        self.wide = _wide_recorders(cams, session, self.sdir, cfg)
        self.ok = bool(self.candidates or self.wide)
        self.jobs: dict[str, int] = {}
        self.slots = Slots(cfg, self.sdir, judge)
        self.alerted: list[float] = []
        self.thumbs: dict[str, float] = {}
        self.next_due = 0.0
        self.last_end = max([p.end.timestamp() for p in self.candidates] +
                            [w.end_ts for w in self.wide], default=session.end.timestamp())
        if not self.ok:
            log.warning("%s: no camera faces the sun, skipping", session.key)
            return
        self.sdir.mkdir(parents=True, exist_ok=True)
        (self.sdir / "session.json").write_text(json.dumps({
            "kind": session.kind, "day": session.day.isoformat(), "event_home": session.event.isoformat(),
            "mode": "pinned" if self.pinned else "scan",
            "candidates": [{"id": p.cam.id, "name": p.cam.name, "start": p.start.isoformat(),
                            "end": p.end.isoformat(), "offset_deg": round(p.offset_deg, 1)}
                           for p in self.candidates],
        }, indent=2, ensure_ascii=False))
        log.info("%s: %s %d cameras", session.key, "recording" if self.pinned else "scanning",
                 len(self.candidates))
        if self.pinned:
            for p in self.candidates:
                self.slots.active[p.cam.id] = CamRecorder(p, self.sdir / p.cam.id, cfg)
        for w in self.wide:
            self._job(w.cam.id, w.cam.name + " · 宽幅", "wide", w.start_ts, w.end_ts, w.dir, key=f"wide:{w.cam.id}")

    def _job(self, cam_id: str, name: str, kind: str, start: float, end: float, d: Path,
             key: str | None = None) -> None:
        key = key or cam_id
        if self.con is None or key in self.jobs:
            return
        self.jobs[key] = db.add_job(self.con, camera_id=cam_id, camera_name=name, source="discover",
                                    kind=kind, start_ts=start, end_ts=end, status="recording", dir=str(d))

    def tick(self, now: float, pool: ThreadPoolExecutor) -> None:
        cfg, slots = self.cfg, self.slots
        recorders = slots.active
        # 1. scan thumbnails of cameras not recording; strong ones get a slot, or take
        #    one from a weaker recording camera
        if not self.pinned:
            live = [p for p in self.candidates if p.cam.id not in recorders
                    and p.start.timestamp() - 30 <= now <= p.end.timestamp()]
            got = list(pool.map(lambda p: thumb(p.cam.id), live))
            offers = []
            with (self.sdir / "scan.jsonl").open("a") as fh:
                for p, t in zip(live, got):
                    if t is None:
                        continue
                    sc, img = t
                    fh.write(json.dumps({"ts": int(now), "id": p.cam.id, "score": sc}) + "\n")
                    self.thumbs[p.cam.id] = sc
                    # keep the picture only for the ones that may go on the judge's sheets
                    offers.append((p, sc, img if sc >= slots.promote_at else None))
            del got
            slots.scan(offers, now)
        for cid, r in recorders.items():
            self._job(cid, r.cam.name, self.session.kind, r.start_ts, r.end_ts, r.dir)

        # 2. archive frames for recording cameras
        active = [r for r in recorders.values() if not r.finished(now)]
        for r in active:
            if now >= r.start_ts - 30:
                r.poll(pool)
                r.maybe_alert(self.notifier, self.alerted, self.judge)
        # 3. wide sweeps from panorama cameras
        for w in self.wide:
            if not w.finished(now):
                w.poll(pool)

        # when to come back
        now = time.time()
        poll = cfg["record"]["poll_seconds"]
        starts = [p.start.timestamp() - 30 - now for p in self.candidates if p.start.timestamp() - 30 > now]
        nxt = poll if not starts or len(starts) < len(self.candidates) else min(starts)
        if any(w.start_ts - 30 <= now <= w.end_ts + 60 for w in self.wide):
            nxt = min(nxt, cfg["wide"]["poll_seconds"])
        elif self.wide and not self.candidates:
            nxt = min(nxt, max(5, min(w.start_ts for w in self.wide) - 30 - now))
        # Wake right after a window closes so its final frames get picked up.
        closing = [r.end_ts + 31 - now for r in active if r.end_ts + 31 > now]
        if closing:
            nxt = min(nxt, max(min(closing), 5))
        if now < self.last_end + 60:
            nxt = min(nxt, max(self.last_end + 61 - now, 5))
        self.next_due = now + max(5, nxt)

    def done(self, now: float) -> bool:
        return (not self.ok) or (
            now > self.last_end + 60
            and not any(not r.finished(now) for r in self.slots.active.values())
            and all(w.finished(now) for w in self.wide))

    def status(self) -> list[dict]:
        return _status_cameras(self.candidates, self.slots, self.thumbs, self.wide)

    def finish(self) -> list[dict]:
        """Render everything recorded (runs on the render thread)."""
        if not self.ok:
            return []
        if self.slots.events:
            tz = ZoneInfo(self.cfg["general"]["timezone"])
            (self.sdir / "slots.json").write_text(json.dumps(
                [{"time": datetime.fromtimestamp(t, tz).strftime("%H:%M:%S"), "action": a, "camera": c}
                 for t, a, c in self.slots.events], indent=1))
        con = db.connect(self.cfg)
        try:
            for jid in self.jobs.values():
                db.update_job(con, jid, status="rendering")
            outcomes: dict[str, dict] = {}
            results = render_session(self.sdir, self.cfg, judge=self.judge, outcomes=outcomes)
            wide = render_wide_session(self.sdir / "wide", data_dir(self.cfg) / "videos", self.sdir.name,
                                       self.cfg, judge=self.judge)
            rendered: dict[str, dict] = {}
            for info in results:
                rendered[info["camera_id"]] = info
            for info in wide:
                rendered[f"wide:{info.get('camera_id')}"] = info
            for key, jid in self.jobs.items():
                info = rendered.get(key)
                if info:
                    clip = register_clip(self.cfg, info, "discover", jid)
                    db.update_job(con, jid, status="kept", clip_id=clip["id"] if clip else None,
                                  judge=info.get("judge"), peak_score=info.get("peak_score"),
                                  reason=(info.get("judge") or {}).get("caption"))
                else:
                    o = outcomes.get(key, {})
                    db.update_job(con, jid, status="discarded", judge=o.get("verdict"),
                                  reason=o.get("reason") or "没有精彩时刻")
        finally:
            con.close()
        results += wide
        results.sort(key=lambda r: (-(r.get("judge") or {}).get("drama", -1), -r["peak_score"]))
        build_index(self.cfg)
        report(self.session.kind, self.session.day, results, self.notifier)
        cleanup_raw(self.root, self.cfg)
        return results


def _wide_recorders(cams: list, session: Session, sdir: Path, cfg: dict) -> list[WideRecorder]:
    """One recorder per site that is sweeping panoramas, aimed at the sun's bearing there."""
    wcfg = cfg["wide"]
    if not wcfg["enabled"]:
        return []
    try:
        found = find_pano_cameras(cams)[: wcfg["max_sites"]]
    except Exception:
        log.exception("panorama camera lookup failed")
        return []
    out = []
    for cam in found:
        win = camera_window(cam, session.day, session.kind, cfg)
        if win is None:
            continue
        ev, start, end = win
        sun_az = solar_position(ev, cam.lat, cam.lon)[0]
        out.append(WideRecorder(cam, session.kind, ev, start, end, sun_az, sdir / "wide" / cam.id, cfg))
    if out:
        log.info("%s: wide capture from %d panorama cameras: %s", session.key, len(out),
                 ", ".join(w.cam.id for w in out))
    return out


def _status_cameras(candidates: list, slots: Slots, thumbs: dict[str, float],
                    wide: list | None = None) -> list[dict]:
    """Which discovery cameras are watched, scored and recorded now (for live.json)."""
    cams = []
    for p in candidates:
        cid = p.cam.id
        rec = slots.active.get(cid)
        state = "recording" if rec else "parked" if cid in slots.parked else "watching"
        score = None
        if rec is not None and rec.scores:
            score = rec.scores[max(rec.scores)]["score"]
        elif cid in thumbs:
            score = thumbs[cid]
        cams.append({"id": cid, "name": p.cam.name, "lat": p.cam.lat, "lon": p.cam.lon,
                     "state": state, "score": score,
                     "window": [iso(p.start), iso(p.end)]})
    for w in wide or []:
        last = w.scores[max(w.scores)]["score"] if w.scores else None
        cams.append({"id": w.cam.id, "name": w.cam.name, "lat": w.cam.lat, "lon": w.cam.lon,
                     "state": "recording", "wide": True, "score": last,
                     "window": [iso(w.start_ts), iso(w.end_ts)]})
    return cams


def render_session(sdir: Path, cfg: dict, full: bool = False,
                   judge: Judge | None = None, outcomes: dict | None = None) -> list[dict]:
    vids = data_dir(cfg) / "videos"
    results = []
    for cam_dir in sorted(p for p in sdir.iterdir() if p.is_dir() and p.name != "wide"):
        out = vids / f"{sdir.name}_{cam_dir.name}.mp4"
        outcome: dict = {}
        if outcomes is not None:
            outcomes[cam_dir.name] = outcome
        try:
            info = render_dir(cam_dir, out, cfg, full=full, judge=judge, outcome=outcome)
        except Exception:
            log.exception("render failed for %s", cam_dir)
            outcome["reason"] = "渲染失败"
            continue
        if info:
            results.append(info)
    return _ranked(results)


def _ranked(results: list[dict]) -> list[dict]:
    # The judge's rating ranks first when there is one; the colour score breaks ties.
    return sorted(results, key=lambda r: (-(r.get("judge") or {}).get("drama", -1), -r["peak_score"]))


def _scan_best(sdir: Path) -> dict[str, tuple[float, int]]:
    """Each camera's best thumbnail score in a session's scan log, and when it scored it."""
    best: dict[str, tuple[float, int]] = {}
    scan = sdir / "scan.jsonl"
    if not scan.exists():
        return best
    for line in scan.open():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        score = r.get("score") or 0.0
        if score > best.get(r["id"], (-1.0, 0))[0]:
            best[r["id"]] = (score, int(r["ts"]))
    return best


def _scan_ranking(sdir: Path, min_score: float = 0.0) -> list[str]:
    """Camera ids from a session's scan log, best colour score first (those that reached
    min_score at some point)."""
    best = _scan_best(sdir)
    return sorted((i for i in best if best[i][0] >= min_score), key=lambda i: best[i][0],
                  reverse=True)


PREJUDGE_MAX = 60   # most cameras the judge looks at before a backfill picks


def _prejudge(cfg: dict, day: date, kind: str, sdir: Path, ids: list[str],
              cams: dict, judge: Judge) -> list[str]:
    """Show the judge one frame per camera, from when its thumbnail scored best, before
    fetching anything: lens fog and glare score high on colour alone and would otherwise
    take the backfill's places. Returns the cameras rated at least judge.promote_drama,
    best first, then those it had no opinion on (in colour order)."""
    best = _scan_best(sdir)
    tz = ZoneInfo(cfg["general"]["timezone"])
    need = int(judge.cfg["promote_drama"])

    def rate(cid: str):
        ts = best[cid][1]
        try:
            frames = api.frames_between(cid, ts - 180, ts + 180)
            if not frames:
                return None
            fts, url = min(frames, key=lambda f: abs(f[0] - ts))
            img = cv2.imdecode(np.frombuffer(api._request(url, timeout=30), np.uint8),
                               cv2.IMREAD_COLOR)
        except Exception as e:
            log.info("backfill: no frame of %s to judge (%s)", cid, e)
            return None
        if img is None:
            return None
        if is_privacy_masked(frame_metrics(img)):
            return Verdict("obstructed", 0, "大块隐私打码", "rule")
        cam = cams[cid]
        win = camera_window(cam, day, kind, cfg)
        ctx = context_line(cam.name, datetime.fromtimestamp(fts, tz).strftime("%Y-%m-%d %H:%M"),
                           kind, (fts - win[0].timestamp()) / 60 if win else None)
        return judge.judge([img], ctx)

    with ThreadPoolExecutor(4, thread_name_prefix="prejudge") as ex:
        verdicts = list(ex.map(rate, ids))
    rated, unknown = [], []
    for cid, v in zip(ids, verdicts):
        if v is None:
            unknown.append(cid)
        elif v.drama >= need:
            rated.append((-v.drama, -best[cid][0], cid))
        else:
            log.info("backfill: judge passes over %s: %s %d/10 「%s」", cid, v.category,
                     v.drama, v.caption)
    return [cid for *_, cid in sorted(rated)] + unknown


def _ts(s: str | None) -> float:
    return datetime.fromisoformat(s).timestamp() if s else time.time()


def backfill(cfg: dict, day: date, kind: str, *, camera_ids: list[str] | None = None,
             top: int = 3, full: bool = False, wide: bool = True,
             judge: Judge | None = None, skip: set[str] | None = None,
             min_score: float = 0.0) -> list[dict]:
    """Rebuild a sunrise/sunset that already happened, as extra ("_missed", 事后回补) clips.

    Ordinary cameras are fetched again from the frames the site still keeps (about 12 h, one
    a minute). Without camera_ids the picks are the best-scoring cameras of that session's
    scan (at least min_score, none in skip), or the usual sun-facing picks when there was
    no session. Panorama sweeps the
    session captured but did not render are rendered too; those can't be fetched again.
    Cameras that already have a clip of this event are skipped unless named. Every camera
    tried gets a job row, every video a clip row."""
    root = data_dir(cfg) / "archive"
    sdir = root / f"{day.isoformat()}_{kind}"
    bdir = root / f"{day.isoformat()}_{kind}_missed"
    vids = data_dir(cfg) / "videos"
    stem = f"{day.isoformat()}_{kind}"
    con = db.connect(cfg)
    try:
        have = {(c["camera_id"], c["format"]) for c in
                db.list_clips(con, day=day.isoformat(), kind=kind, include_hidden=True, limit=1000)}
        results: list[dict] = []

        def finish(cam_id: str, cam_name: str, job_kind: str, start: float, end: float,
                   frame_dir: Path, info: dict | None, outcome: dict) -> None:
            jid = db.add_job(con, camera_id=cam_id, camera_name=cam_name, source="discover",
                             kind=job_kind, start_ts=start, end_ts=end, status="rendering",
                             dir=str(frame_dir))
            if info:
                clip = register_clip(cfg, info, "discover", jid)
                caption = (info.get("judge") or {}).get("caption")
                db.update_job(con, jid, status="kept", clip_id=clip["id"] if clip else None,
                              judge=info.get("judge"), peak_score=info.get("peak_score"),
                              reason="事后回补" + (f" · {caption}" if caption else ""))
                results.append(info)
            else:
                db.update_job(con, jid, status="discarded", judge=outcome.get("verdict"),
                              reason="事后回补 · " + (outcome.get("reason") or "没有精彩时刻"))

        # Panorama sweeps from the night's session that did not become a video.
        wroot = sdir / "wide"
        wide_ids = {d.name for d in wroot.iterdir() if d.is_dir()} if wroot.exists() else set()
        if wide:
            for d in sorted(wroot.iterdir() if wroot.exists() else []):
                if not (d / "meta.json").exists():
                    continue
                if (d.name, "wide") in have and d.name not in (camera_ids or []):
                    log.info("%s: already has a wide clip of this %s", d.name, kind)
                    continue
                meta = json.loads((d / "meta.json").read_text())
                outcome: dict = {}
                try:
                    info = render_wide(d, vids / f"{stem}_{d.name}_missed_wide.mp4", cfg,
                                       judge=judge, full=full)
                except Exception:
                    log.exception("wide render failed for %s", d)
                    info, outcome["reason"] = None, "渲染失败"
                if info is None and "reason" not in outcome:
                    outcome["reason"] = "色彩分不够" if not full else "可用的扫视太少"
                finish(d.name, meta["camera"].get("name", d.name), "wide",
                       _ts(meta.get("start")), _ts(meta.get("end")), d, info, outcome)

        # Ordinary cameras, fetched again.
        cams = {c.id: c for c in api.list_cameras()}
        if camera_ids:
            ids = [i for i in camera_ids if i not in wide_ids]
        else:
            ranked = [i for i in _scan_ranking(sdir, min_score) if i in cams]
            if not (sdir / "scan.jsonl").exists():
                ranked = [p.cam.id for p in select_cameras(list(cams.values()), day, kind, cfg)]
            ids = [i for i in ranked if i not in wide_ids and (i, "normal") not in have
                   and i not in (skip or set())]
            if min_score and judge is not None and judge.enabled and ids:
                ids = _prejudge(cfg, day, kind, sdir, ids[:PREJUDGE_MAX], cams, judge)
            ids = ids[:top]
        with ThreadPoolExecutor(cfg["record"]["workers"]) as pool:
            for cid in ids:
                cam = cams.get(cid)
                if cam is None:
                    log.warning("%s: no such camera", cid)
                    continue
                ev, start, end = camera_window(cam, day, kind, cfg)
                sun_az, _ = solar_position(ev, cam.lat, cam.lon)
                rec = CamRecorder(Pick(cam, kind, ev, start, end, sun_az, 0.0), bdir / cid, cfg)
                rec.poll(pool)
                if not rec.scores:
                    log.info("%s: no frames of this %s online any more", cid, kind)
                    continue
                log.info("%s: %d frames fetched", cid, len(rec.scores))
                outcome = {}
                try:
                    info = render_dir(bdir / cid, vids / f"{stem}_{cid}_missed.mp4", cfg,
                                      full=full, judge=judge, outcome=outcome)
                except Exception:
                    log.exception("render failed for %s", cid)
                    info, outcome["reason"] = None, "渲染失败"
                finish(cid, cam.name, kind, start.timestamp(), end.timestamp(), bdir / cid,
                       info, outcome)
    finally:
        con.close()
    build_index(cfg)
    return _ranked(results)


def _rating(r: dict) -> str:
    j = r.get("judge")
    return f"{j['label']} {j['drama']}/10" if j else f"得分 {r['peak_score']:.1f}"


def report(kind: str, day: date, results: list[dict], notifier: Notifier) -> None:
    zh = KIND_ZH.get(kind, kind)
    if not results:
        log.info("%s %s: nothing dramatic, no video", day, kind)
        return
    best = results[0]
    start = best["start"][11:16]
    end = best["end"][11:16]
    lines = []
    if best.get("judge"):
        lines.append(best["judge"]["caption"])
    lines.append(f"{best['camera']} · {start}–{end} · {_rating(best)} · {best['duration_s']:.0f} 秒")
    for r in results[1:]:
        lines.append(f"另有 {r['camera']}（{_rating(r)}）")
    notifier.send(f"🎞 {day:%m/%d} {zh}延时已生成", "\n".join(lines),
                  image=Path(best["poster"]), video=Path(best.get("share") or best["video"]))


def cleanup_raw(root: Path, cfg: dict) -> None:
    days = cfg["record"]["keep_raw_days"]
    if not days:
        return
    cutoff = time.time() - days * 86400
    arch = root / "archive"
    if not arch.exists():
        return
    for sdir in arch.iterdir():
        if sdir.name == "follow":
            # archive/follow/<camera>/<episode>: an open episode gets new files every poll
            for ep in sdir.glob("*/*"):
                if ep.is_dir() and ep.stat().st_mtime < cutoff:
                    log.info("removing old raw frames %s", ep)
                    shutil.rmtree(ep, ignore_errors=True)
            continue
        if sdir.is_dir() and sdir.stat().st_mtime < cutoff:
            log.info("removing old raw frames %s", sdir)
            shutil.rmtree(sdir, ignore_errors=True)


def run_forever(cfg: dict) -> None:
    from .worker import Worker
    Worker(cfg).run()
