"""All-day watch of the cameras followed on the website.

Downloading every 10-second frame all day would be ~2.5 GB per camera, most of it blue
sky. Instead each followed camera is checked every few minutes through its 25 KB
thumbnail (kept for the day strip on the site), and the vision model is asked about the
current frame when something may be happening: the colour score is up, the view changed,
or it hasn't been asked for a while. When it rates the view at least follow.start_drama,
recording starts. The site still holds the last 30 minutes of 10-second frames (and 12 h
of 1-minute frames), so the episode reaches back follow.lead_minutes and the build-up is
in it. Recording stops after follow.calm_minutes of calm.

Every finished episode goes to the final judge. A good one becomes a clip; otherwise its
frames are deleted, and the job records why ("平淡 2/10 · 晴空无云").

Sunrise/sunset windows (when the follow keeps them on) are always recorded, and judged
the same way afterwards.
"""

from __future__ import annotations

import logging
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

import cv2
import numpy as np

from . import api, db
from .api import Camera
from .cameras import Pick, camera_window
from .config import data_dir
from .judge import Judge, Verdict, context_line
from .notify import Notifier
from .recorder import CamRecorder
from .render import render_dir
from .score import frame_metrics, is_privacy_masked
from .site import media_dir, register_clip
from .sun import solar_position

log = logging.getLogger(__name__)

KIND_ZH = {"sunrise": "日出", "sunset": "日落", "day": "天空"}
CHANGE_ASK_S = 1800      # a changed view gets the model's attention at most this often
DARK_ALT = -6.0          # sun altitude below which a camera is in the dark


@dataclass
class Ctx:
    """What every watcher shares, owned by the worker."""
    cfg: dict
    con: object                       # sqlite3.Connection of the worker thread
    triage: Judge
    judge: Judge
    notifier: Notifier
    pool: object                      # ThreadPoolExecutor for downloads
    render: Callable[[Callable[[], None]], None]   # queue a render job


@dataclass
class Episode:
    job_id: int
    kind: str                         # day | sunrise | sunset
    rec: CamRecorder
    forced_until: float = 0.0         # inside a sunrise/sunset window: no early stop
    calm_since: float | None = None
    alerted: bool = False
    last_poll: float = 0.0


@dataclass
class Window:
    kind: str
    event: datetime
    start: float
    end: float


def sky_signature(img: np.ndarray) -> np.ndarray:
    """Coarse Lab layout of the upper part of the frame, to notice a changed view."""
    h = img.shape[0]
    top = img[int(h * 0.04): int(h * 0.62)]
    small = cv2.resize(top, (24, 10), interpolation=cv2.INTER_AREA)
    return cv2.cvtColor(small, cv2.COLOR_BGR2LAB).astype(np.float32)


def _fetch(url: str, timeout: float = 30) -> np.ndarray | None:
    try:
        data = api._request(url, timeout=timeout, retries=2)
    except Exception as e:
        log.debug("fetch failed %s: %s", url, e)
        return None
    return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)


