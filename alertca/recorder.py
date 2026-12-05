"""Archive frames for one camera during its sunrise/sunset window and raise live alerts."""

from __future__ import annotations

import json
import logging
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import cv2

from . import api
from .cameras import Pick
from .judge import Judge, context_line
from .notify import Notifier
from .score import frame_metrics

log = logging.getLogger(__name__)


class CamRecorder:
    """Keeps <dir>/<ts>.jpg plus scores.jsonl for one camera and one window."""

    def __init__(self, pick: Pick, directory: Path, cfg: dict):
        self.pick = pick
        self.cam = pick.cam
        self.dir = directory
        self.cfg = cfg
        self.start_ts = pick.start.timestamp()
        self.end_ts = pick.end.timestamp()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.scores: dict[int, dict] = _load_scores(self.dir / "scores.jsonl")
        self.last_poll = 0.0
        self.alerted_score: float | None = None
        self.judged_ts = 0
        meta = {
            "camera": asdict(self.cam),
            "kind": pick.kind,
            "event": pick.event.isoformat(),
            "start": pick.start.isoformat(),
            "end": pick.end.isoformat(),
            "sun_az": round(pick.sun_az, 1),
            "offset_deg": round(pick.offset_deg, 1),
        }
        (self.dir / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False))

    def finished(self, now: float) -> bool:
        # One last poll after the window closes picks up the final frames.
        return now > self.end_ts + 60 and self.last_poll > self.end_ts + 30

    def poll(self, pool: ThreadPoolExecutor) -> int:
        now = time.time()
        if now < self.start_ts - 30:
            return 0
        self.last_poll = now
        # Continue from the newest frame we hold; after a gap longer than the 10-second
        # pool covers, frames_between fills the hole with 1-minute frames.
        have_from = max(self.scores) + 1 if self.scores else self.start_ts
        try:
            frames = api.frames_between(self.cam.id, have_from, self.end_ts, now)
        except Exception as e:
            log.warning("%s: frame list failed: %s", self.cam.id, e)
            return 0
        todo = [(ts, url) for ts, url in frames if not (self.dir / f"{ts}.jpg").exists()]
        if not todo:
            return 0

        def fetch(item):
            ts, url = item
            path = self.dir / f"{ts}.jpg"
            try:
                api.download(url, path)
            except Exception as e:
                log.debug("%s: %s failed: %s", self.cam.id, ts, e)
                return None
            img = cv2.imread(str(path))
            if img is None:
                path.unlink(missing_ok=True)
                return None
            return ts, frame_metrics(img)

        got = [r for r in pool.map(fetch, todo) if r is not None]
        with (self.dir / "scores.jsonl").open("a") as fh:
            for ts, m in sorted(got):
                self.scores[ts] = m
                fh.write(json.dumps({"ts": ts, **m}) + "\n")
        log.info("%s: +%d frames (%d total), latest score %.1f", self.cam.id, len(got),
                 len(self.scores), self.scores[max(self.scores)]["score"] if self.scores else 0)
        return len(got)

    def live_score(self) -> tuple[float, int] | None:
        """Median score of the last few minutes, and the newest frame's ts."""
        if not self.scores:
            return None
        newest = max(self.scores)
        recent = [m["score"] for ts, m in self.scores.items() if ts >= newest - 180]
        if len(recent) < 3:
            return None
        return statistics.median(recent), newest

    def maybe_alert(self, notifier: Notifier, session_best: list[float],
                    judge: Judge | None = None) -> None:
        live = self.live_score()
        if live is None:
            return
        score, newest = live
        threshold = self.cfg["notify"]["live_threshold"]
        if score < threshold:
            return
        # One alert per camera, and later cameras only if clearly better than what was sent.
        if self.alerted_score is not None:
            return
        if session_best and score < max(session_best) + 1.5:
            return
        verdict = None
        if judge is not None and judge.enabled:
            # Ask again at most every 10 minutes of footage while the colour stays high.
            if newest - self.judged_ts < 600:
                return
            self.judged_ts = newest
            earlier = min(self.scores, key=lambda t: abs(t - (newest - 180)))
            when = datetime.fromtimestamp(newest, timezone.utc).astimezone(
                ZoneInfo(self.cfg["general"]["timezone"]))
            ctx = context_line(self.cam.name, when.strftime("%Y-%m-%d %H:%M"), self.pick.kind,
                               (newest - self.pick.event.timestamp()) / 60)
            frames = [self.dir / f"{t}.jpg" for t in dict.fromkeys((earlier, newest))]
            verdict = judge.judge(frames, ctx, cache=self.dir / "judge.json")
            if verdict is not None and verdict.drama < judge.min_drama:
                log.info("%s: no live alert, judge says %s %d/10", self.cam.id,
                         verdict.category, verdict.drama)
                return
        self.alerted_score = score
        session_best.append(score)
        kind = "日出" if self.pick.kind == "sunrise" else "日落"
        if verdict is not None:
            body = f"{verdict.label}：{verdict.caption}（{verdict.drama}/10）"
        else:
            body = f"天空得分 {score:.1f}/10"
        notifier.send(
            f"🔥 {kind}正在上演 · {self.cam.name}",
            f"{body}。正在录制，结束后推送延时成片。",
            image=self.dir / f"{newest}.jpg",
        )
        log.info("%s: live alert sent (score %.1f)", self.cam.id, score)


def _load_scores(path: Path) -> dict[int, dict]:
    out: dict[int, dict] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                d = json.loads(line)
                out[int(d.pop("ts"))] = d
            except (ValueError, KeyError):
                continue
    return out
