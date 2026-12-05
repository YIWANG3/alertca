"""Client for the public data behind cameras.alertcalifornia.org.

These endpoints are what the public camera map itself uses; they are not a documented
API and may change. Keep request rates modest, and credit "ALERTCalifornia | UC San Diego"
wherever the footage is shown.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

BASE_URL = "https://cameras.alertcalifornia.org"
DATA_URL = f"{BASE_URL}/public-camera-data"
USER_AGENT = "alertca-timelapse/0.1"

# Frame-list specs the site exposes, per pool. 10sec ≈ one frame every 10-15 s,
# 1min ≈ one frame a minute. The longest span is all the history there is.
SPANS = {
    "10sec": ["5-min", "15-min", "30-min"],
    "1min": ["1-hour", "3-hour", "6-hour", "12-hour"],
}
SPAN_SECONDS = {
    "5-min": 300, "15-min": 900, "30-min": 1800,
    "1-hour": 3600, "3-hour": 10800, "6-hour": 21600, "12-hour": 43200,
}


def _request(url: str, timeout: float = 30, retries: int = 3) -> bytes:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                raise
            last = e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
        time.sleep(2 * (attempt + 1))
    assert last is not None
    raise last


def get_json(url: str) -> object:
    return json.loads(_request(url))


def _bust(url: str) -> str:
    return f"{url}?rqts={int(time.time())}"


@dataclass(frozen=True)
class Camera:
    id: str
    name: str
    lat: float
    lon: float
    elev_m: float
    az: float | None
    tilt: float | None
    fov: float | None
    region: str
    county: str
    state: str
    last_frame_ts: int
    ptz_updated_ts: int

    @property
    def site(self) -> str:
        return self.id.split("-cam")[0]


def list_cameras() -> list[Camera]:
    data = get_json(_bust(f"{DATA_URL}/all_cameras-v3.json"))
    cams: list[Camera] = []
    for feat in data.get("features", []):  # type: ignore[union-attr]
        p = feat.get("properties") or {}
        coords = (feat.get("geometry") or {}).get("coordinates") or [None, None, 0]
        if p.get("id") is None or coords[0] is None:
            continue
        cams.append(Camera(
            id=p["id"],
            name=p.get("name") or p["id"],
            lon=float(coords[0]),
            lat=float(coords[1]),
            elev_m=float(coords[2] if len(coords) > 2 and coords[2] is not None else 0),
            az=_f(p.get("az_current")),
            tilt=_f(p.get("tilt_current")),
            fov=_f(p.get("fov")),
            region=p.get("region") or "",
            county=p.get("county") or "",
            state=p.get("state") or "",
            last_frame_ts=int(p.get("last_frame_ts") or 0),
            ptz_updated_ts=int(p.get("ptz_updated_ts") or 0),
        ))
    return cams


def _f(v) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def frame_list(cam_id: str, pool: str = "10sec", span: str = "30-min") -> list[tuple[int, str]]:
    """Return [(unix_ts, url)] for the frames the site still holds, oldest first."""
    data = get_json(_bust(f"{DATA_URL}/{cam_id}/{pool}/{span}.json"))
    out: list[tuple[int, str]] = []
    for f in data.get("frames", []):  # type: ignore[union-attr]
        if isinstance(f, dict) and "ts" in f and "path" in f:
            out.append((int(f["ts"]), f"{BASE_URL}/{str(f['path']).lstrip('/')}"))
        elif isinstance(f, str) and f.endswith(".jpg"):
            # Older archiver format: "<unix seconds>.jpg" next to the spec file.
            out.append((int(f[:-4]), f"{DATA_URL}/{cam_id}/{pool}/{f}"))
    out.sort()
    return out


def frames_between(cam_id: str, start_ts: float, end_ts: float, now: float | None = None) -> list[tuple[int, str]]:
    """Frames in [start_ts, end_ts], preferring 10-second frames and falling back to
    1-minute frames for whatever is older than the 10-second pool still covers."""
    now = time.time() if now is None else now
    frames: dict[int, str] = {}
    fine = frame_list(cam_id, "10sec", "30-min")
    for ts, url in fine:
        if start_ts <= ts <= end_ts:
            frames[ts] = url
    fine_start = fine[0][0] if fine else now
    if start_ts < fine_start - 30:
        age = now - start_ts
        span = next((s for s in SPANS["1min"] if SPAN_SECONDS[s] >= age + 120), "12-hour")
        for ts, url in frame_list(cam_id, "1min", span):
            if start_ts <= ts <= min(end_ts, fine_start - 1):
                frames.setdefault(ts, url)
    return sorted(frames.items())


def latest_frame_url(cam_id: str, kind: str = "frame") -> str:
    return _bust(f"{DATA_URL}/{cam_id}/latest-{kind}.jpg")


def panogrid(cam_id: str) -> list[int | None]:
    """Timestamps of the newest panorama tile at each of 12 headings (30° apart; the site
    fills every other one). All None when the camera isn't sweeping panoramas."""
    data = get_json(_bust(f"{DATA_URL}/{cam_id}/panogrid/panogrid.json"))
    ts = data.get("timestamps") if isinstance(data, dict) else None
    return [int(t) if t else None for t in (ts or [None] * 12)]


def panogrid_tile_url(cam_id: str, slot: int, ts: int) -> str:
    return f"{DATA_URL}/{cam_id}/panogrid/latest-pg-{slot}.jpg?ts={ts}"


def download(url: str, dest: Path) -> bool:
    """Download a JPEG to dest atomically. Returns False if it already existed."""
    if dest.exists():
        return False
    data = _request(url, timeout=60)
    if not data.startswith(b"\xff\xd8"):
        raise ValueError(f"not a JPEG: {url}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return True
