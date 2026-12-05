"""Pick the cameras worth recording for a sunrise or sunset."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .api import Camera
from .sun import solar_position, sun_event


def angle_diff(a: float, b: float) -> float:
    """Signed smallest difference a - b in degrees, in [-180, 180)."""
    return (a - b + 180) % 360 - 180


@dataclass(frozen=True)
class Pick:
    cam: Camera
    kind: str
    event: datetime          # UTC sunrise/sunset at the camera
    start: datetime          # UTC recording window
    end: datetime
    sun_az: float
    offset_deg: float        # how far the sun is from the centre of the view


def camera_window(cam: Camera, day: date, kind: str, cfg: dict) -> tuple[datetime, datetime, datetime] | None:
    tz = cfg["general"]["timezone"]
    ev = sun_event(day, cam.lat, cam.lon, tz, kind)
    if ev is None:
        return None
    before, after = cfg["schedule"][f"{kind}_window"]
    return ev, ev + timedelta(minutes=before), ev + timedelta(minutes=after)


def _in_filters(cam: Camera, ccfg: dict) -> bool:
    if ccfg["regions"] and cam.region not in ccfg["regions"]:
        return False
    bbox = ccfg["bbox"]
    if bbox and not (bbox[0] <= cam.lon <= bbox[2] and bbox[1] <= cam.lat <= bbox[3]):
        return False
    return cam.elev_m >= ccfg["min_elevation_m"]


def faces_sun(cam: Camera, sun_az: float, tolerance: float) -> tuple[bool, float]:
    if cam.az is None or cam.fov is None:
        return False, 180.0
    off = abs(angle_diff(cam.az, sun_az))
    if off > cam.fov / 2 + tolerance:
        return False, off
    # The horizon has to be in frame: vertical FOV is roughly 9/16 of horizontal.
    if cam.tilt is not None and abs(cam.tilt) > cam.fov * 9 / 32 - 2:
        return False, off
    return True, off


def select_cameras(cams: list[Camera], day: date, kind: str, cfg: dict,
                   now: float | None = None, limit: int | None = None) -> list[Pick]:
    ccfg = cfg["cameras"]
    now = time.time() if now is None else now
    stale = ccfg["max_staleness_min"] * 60
    wanted_ids = list(ccfg["ids"])

    picks: list[tuple[float, Pick]] = []
    for cam in cams:
        if wanted_ids and cam.id not in wanted_ids:
            continue
        if now - cam.last_frame_ts > stale:
            continue
        win = camera_window(cam, day, kind, cfg)
        if win is None:
            continue
        ev, start, end = win
        sun_az, _ = solar_position(ev, cam.lat, cam.lon)
        ok, off = faces_sun(cam, sun_az, ccfg["az_tolerance_deg"])
        if not wanted_ids and (not ok or not _in_filters(cam, ccfg)):
            continue
        # Sun inside the middle half of the view first. Height doesn't come into it: what
        # the view shows decides, through the thumbnail score and the judge.
        rank = max(0.0, off - (cam.fov or 60) / 4)
        picks.append((rank, Pick(cam, kind, ev, start, end, sun_az, off)))

    picks.sort(key=lambda x: x[0])
    if wanted_ids:
        return [p for _, p in picks]

    out: list[Pick] = []
    sites: set[str] = set()
    for _, p in picks:
        if ccfg["one_per_site"] and p.cam.site in sites:
            continue
        sites.add(p.cam.site)
        out.append(p)
        if len(out) >= (limit or ccfg["max_per_event"]):
            break
    return out