class FollowWatcher:
    def __init__(self, follow: dict, cam: Camera | None, ctx: Ctx):
        self.ctx = ctx
        self.cfg = ctx.cfg
        self.fcfg = ctx.cfg["follow"]
        self.tz = ZoneInfo(ctx.cfg["general"]["timezone"])
        self.f = follow
        self.cam = cam or Camera(follow["camera_id"], follow["name"], follow["lat"] or 0,
                                 follow["lon"] or 0, 0, None, None, None, "", "", "", 0, 0)
        self.root = data_dir(ctx.cfg) / "archive" / "follow" / self.cam.id
        self.strip = data_dir(ctx.cfg) / "strip" / self.cam.id
        self.next_check = 0.0
        self.asked_at = 0.0
        self.asked_sig: np.ndarray | None = None
        self.level: int | None = None          # latest drama estimate (0-10)
        self.level_at = 0.0
        self.last: dict = {}                   # latest check, for live.json
        self.episode: Episode | None = None
        self.windows: list[Window] = []
        self.windows_day = None
        self._resume()

    @property
    def id(self) -> str:
        return self.cam.id

    # ------------------------------------------------------------------ state for the site

    def status(self) -> dict:
        ep = self.episode
        return {
            "id": self.cam.id, "name": self.cam.name, "lat": self.cam.lat, "lon": self.cam.lon,
            "state": "paused" if self.f["paused"] else "recording" if ep else "watching",
            "kind": ep.kind if ep else None,
            "since": int(ep.rec.start_ts) if ep else None,
            "job_id": ep.job_id if ep else None,
            "level": self.level, "level_at": int(self.level_at) or None,
            "last": self.last or None,
            "next_check": int(self.next_check) or None,
        }

    def update(self, follow: dict) -> None:
        """The follow row changed on the website (flags, pause)."""
        was_paused = self.f["paused"]
        self.f = follow
        if follow["paused"] and not was_paused:
            self.stop("暂停关注")
        if not follow["sun_windows"] or follow["paused"]:
            self.ctx.con.execute("DELETE FROM jobs WHERE camera_id = ? AND source = 'follow' "
                                 "AND status = 'planned'", (self.cam.id,))
        self.windows_day = None          # replan

    # ------------------------------------------------------------------ sun windows

    def _plan(self, now: float) -> None:
        today = datetime.fromtimestamp(now, self.tz).date()
        if self.windows_day == today:
            return
        self.windows_day = today
        self.windows = []
        for d in (today, today + timedelta(days=1)):
            for kind in self.cfg["schedule"]["events"]:
                win = camera_window(self.cam, d, kind, self.cfg)
                if win:
                    ev, start, end = win
                    self.windows.append(Window(kind, ev, start.timestamp(), end.timestamp()))
        if not self.f["sun_windows"] or self.f["paused"]:
            return
        for w in self.windows:
            if w.end > now:
                db.plan_job(self.ctx.con, camera_id=self.cam.id, camera_name=self.cam.name,
                            source="follow", kind=w.kind, start_ts=w.start, end_ts=w.end)

    def _window(self, now: float) -> Window | None:
        if not self.f["sun_windows"]:
            return None
        return next((w for w in self.windows if w.start <= now <= w.end), None)

    # ------------------------------------------------------------------ main loop

    def due(self) -> float:
        t = self.next_check
        ep = self.episode
        if ep is not None:
            t = min(t, ep.last_poll + self.cfg["record"]["poll_seconds"])
        nxt = [w.start for w in self.windows if w.start > time.time()] if self.f["sun_windows"] else []
        return min([t, *nxt])

    def tick(self, now: float) -> None:
        if self.f["paused"]:
            self.next_check = now + 600
            return
        self._plan(now)
        win = self._window(now)
        if win is not None:
            self._enter_window(win, now)
        if now >= self.next_check:
            self.check(now)
        ep = self.episode
        if ep is not None and now - ep.last_poll >= self.cfg["record"]["poll_seconds"] - 5:
            self._poll(ep, now)

    def _poll(self, ep: Episode, now: float) -> None:
        ep.last_poll = now
        ep.rec.poll(self.ctx.pool)
        db.update_job(self.ctx.con, ep.job_id, frames=len(ep.rec.scores),
                      peak_score=max((m["score"] for m in ep.rec.scores.values()), default=None))

    def check(self, now: float) -> None:
        """One look at the camera: thumbnail, colour score, maybe the vision model."""
        sun_alt = solar_position(datetime.fromtimestamp(now, timezone.utc), self.cam.lat, self.cam.lon)[1]
        dark = sun_alt < DARK_ALT
        step = self.fcfg["night_minutes"] if dark and self.episode is None else self.fcfg["check_minutes"]
        self.next_check = now + step * 60
        thumb = _fetch(api.latest_frame_url(self.cam.id, "thumb"))
        if thumb is None:
            return
        m = frame_metrics(thumb)
        masked = is_privacy_masked(m)
        eff_score = 0.0 if masked else m["score"]
        sig = sky_signature(thumb)
        day = datetime.fromtimestamp(now, self.tz).strftime("%Y-%m-%d")
        tpath = self.strip / day / f"{int(now)}.jpg"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(tpath), thumb, [cv2.IMWRITE_JPEG_QUALITY, 82])

        verdict = None
        if self.f["all_day"] or self.episode is not None:
            if (not masked or self.episode is not None) and self._should_ask(now, eff_score, sig, dark):
                verdict = self._ask(now, sun_alt)
                if verdict is not None:
                    self.asked_sig = sig
            if verdict is not None:
                self.level, self.level_at = verdict.drama, now
            elif not self.ctx.triage.enabled:
                # No vision model: the colour score stands in.
                self.level = 10 if eff_score >= self.cfg["cameras"]["promote_score"] else 0
                self.level_at = now
            elif dark and now - self.level_at > self.fcfg["recheck_minutes"] * 60:
                self.level, self.level_at = 0, now
        self.last = {"ts": int(now), "score": m["score"], "thumb": f"{self.cam.id}/{day}/{tpath.name}",
                     **({"drama": verdict.drama, "category": verdict.category, "caption": verdict.caption}
                        if verdict else {})}
        db.add_check(self.ctx.con, self.cam.id, int(now), score=m["score"], bright=m["luma"],
                     sun_alt=round(sun_alt, 1), drama=verdict.drama if verdict else None,
                     category=verdict.category if verdict else None,
                     caption=verdict.caption if verdict else None,
                     thumb=self.last["thumb"], recording=int(self.episode is not None))
        self._decide(now, verdict)

    def _should_ask(self, now: float, score: float, sig: np.ndarray, dark: bool) -> bool:
        t = self.ctx.triage
        if not t.enabled:
            return False
        if dark and score < t.gate_score:
            return False
        since = now - self.asked_at
        if self.episode is not None:
            return since >= self.fcfg["recheck_minutes"] * 60 - 30
        if score >= t.gate_score:
            return True
        if since >= self.fcfg["ask_minutes"] * 60 - 30:
            return True
        if self.asked_sig is not None and since >= CHANGE_ASK_S:
            return float(np.abs(sig - self.asked_sig).mean()) > 10
        return self.asked_sig is None

    def _ask(self, now: float, sun_alt: float) -> Verdict | None:
        img = _fetch(api.latest_frame_url(self.cam.id, "frame"), timeout=40)
        if img is None:
            return None
        self.asked_at = now
        if is_privacy_masked(frame_metrics(img)):
            return Verdict("obstructed", 0, "大块隐私打码", "rule")
        when = datetime.fromtimestamp(now, self.tz).strftime("%Y-%m-%d %H:%M")
        ctx = context_line(self.cam.name, when) + f" Sun altitude {sun_alt:.0f}°."
        return self.ctx.triage.judge([img], ctx)

    def _decide(self, now: float, verdict: Verdict | None) -> None:
        start_at = self.fcfg["start_drama"]
        lit = self.level is not None and self.level >= start_at and now - self.level_at < 1800
        ep = self.episode
        if ep is None:
            if lit and self.f["all_day"] and (verdict is not None or not self.ctx.triage.enabled):
                self._start("day", now - self.fcfg["lead_minutes"] * 60, now)
                if verdict is not None and verdict.drama >= self.ctx.judge.min_drama and self.episode:
                    self._live_alert(self.episode, verdict, now)
            return
        if verdict is not None and verdict.drama >= self.ctx.judge.min_drama:
            self._live_alert(ep, verdict, now)
        if lit or now < ep.forced_until:
            ep.calm_since = None
        else:
            ep.calm_since = ep.calm_since or now
            if now - ep.calm_since >= self.fcfg["calm_minutes"] * 60:
                self._close(ep, now, "平静下来了")
                return
        if now - ep.rec.start_ts >= self.fcfg["max_hours"] * 3600 and now >= ep.forced_until:
            self._close(ep, now, "达到单段上限")
            if lit:
                self._start("day", now, now)

    # ------------------------------------------------------------------ episodes

    def _dir(self, kind: str, start: float) -> Path:
        t = datetime.fromtimestamp(start, self.tz)
        return self.root / f"{t:%Y-%m-%d_%H%M}_{kind}"

    def _pick(self, kind: str, start: float, end: float, event: datetime | None = None) -> Pick:
        s = datetime.fromtimestamp(start, timezone.utc)
        az = solar_position(event or s, self.cam.lat, self.cam.lon)[0]
        return Pick(self.cam, kind, event or s, s, datetime.fromtimestamp(end, timezone.utc), az, 0.0)

    def _start(self, kind: str, start: float, now: float, win: Window | None = None,
               job_id: int | None = None) -> None:
        end = win.end if win else start + self.fcfg["max_hours"] * 3600 + 3600
        d = self._dir(kind, start)
        rec = CamRecorder(self._pick(kind, start, end, win.event if win else None), d, self.cfg)
        if job_id is None:
            job_id = db.add_job(self.ctx.con, camera_id=self.cam.id, camera_name=self.cam.name,
                                source="follow", kind=kind, start_ts=start, end_ts=None,
                                status="recording", dir=str(d))
        else:
            db.update_job(self.ctx.con, job_id, status="recording", dir=str(d), end_ts=None)
        self.episode = Episode(job_id, kind, rec, forced_until=win.end if win else 0.0)
        log.info("%s: recording %s from %s", self.cam.id, kind,
                 datetime.fromtimestamp(start, self.tz).strftime("%H:%M"))
        self._poll(self.episode, now)

    def _enter_window(self, win: Window, now: float) -> None:
        planned = self.ctx.con.execute(
            "SELECT id FROM jobs WHERE camera_id = ? AND source = 'follow' AND kind = ? "
            "AND start_ts = ? AND status = 'planned'", (self.cam.id, win.kind, int(win.start))).fetchone()
        ep = self.episode
        if ep is not None:
            if ep.forced_until < win.end:
                # Already recording: the episode becomes this window's and runs to its end.
                ep.forced_until = win.end
                ep.rec.end_ts = max(ep.rec.end_ts, win.end)
                ep.kind = win.kind
                db.update_job(self.ctx.con, ep.job_id, kind=win.kind)
                if planned:
                    self.ctx.con.execute("DELETE FROM jobs WHERE id = ?", (planned["id"],))
            return
        if planned is None:
            return                       # already handled (recorded, or cancelled)
        self._start(win.kind, win.start, now, win, job_id=planned["id"])

    def _live_alert(self, ep: Episode, v: Verdict, now: float) -> None:
        if ep.alerted or not self.f["notify"]:
            return
        ep.alerted = True
        newest = max(ep.rec.scores) if ep.rec.scores else None
        self.ctx.notifier.send(
            f"🔥 {self.cam.name} 正在上演",
            f"{v.label}：{v.caption}（{v.drama}/10）。正在录制，结束后推送延时。",
            image=ep.rec.dir / f"{newest}.jpg" if newest else None)

    def _close(self, ep: Episode, now: float, why: str) -> None:
        """End the episode at `now`, pick up its last frames, queue the render."""
        ep.rec.end_ts = min(ep.rec.end_ts, now)
        try:
            self._poll(ep, now + 60)
        except Exception:
            log.exception("%s: last poll failed", self.cam.id)
        self.episode = None
        db.update_job(self.ctx.con, ep.job_id, end_ts=int(now), status="rendering", reason=why)
        log.info("%s: %s episode closed (%s), %d frames", self.cam.id, ep.kind, why, len(ep.rec.scores))
        self.ctx.render(lambda: finish_episode(self.ctx.cfg, ep.job_id, ep.rec.dir, ep.kind,
                                               self.cam.name, self.f["notify"], self.ctx.judge,
                                               self.ctx.notifier))

    def stop(self, why: str) -> None:
        if self.episode is not None:
            self._close(self.episode, time.time(), why)

    def _resume(self) -> None:
        """Pick up an episode that was recording when the worker stopped."""
        for job in db.open_jobs(self.ctx.con, self.cam.id):
            d = Path(job["dir"]) if job["dir"] else None
            last = max((int(p.stem) for p in d.glob("*.jpg") if p.stem.isdigit()), default=job["start_ts"]) \
                if d and d.exists() else job["start_ts"]
            if self.episode is None and time.time() - last < 1500 and d is not None:
                kind = job["kind"]
                win = next((w for w in self._windows_for(job["start_ts"]) if w.kind == kind), None)
                end = win.end if win else job["start_ts"] + self.fcfg["max_hours"] * 3600 + 3600
                rec = CamRecorder(self._pick(kind, job["start_ts"], end, win.event if win else None), d, self.cfg)
                self.episode = Episode(job["id"], kind, rec, forced_until=win.end if win else 0.0)
                log.info("%s: resuming %s episode from %s", self.cam.id, kind,
                         datetime.fromtimestamp(job["start_ts"], self.tz).strftime("%H:%M"))
            else:
                db.update_job(self.ctx.con, job["id"], end_ts=int(last), status="rendering",
                              reason="后台重启")
                self.ctx.render(lambda j=job, dd=d: finish_episode(
                    self.ctx.cfg, j["id"], dd, j["kind"], self.cam.name, self.f["notify"],
                    self.ctx.judge, self.ctx.notifier))

    def _windows_for(self, ts: float) -> list[Window]:
        out = []
        day = datetime.fromtimestamp(ts, self.tz).date()
        for kind in self.cfg["schedule"]["events"]:
            win = camera_window(self.cam, day, kind, self.cfg)
            if win:
                out.append(Window(kind, win[0], win[1].timestamp(), win[2].timestamp()))
        return out


