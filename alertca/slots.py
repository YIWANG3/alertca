"""Which scanned cameras get full 10-second recording.

Recording slots used to go first come, first served, so on 2026-11-29 two cameras showing
nothing but sunlit trees filled them by 16:25. Two cloud seas that lit up after 16:33
never got a slot. Then the colour score decided, and on 2026-12-06 it gave the slots to
the sun: glare and a bare sun disc read 6-9, while fire clouds over Mt. Shasta read 3-4
and were only saved by the backfill. Patrolling cameras also won slots with one frame of
their own warm-lit mast. Now, each scan:
  - every camera whose thumbnail reaches promote_score (up to BATCH_MAX, best colour
    first) and every camera recording go on numbered contact sheets, and the judge rates
    them all in one call;
  - a candidate rated promote_drama or more gets a free slot; with all slots taken it
    takes over the lowest-rated recording camera that has recorded min_record_minutes,
    if it is rated replace_drama higher. The displaced camera keeps its frames (it is
    still rendered) and can be promoted again later;
  - a camera the judge turned down is left off the sheets for 10 minutes unless its
    colour score rises.
Without the judge (or when that call fails) the colour score decides as before, with two
guards against patrol frames: a candidate's score is the median of its newest three
10-second frames, and a recording camera's strength counts only scores the next frame
held. Promotion backfills up to 30 minutes of 10-second frames, so promoting late loses
little.
"""

from __future__ import annotations

import json
import logging
import statistics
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
from .score import frame_metrics, is_privacy_masked

log = logging.getLogger(__name__)

RECENT_S = 600       # a recording camera's strength = its best held score over this window
REVET_S = 600        # ask the judge about a turned-down camera again after this long
BATCH_MAX = 24       # candidates on the contact sheets per scan, best colour first
TILE_W, TILE_H = 320, 180
SHEET_COLS, SHEET_ROWS = 4, 4
GAP = 4


