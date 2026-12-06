"""Media-folder bookkeeping for the website: clip records for the database, the live
status file the worker writes, and a static index.json snapshot.

Everything the site needs from the backend lives in the media folder (data/videos):
  index.json   every highlight, newest first
  live.json    the session in progress (or the next one), rewritten every scan
  *.mp4 / *.jpg the videos and posters
With storage set up (storage.py) the files move to Cloudflare R2 right after rendering;
the sidecar is marked "stored": "r2" and the site loads media from storage.public_url.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import data_dir

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
_STEM = re.compile(r"^(\d{4}-\d{2}-\d{2})_(sunrise|sunset|day)_(.+?)(_missed)?(?:_wide)?$")


def media_dir(cfg: dict) -> Path:
    return data_dir(cfg) / "videos"


def _atomic_write(path: Path, data: str) -> None:
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_text(data)
    os.replace(tmp, path)


_CAMS: dict = {"at": 0.0, "by_id": {}}


def camera_meta(camera_id: str | None):
    """The camera's entry in ALERTCalifornia's list (county, position), cached for a day;
    None when it isn't listed or the list can't be read."""
    if not camera_id:
        return None
    now = time.time()
    if now - _CAMS["at"] > 86400:
        _CAMS["at"] = now
        try:
            from . import api
            _CAMS["by_id"] = {c.id: c for c in api.list_cameras()}
        except Exception as e:
            log.warning("camera list for clip records failed: %s", e)
            _CAMS["at"] = now - 86400 + 600       # try again in ten minutes
    return _CAMS["by_id"].get(camera_id)


def clip_record(cfg: dict, info: dict, source: str | None = None, job_id: int | None = None) -> dict | None:
    """What the site shows for one rendered video, from its render info / sidecar."""
    mdir = media_dir(cfg)
    video = Path(info.get("video", ""))
    stored = info.get("stored") == "r2"           # files live in R2, not data/videos
    if not video.name or not (stored or (mdir / video.name).exists()):
        return None
    m = _STEM.match(video.stem)
    share = Path(info["share"]).name if info.get("share") else None
    poster = mdir / Path(info["poster"]).name
    if stored:
        small_name = info.get("poster_small")
    else:
        small = _small_poster(poster)
        small_name = small.name if small else None
        share = share if share and (mdir / share).exists() else None
    source = source or info.get("source") or ("manual" if video.stem.startswith("manual_") else "discover")
    camera_id = info.get("camera_id") or (m.group(3) if m else None)
    cam = camera_meta(camera_id)
    return {
        "id": video.stem,
        "job_id": job_id if job_id is not None else info.get("job_id"),
        "day": m.group(1) if m else info["start"][:10],
        "kind": info.get("kind") if info.get("kind") in ("sunrise", "sunset", "day")
        else (m.group(2) if m else "day"),
        "source": source,
        "camera": info["camera"],
        "camera_id": camera_id,
        "county": info.get("county") or (cam.county if cam else None),
        "lat": info.get("lat") if info.get("lat") is not None else (cam.lat if cam else None),
        "lon": info.get("lon") if info.get("lon") is not None else (cam.lon if cam else None),
        "start": info["start"],
        "end": info["end"],
        "peak_time": info["peak_time"],
        "peak_score": info["peak_score"],
        "judge": info.get("judge"),
        "duration_s": info["duration_s"],
        "video": video.name,
        "share": share,
        "poster": poster.name,
        "poster_small": small_name,
        "format": info.get("format", "normal"),
        "view_deg": info.get("view_deg"),
        "size": info.get("size"),
        "extra": bool(m and m.group(4)),
    }


def register_clip(cfg: dict, info: dict, source: str, job_id: int | None = None) -> dict | None:
    """Store a freshly rendered video in the database (the replays list) and tag its
    sidecar, so a rebuild from sidecars keeps the source."""
    from . import db
    side = media_dir(cfg) / f"{Path(info.get('video', '')).stem}.json"
    try:                                       # the worker's periodic sync may have uploaded the
        disk = json.loads(side.read_text())    # clip (and deleted the local files) since it rendered
        info = {**info, **{k: disk[k] for k in ("stored", "poster_small") if k in disk}}
    except (OSError, ValueError):
        pass
    rec = clip_record(cfg, info, source, job_id)
    if rec is None:
        log.warning("%s: no video to register", side.stem)
        return None
    try:
        data = json.loads(side.read_text())
        data.update({"source": source, "job_id": job_id})
        side.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    except (OSError, ValueError):
        pass
    con = db.connect(cfg)
    try:
        db.save_clip(con, rec)
    finally:
        con.close()
    try:
        from .storage import publish
        publish(cfg, rec["id"])
    except Exception as e:                     # the worker's periodic sync retries it
        log.warning("%s: upload to storage failed: %s", rec["id"], e)
    return rec


def import_sidecars(cfg: dict) -> int:
    """Load every video sidecar in the media folder into the database (first run, or after
    copying videos in by hand). Existing rows keep their star/hide flags."""
    from . import db
    con = db.connect(cfg)
    n = 0
    try:
        for side in sorted(media_dir(cfg).glob("*.json")):
            if side.name in ("index.json", "live.json"):
                continue
            try:
                info = json.loads(side.read_text())
            except (OSError, ValueError):
                continue
            rec = clip_record(cfg, info) if "video" in info else None
            if rec:
                db.save_clip(con, rec)
                n += 1
    finally:
        con.close()
    return n


def build_index(cfg: dict) -> list[dict]:
    """Collect every rendered video's sidecar into index.json, newest first. (A static
    snapshot of the replays; the site itself reads them from the API.)"""
    mdir = media_dir(cfg)
    items = []
    for side in mdir.glob("*.json"):
        if side.name in ("index.json", "live.json"):
            continue
        try:
            info = json.loads(side.read_text())
        except (OSError, ValueError):
            continue
        rec = clip_record(cfg, info) if "video" in info else None
        if rec:
            items.append(rec)
    items.sort(key=lambda x: (x["day"], x["peak_time"]), reverse=True)
    mdir.mkdir(parents=True, exist_ok=True)
    _atomic_write(mdir / "index.json", json.dumps(
        {"updated": int(time.time()), "videos": items}, indent=1, ensure_ascii=False))
    return items


def _small_poster(poster: Path, width: int = 640) -> Path | None:
    """640 px copy of a poster for the gallery grid (the full one is 1080p)."""
    small = poster.with_name(f"{poster.stem}_{width}.jpg")
    if small.exists():
        return small
    try:
        import cv2
        img = cv2.imread(str(poster))
        if img is None:
            return None
        h, w = img.shape[:2]
        img = cv2.resize(img, (width, round(h * width / w)), interpolation=cv2.INTER_AREA)
        cv2.imwrite(str(small), img, [cv2.IMWRITE_JPEG_QUALITY, 84])
        return small
    except Exception as e:
        log.warning("small poster failed for %s: %s", poster.name, e)
        return None


def write_live(cfg: dict, payload: dict) -> None:
    mdir = media_dir(cfg)
    mdir.mkdir(parents=True, exist_ok=True)
    _atomic_write(mdir / "live.json", json.dumps(
        {"updated": int(time.time()), **payload}, ensure_ascii=False))


def iso(dt: datetime | float) -> str:
    if not isinstance(dt, datetime):
        dt = datetime.fromtimestamp(dt, timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
