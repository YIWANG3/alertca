"""Which scanned cameras get full 10-second recording.

Recording slots used to go first come, first served, so on 2026-11-29 two cameras showing
nothing but sunlit trees filled them by 16:25. Two cloud seas that lit up after 16:33
never got a slot. Now:
  - a camera is promoted when its thumbnail reaches promote_score and a slot is free;
  - when all slots are taken, it can take over the weakest recording camera's slot if it
    beats that camera's best score of the last 10 minutes by replace_margin. The camera
    must also have recorded for at least min_record_minutes. The displaced camera keeps
    its frames (it is still rendered) and can be promoted again later;
  - with the vision judge on, a candidate is checked first, so sunlit trees or an orange
    haze don't take a slot. A camera it turns down is asked about again after 10 minutes.
Promotion backfills up to 30 minutes of 10-second frames, so promoting late loses little.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

import cv2
import numpy as np

from . import api
from .cameras import Pick
from .judge import Judge, context_line
from .recorder import CamRecorder

log = logging.getLogger(__name__)

RECENT_S = 600       # a recording camera's strength = its best score over this window
REVET_S = 600        # ask the judge about a turned-down camera again after this long


class Slots:
    def __init__(self, cfg: dict, sdir: Path, judge: Judge | None = None,
                 make: Callable[[Pick], CamRecorder] | None = None):
        c = cfg["cameras"]
        self.cfg = cfg
        self.max = c["max_per_event"]
        self.promote_at = c["promote_score"]
        self.margin = c["replace_margin"]
        self.min_rec = c["min_record_minutes"] * 60
        self.judge = judge
        self.make = make or (lambda p: CamRecorder(p, sdir / p.cam.id, cfg))
        self.active: dict[str, CamRecorder] = {}
        self.parked: dict[str, CamRecorder] = {}
        self.since: dict[str, float] = {}
        self.vetted: dict[str, tuple[float, int]] = {}      # id -> (asked at, drama)
        self.events: list[tuple[float, str, str]] = []       # (time, action, camera id)

    def strength(self, rec: CamRecorder, now: float) -> float:
        return max((m["score"] for ts, m in rec.scores.items() if ts >= now - RECENT_S), default=0.0)

    def offer(self, p: Pick, score: float, now: float) -> bool:
        """A scanned camera's current thumbnail score. Returns True if it got a slot."""
        cid = p.cam.id
        if cid in self.active or score < self.promote_at:
            return False
        victim = None
        if len(self.active) >= self.max:
            victim = min(self.active.values(), key=lambda r: self.strength(r, now))
            if (now - self.since[victim.cam.id] < self.min_rec
                    or score < self.strength(victim, now) + self.margin):
                return False
        if not self._vet(p, now):
            return False
        if victim is not None:
            vid = victim.cam.id
            log.info("%s takes the slot of %s (%.1f vs %.1f over the last 10 min)", cid, vid,
                     score, self.strength(victim, now))
            self.parked[vid] = self.active.pop(vid)
            self.events.append((now, "park", vid))
        log.info("promoting %s (thumbnail score %.1f)", cid, score)
        self.active[cid] = self.parked.pop(cid, None) or self.make(p)
        self.since[cid] = now
        self.events.append((now, "record", cid))
        return True

    def _vet(self, p: Pick, now: float) -> bool:
        j = self.judge
        if j is None or not j.enabled:
            return True
        need = int(j.cfg["promote_drama"])
        asked = self.vetted.get(p.cam.id)
        if asked and now - asked[0] < REVET_S:
            return asked[1] >= need
        img = _latest_frame(p.cam.id)
        if img is None:
            return True
        when = datetime.fromtimestamp(now, timezone.utc).astimezone(
            ZoneInfo(self.cfg["general"]["timezone"]))
        ctx = context_line(p.cam.name, when.strftime("%Y-%m-%d %H:%M"), p.kind,
                           (now - p.event.timestamp()) / 60)
        v = j.judge([img], ctx)
        if v is None:
            return True                      # no opinion: the colour score decides
        self.vetted[p.cam.id] = (now, v.drama)
        if v.drama < need:
            log.info("judge keeps %s out: %s %d/10 「%s」", p.cam.id, v.category, v.drama, v.caption)
            self.events.append((now, "vetoed", p.cam.id))
            return False
        return True


def _latest_frame(cam_id: str) -> np.ndarray | None:
    try:
        data = api._request(api.latest_frame_url(cam_id, "frame"), timeout=30)
    except Exception as e:
        log.debug("%s: latest frame failed: %s", cam_id, e)
        return None
    return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
