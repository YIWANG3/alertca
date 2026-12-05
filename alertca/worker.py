"""The background worker: one loop that runs the automatic sunrise/sunset discovery and
the all-day watch of followed cameras side by side, plus (sweep.enabled) the evening
full-day sweep of one region and (storage set up) uploads of finished videos to R2. Downloads go through a small thread
pool; renders run one at a time on their own thread so watching never pauses for them.

Followed cameras come from the database (the website edits them); the worker picks up
changes within ~20 seconds.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import api, db, storage, sweep
from .api import Camera
from .config import data_dir
from .follow import Ctx, FollowWatcher, prune_strips
from .judge import Judge
from .notify import Notifier
from .session import Discovery, State, backfill, cleanup_raw, upcoming_sessions
from .site import import_sidecars, iso, write_live

log = logging.getLogger(__name__)

SYNC_S = 20          # how often the follow list is re-read from the database
UPLOAD_S = 600       # how often clips not yet in R2 are uploaded
MAX_SLEEP_S = 20


class Worker:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.con = db.connect(cfg)
        self.notifier = Notifier(cfg)
        self.judge = Judge(cfg)
        self.triage = Judge(cfg, role="triage")
        self.state = State(data_dir(cfg) / "state.json")
        self.pool = ThreadPoolExecutor(cfg["record"]["workers"], thread_name_prefix="fetch")
        self.renderer = ThreadPoolExecutor(1, thread_name_prefix="render")
        self.rendering = 0
        self.ctx = Ctx(cfg, self.con, self.triage, self.judge, self.notifier, self.pool, self._render)
        self.watchers: dict[str, FollowWatcher] = {}
        self.cams: dict[str, Camera] = {}
        self.cams_at = 0.0
        self.discovery: Discovery | None = None
        self.retry_discovery = 0.0
        self.next_session = None
        self.sweeper = ThreadPoolExecutor(1, thread_name_prefix="sweep")
        self.sweep_job: tuple[str, Future] | None = None
        self.sweep_stop = threading.Event()
        self.retry_sweep = 0.0
        self.uploader = ThreadPoolExecutor(1, thread_name_prefix="upload")
        self.upload_job: Future | None = None

    def _render(self, fn) -> None:
        self.rendering += 1

        def run():
            try:
                fn()
            except Exception:
                log.exception("render job failed")
            finally:
                self.rendering -= 1
        self.renderer.submit(run)

    # ------------------------------------------------------------------ follows

    def _cameras(self, now: float) -> dict[str, Camera]:
        if now - self.cams_at > 600 or not self.cams:
            try:
                self.cams = {c.id: c for c in api.list_cameras()}
                self.cams_at = now
            except Exception as e:
                log.warning("camera list failed: %s", e)
        return self.cams

    def sync_follows(self, now: float) -> None:
        rows = {r["camera_id"]: r for r in db.list_follows(self.con)}
        for cid in list(self.watchers):
            if cid not in rows:
                log.info("%s: unfollowed", cid)
                self.watchers.pop(cid).stop("取消关注")
        for cid, row in rows.items():
            w = self.watchers.get(cid)
            if w is None:
                cam = self._cameras(now).get(cid)
                self.watchers[cid] = FollowWatcher(row, cam, self.ctx)
                log.info("%s: following (%s)", cid, row["name"])
            elif w.f != row:
                w.update(row)

    # ------------------------------------------------------------------ discovery

    def step_discovery(self, now: float) -> None:
        if self.discovery is None:
            pending = [s for s in upcoming_sessions(self.cfg, datetime.now(timezone.utc))
                       if not self.state.done(s.key)]
            self.next_session = pending[0] if pending else None
            s = self.next_session
            if s is None or now < s.start.timestamp() or now < self.retry_discovery:
                return
            try:
                self.discovery = Discovery(s, self.cfg, self.notifier, self.judge,
                                           exclude=set(self.watchers), con=self.con)
            except Exception:
                log.exception("could not start %s, retrying in a minute", s.key)
                self.retry_discovery = now + 60
                return
        d = self.discovery
        if now >= d.next_due:
            try:
                d.tick(now, self.pool)
            except Exception:
                log.exception("%s: step failed", d.session.key)
                d.next_due = now + 60
        if d.done(time.time()):
            self.discovery = None
            self.state.mark(d.session.key)
            self._render(lambda: self._after_session(d))

    def _after_session(self, d: Discovery) -> None:
        """Render the session, then rebuild from the 1-minute frames the strong cameras that
        never got a slot (the 10-second ones are gone by now, the 1-minute ones stay 12 h)."""
        d.finish()
        ccfg = self.cfg["cameras"]
        n = int(ccfg.get("backfill") or 0)
        if n <= 0 or not d.ok or d.pinned:
            return
        made = backfill(self.cfg, d.session.day, d.session.kind, top=n, wide=False,
                        judge=self.judge, skip=set(d.jobs), min_score=float(ccfg["promote_score"]))
        log.info("%s: backfill kept %d clips: %s", d.session.key, len(made),
                 ", ".join(r["camera"] for r in made) or "none")

    # ------------------------------------------------------------------ sweep

    def step_sweep(self, now: float) -> None:
        """Midday: take the region's frame lists. After sunset: the full-day sweep. Each
        runs once a day on its own thread."""
        scfg = self.cfg["sweep"]
        if not scfg["enabled"]:
            return
        if self.sweep_job is not None:
            key, fut = self.sweep_job
            if not fut.done():
                return
            self.sweep_job = None
            try:
                fut.result()
                self.state.mark(key)
            except Exception:
                log.exception("%s failed, retrying in 30 minutes", key)
                self.retry_sweep = now + 1800
            return
        if now < self.retry_sweep:
            return
        day = datetime.now(ZoneInfo(self.cfg["general"]["timezone"])).date()
        try:
            rise, sset = sweep.daylight(self.cfg, day)
        except ValueError:
            return
        if now >= sset + scfg["after_sunset_minutes"] * 60:
            key = f"sweep:{day}"
            if not self.state.done(key):
                log.info("starting the full-day sweep for %s", day)
                self.sweep_job = (key, self.sweeper.submit(
                    sweep.run, self.cfg, day, self.judge, self.sweep_stop))
        elif now >= (rise + sset) / 2 + 1800:
            key = f"sweeplist:{day}"
            if not self.state.done(key):
                self.sweep_job = (key, self.sweeper.submit(
                    sweep.snapshot, self.cfg, day, self.sweep_stop))

    def step_upload(self) -> None:
        if self.upload_job is not None and not self.upload_job.done():
            return

        def run():
            n = storage.sync(self.cfg)
            if n:
                log.info("uploaded %d clips to storage", n)
        self.upload_job = self.uploader.submit(run)

    # ------------------------------------------------------------------ status

    def write_status(self) -> None:
        d = self.discovery
        s = d.session if d else self.next_session
        payload = {
            "state": "session" if d else "idle",
            "cameras": d.status() if d else [],
            "follows": [w.status() for w in self.watchers.values()],
            "rendering": self.rendering,
        }
        if s is not None:
            payload.update(kind=s.kind, event=iso(s.event), start=iso(s.start), end=iso(s.end))
        try:
            write_live(self.cfg, payload)
        except OSError as e:
            log.warning("could not write live.json: %s", e)

    # ------------------------------------------------------------------ loop

    def run(self) -> None:
        n = import_sidecars(self.cfg)
        log.info("notification channels: %s", ", ".join(self.notifier.channels()) or "none")
        log.info("vision judge: %s; all-day watch: %s", self.judge.describe(), self.triage.describe())
        log.info("storage: %s; full-day sweep: %s", storage.Store(self.cfg).describe(),
                 "on" if self.cfg["sweep"]["enabled"] else "off")
        log.info("%d clips in the database", n)
        last_sync = last_prune = last_upload = 0.0
        while True:
            now = time.time()
            if now - last_sync >= SYNC_S:
                last_sync = now
                try:
                    self.sync_follows(now)
                except Exception:
                    log.exception("follow sync failed")
            self.step_discovery(now)
            self.step_sweep(now)
            if now - last_upload >= UPLOAD_S:
                last_upload = now
                self.step_upload()
            for w in list(self.watchers.values()):
                if time.time() >= w.due() - 1:
                    try:
                        w.tick(time.time())
                    except Exception:
                        log.exception("%s: watch step failed", w.id)
                        w.next_check = time.time() + 120
            self.write_status()
            if now - last_prune > 6 * 3600:
                last_prune = now
                try:
                    prune_strips(self.cfg, self.con)
                    cleanup_raw(data_dir(self.cfg), self.cfg)
                    sweep.prune(self.cfg)
                except Exception:
                    log.exception("pruning failed")
            due = [w.due() for w in self.watchers.values()]
            if self.discovery:
                due.append(self.discovery.next_due)
            elif self.next_session:
                due.append(self.next_session.start.timestamp())
            nxt = min(due, default=now + MAX_SLEEP_S)
            time.sleep(min(MAX_SLEEP_S, max(2.0, nxt - time.time())))