def finish_episode(cfg: dict, job_id: int, frame_dir: Path | None, kind: str, cam_name: str,
                   notify: bool, judge: Judge, notifier: Notifier) -> None:
    """Runs on the render thread: judge the episode, keep it as a clip or delete it."""
    con = db.connect(cfg)
    try:
        job = db.get_job(con, job_id)
        if job is None or frame_dir is None or not frame_dir.exists():
            db.update_job(con, job_id, status="discarded", reason="没有画面")
            return
        tz = ZoneInfo(cfg["general"]["timezone"])
        t = datetime.fromtimestamp(job["start_ts"], tz)
        out = media_dir(cfg) / f"{t:%Y-%m-%d}_{kind}_{job['camera_id']}_f{t:%H%M}.mp4"
        need = cfg["follow"]["keep_drama"] if kind == "day" else None
        outcome: dict = {}
        try:
            info = render_dir(frame_dir, out, cfg, cam_name=cam_name, judge=judge, whole=True,
                              min_drama=need, outcome=outcome)
        except Exception as e:
            log.exception("render failed for %s", frame_dir)
            db.update_job(con, job_id, status="failed", reason=f"渲染失败：{e}"[:200])
            return
        frames = sum(1 for _ in frame_dir.glob("*.jpg"))
        if info is None:
            db.update_job(con, job_id, status="discarded", frames=frames, judge=outcome.get("verdict"),
                          reason=outcome.get("reason") or "没有精彩时刻")
            shutil.rmtree(frame_dir, ignore_errors=True)
            log.info("%s: discarded (%s), frames deleted", frame_dir.name, outcome.get("reason"))
            return
        info["kind"] = kind
        clip = register_clip(cfg, info, "follow", job_id)
        db.update_job(con, job_id, status="kept", frames=frames, judge=info.get("judge"),
                      clip_id=clip["id"] if clip else None, peak_score=info["peak_score"],
                      reason=(info.get("judge") or {}).get("caption"))
        if notify:
            j = info.get("judge")
            rating = f"{j['label']} {j['drama']}/10 · " if j else ""
            notifier.send(f"🎞 {cam_name} {KIND_ZH.get(kind, '')}延时已生成",
                          f"{rating}{info['start'][11:16]}–{info['end'][11:16]} · {info['duration_s']:.0f} 秒",
                          image=Path(info["poster"]), video=Path(info.get("share") or info["video"]))
    finally:
        con.close()


def prune_strips(cfg: dict, con) -> None:
    days = cfg["follow"]["keep_strip_days"]
    cutoff = time.time() - days * 86400
    db.prune_checks(con, cutoff)
    root = data_dir(cfg) / "strip"
    if not root.exists():
        return
    cut_day = datetime.fromtimestamp(cutoff, ZoneInfo(cfg["general"]["timezone"])).strftime("%Y-%m-%d")
    for cam in root.iterdir():
        for d in cam.iterdir() if cam.is_dir() else []:
            if d.is_dir() and d.name < cut_day:
                shutil.rmtree(d, ignore_errors=True)