class Slots:
    def __init__(self, cfg: dict, sdir: Path, judge: Judge | None = None,
                 make: Callable[[Pick], CamRecorder] | None = None,
                 held: Callable[[str], float | None] | None = None):
        c = cfg["cameras"]
        self.cfg = cfg
        self.sdir = sdir
        self.max = c["max_per_event"]
        self.promote_at = c["promote_score"]
        self.margin = c["replace_margin"]
        self.drama_margin = c["replace_drama"]
        self.min_rec = c["min_record_minutes"] * 60
        self.judge = judge
        self.make = make or (lambda p: CamRecorder(p, sdir / p.cam.id, cfg))
        self.held = held or held_score
        self.active: dict[str, CamRecorder] = {}
        self.parked: dict[str, CamRecorder] = {}
        self.since: dict[str, float] = {}
        self.promo: dict[str, float] = {}                    # colour score it was promoted on
        self.rated: dict[str, tuple[float, int, float]] = {}  # id -> (when, drama, colour then)
        self.vetted: dict[str, tuple[float, int]] = {}      # id -> (asked at, drama)
        self.events: list[tuple[float, str, str]] = []       # (time, action, camera id)

    @property
    def need(self) -> int:
        return int(self.judge.cfg["promote_drama"]) if self.judge is not None else 0

    def strength(self, rec: CamRecorder, now: float) -> float:
        """A recording camera's colour strength: its best score over the last 10 minutes
        that the next frame held too, so one frame of a patrolling camera pointed at its
        own mast doesn't count. With no frames yet, the score it was promoted on."""
        s = [m["score"] for ts, m in sorted(rec.scores.items()) if ts >= now - RECENT_S]
        if not s:
            return self.promo.get(rec.cam.id, 0.0)
        if len(s) == 1:
            return s[0]
        return max(min(a, b) for a, b in zip(s, s[1:]))

    def _victim(self, now: float) -> CamRecorder | None:
        """The weakest recording camera (by colour) that has recorded long enough to give
        up its slot."""
        ok = [r for cid, r in self.active.items() if now - self.since[cid] >= self.min_rec]
        return min(ok, key=lambda r: self.strength(r, now)) if ok else None

    # ------------------------------------------------------------------ one scan

    def scan(self, offers: list[tuple[Pick, float, np.ndarray | None]], now: float) -> None:
        """One scan's thumbnails: (camera, colour score, thumbnail). With the judge on, the
        promising ones and the recording ones are rated together and the ratings decide;
        otherwise, or when that call fails, the colour score does."""
        offers = sorted((o for o in offers if o[0].cam.id not in self.active and o[1] >= self.promote_at),
                        key=lambda o: -o[1])
        if not offers:
            return
        if self.judge is not None and self.judge.enabled and self._scan_rated(offers, now):
            return
        for p, sc, _ in offers:
            self.offer(p, sc, now)

    def _scan_rated(self, offers: list[tuple[Pick, float, np.ndarray | None]], now: float) -> bool:
        """Rate candidates and recording cameras in one call and act on it. False when the
        judge gave no opinion (the colour score decides this scan instead)."""
        cands = []
        for p, sc, img in offers:
            last = self.rated.get(p.cam.id)
            if img is None or (last and now - last[0] < REVET_S and last[1] < self.need
                               and sc < last[2] + 1.5):
                continue
            cands.append((p, sc, img))
            if len(cands) >= BATCH_MAX:
                break
        if not cands:
            return True          # every promising camera was turned down a moment ago
        recs = [(cid, img) for cid, r in self.active.items() if (img := recent_frame(r)) is not None]
        tiles = [img for _, img in recs] + [img for _, _, img in cands]
        names = [self.active[cid].pick for cid, _ in recs] + [p for p, _, _ in cands]
        ratings = self.judge.rate_tiles(contact_sheets(tiles), self._context(names, now), len(tiles))
        if not ratings:
            return False
        rec_drama = {cid: ratings[k].drama for k, (cid, _) in enumerate(recs, 1) if k in ratings}
        rated = []
        for k, (p, sc, _) in enumerate(cands, len(recs) + 1):
            if k in ratings:
                rated.append((p, sc, ratings[k].drama))
                self.rated[p.cam.id] = (now, ratings[k].drama, sc)
        self._log_ratings(now, rec_drama, rated, ratings, recs, cands)
        state = {cid: (self.since[cid], rec_drama.get(cid), self.strength(r, now))
                 for cid, r in self.active.items()}
        by_id = {p.cam.id: (p, sc, d) for p, sc, d in rated}
        for cid, vid in plan_by_rating([(p.cam.id, d, sc) for p, sc, d in rated], state, now,
                                       self.max, self.need, self.drama_margin, self.min_rec):
            p, sc, d = by_id[cid]
            why = f"rated {d} vs {state[vid][1]}" if vid else f"rated {d}"
            self._promote(p, sc, now, self.active.get(vid) if vid else None, why)
        return True

    def _context(self, picks: list[Pick], now: float) -> str:
        tz = ZoneInfo(self.cfg["general"]["timezone"])
        when = datetime.fromtimestamp(now, timezone.utc).astimezone(tz).strftime("%Y-%m-%d %H:%M")
        lines = []
        for k, p in enumerate(picks, 1):
            m = round((now - p.event.timestamp()) / 60)
            lines.append(f"{k}: {p.cam.name}, {abs(m)} min {'after' if m >= 0 else 'before'} {p.kind}")
        return f"Local time {when}. Tiles:\n" + "\n".join(lines)

    def _log_ratings(self, now, rec_drama, rated, ratings, recs, cands) -> None:
        best = sorted(rated, key=lambda x: (-x[2], -x[1]))[:5]
        log.info("rated %d candidates (best %s); recording %s", len(rated),
                 ", ".join(f"{p.cam.id} {d}" for p, _, d in best) or "-",
                 ", ".join(f"{cid} {d}" for cid, d in rec_drama.items()) or "-")
        try:
            with (self.sdir / "rated.jsonl").open("a") as fh:
                for k, (cid, _) in enumerate(recs, 1):
                    if k in ratings:
                        fh.write(json.dumps({"ts": int(now), "id": cid, "recording": True,
                                             "drama": ratings[k].drama, "category": ratings[k].category}) + "\n")
                for k, (p, sc, _) in enumerate(cands, len(recs) + 1):
                    if k in ratings:
                        fh.write(json.dumps({"ts": int(now), "id": p.cam.id, "score": sc,
                                             "drama": ratings[k].drama, "category": ratings[k].category}) + "\n")
        except OSError:
            pass

    # ------------------------------------------------------------------ colour score

    def offer(self, p: Pick, score: float, now: float) -> bool:
        """A scanned camera's current thumbnail score, decided by colour. Returns True if it
        got a slot."""
        cid = p.cam.id
        if cid in self.active or score < self.promote_at:
            return False
        victim = None
        if len(self.active) >= self.max:
            victim = self._victim(now)
            if victim is None or score < self.strength(victim, now) + self.margin:
                return False
        held = self.held(cid)
        if held is not None and held < score:
            if held < score - 1:
                log.info("%s: thumbnail %.1f, newest frames only %.1f", cid, score, held)
            score = held
            if score < self.promote_at or (victim is not None
                                           and score < self.strength(victim, now) + self.margin):
                return False
        if not self._vet(p, now):
            return False
        why = f"{score:.1f} vs {self.strength(victim, now):.1f} over the last 10 min" if victim else ""
        self._promote(p, score, now, victim, why)
        return True

    def _promote(self, p: Pick, score: float, now: float, victim: CamRecorder | None, why: str) -> None:
        cid = p.cam.id
        if victim is not None:
            vid = victim.cam.id
            log.info("%s takes the slot of %s (%s)", cid, vid, why)
            self.parked[vid] = self.active.pop(vid)
            self.events.append((now, "park", vid))
        log.info("promoting %s (thumbnail score %.1f%s)", cid, score,
                 f", {why}" if why and victim is None else "")
        self.active[cid] = self.parked.pop(cid, None) or self.make(p)
        self.since[cid] = now
        self.promo[cid] = score
        self.events.append((now, "record", cid))

    def _vet(self, p: Pick, now: float) -> bool:
        j = self.judge
        if j is None or not j.enabled:
            return True
        need = self.need
        asked = self.vetted.get(p.cam.id)
        if asked and now - asked[0] < REVET_S:
            return asked[1] >= need
        img = _latest_frame(p.cam.id)
        if img is None:
            return True
        if is_privacy_masked(frame_metrics(img)):
            log.info("%s has a large privacy mask, keeping out", p.cam.id)
            self.vetted[p.cam.id] = (now, 0)
            self.events.append((now, "vetoed", p.cam.id))
            return False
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


def plan_by_rating(cands: list[tuple[str, int, float]],
                   recs: dict[str, tuple[float, int | None, float]], now: float, slots: int,
                   need: int, margin: int, min_rec: float) -> list[tuple[str, str | None]]:
    """Which rated candidates to record, and whose slot each takes (None = a free slot).
    cands: (id, drama, colour score); recs: recording id -> (recording since, drama or
    None if it couldn't be rated, colour strength). Best-rated candidates go first; a
    recording camera gives up its slot only after min_rec seconds, to one rated at least
    `margin` higher. One that couldn't be rated counts as `need`."""
    recs = dict(recs)
    out: list[tuple[str, str | None]] = []
    for cid, drama, colour in sorted(cands, key=lambda c: (-c[1], -c[2])):
        if drama < need:
            break
        if len(recs) < slots:
            recs[cid] = (now, drama, colour)
            out.append((cid, None))
            continue
        ok = [(rid, v) for rid, v in recs.items() if now - v[0] >= min_rec]
        if not ok:
            break
        rid, v = min(ok, key=lambda x: (need if x[1][1] is None else x[1][1], x[1][2]))
        if drama < (need if v[1] is None else v[1]) + margin:
            break                    # the rest are rated no higher
        del recs[rid]
        recs[cid] = (now, drama, colour)
        out.append((cid, rid))
    return out


def contact_sheets(tiles: list[np.ndarray]) -> list[np.ndarray]:
    """Lay tiles out SHEET_COLS across, up to SHEET_COLS x SHEET_ROWS a sheet, each
    numbered (from 1, across sheets) in a black box over its top-left corner."""
    per = SHEET_COLS * SHEET_ROWS
    sheets = []
    for start in range(0, len(tiles), per):
        chunk = tiles[start:start + per]
        rows = -(-len(chunk) // SHEET_COLS)
        sheet = np.zeros((rows * TILE_H + (rows - 1) * GAP, SHEET_COLS * TILE_W + (SHEET_COLS - 1) * GAP, 3),
                         np.uint8)
        for k, img in enumerate(chunk):
            t = cv2.resize(img, (TILE_W, TILE_H), interpolation=cv2.INTER_AREA)
            label = str(start + k + 1)
            cv2.rectangle(t, (0, 0), (14 + 14 * len(label), 28), (0, 0, 0), -1)
            cv2.putText(t, label, (6, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (255, 255, 255), 2, cv2.LINE_AA)
            y, x = divmod(k, SHEET_COLS)
            sheet[y * (TILE_H + GAP):y * (TILE_H + GAP) + TILE_H, x * (TILE_W + GAP):x * (TILE_W + GAP) + TILE_W] = t
        sheets.append(sheet)
    return sheets


def recent_frame(rec: CamRecorder) -> np.ndarray | None:
    """A recording camera's current picture for the contact sheet: of its newest three
    frames, the one with the middle score (not a patrol frame of its own mast)."""
    newest = sorted(rec.scores)[-3:]
    if not newest:
        return None
    ts = sorted(newest, key=lambda t: rec.scores[t]["score"])[len(newest) // 2]
    img = cv2.imread(str(rec.dir / f"{ts}.jpg"))
    return img


def held_score(cam_id: str, n: int = 3) -> float | None:
    """Median colour score of the camera's newest n 10-second frames, so one frame of a
    patrolling camera pointed at its own mast doesn't win it a slot. None if unreadable."""
    try:
        frames = api.frame_list(cam_id, "10sec", "30-min")[-n:]
    except Exception as e:
        log.debug("%s: frame list failed: %s", cam_id, e)
        return None
    scores = []
    for _, url in frames:
        try:
            data = api._request(url, timeout=30)
        except Exception:
            continue
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if img is not None:
            m = frame_metrics(img)
            scores.append(0.0 if is_privacy_masked(m) else m["score"])
    return statistics.median(scores) if scores else None


def _latest_frame(cam_id: str) -> np.ndarray | None:
    try:
        data = api._request(api.latest_frame_url(cam_id, "frame"), timeout=30)
    except Exception as e:
        log.debug("%s: latest frame failed: %s", cam_id, e)
        return None
    return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
