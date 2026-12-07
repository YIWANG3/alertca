"""Configuration: defaults, TOML file, and environment overrides for secrets."""

from __future__ import annotations

import copy
import os
import tomllib
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "general": {
        # Where frames, videos and state live. Relative paths resolve against the config file.
        "data_dir": "data",
        # Timezone used for dates, schedules and the timestamp burned into videos.
        "timezone": "America/Los_Angeles",
        # Reference point [lat, lon] used to schedule sessions. Each camera still gets
        # its own sunrise/sunset window from its own coordinates.
        "home": [34.05, -118.25],
    },
    "cameras": {
        # Explicit camera ids (e.g. "mtdisappointment-cam02"). Empty = pick automatically
        # from the cameras that face the sun at the event.
        "ids": [],
        # Cameras scanned through their thumbnails during each window: every one that faces
        # the sun (~200 statewide, 25 KB a look every poll_seconds)...
        "scan_max": 250,
        # ...and promoted to full 10-second recording once their score reaches this,
        # up to max_per_event at a time. (Ignored when ids is set: those always record.)
        "promote_score": 3.0,
        "max_per_event": 6,
        # With every slot taken, a camera can take over the lowest-rated recording camera's
        # slot when the judge rates it this much higher (each scan rates them together)...
        "replace_drama": 2,
        # ...or, without the judge, when its colour score beats that camera's best score of
        # the last 10 minutes by this much. The camera giving up its slot must have
        # recorded for at least min_record_minutes.
        "replace_margin": 1.0,
        "min_record_minutes": 10,
        # After each sunrise/sunset, up to this many cameras that scored at least
        # promote_score in the scan but never got a recording slot are rebuilt from the
        # site's 1-minute frames (kept 12 h) as 回补 clips; the judge decides as usual.
        # 0 = off.
        "backfill": 8,
        # Optional filters for automatic selection.
        "regions": [],          # e.g. ["LAC", "VNC"]
        "bbox": [],             # [min_lon, min_lat, max_lon, max_lat]
        "min_elevation_m": 0,   # 0 = any height (the view decides, not the height)
        # How far (degrees) the sun may sit outside the camera's horizontal field of view.
        "az_tolerance_deg": 10,
        # Skip cameras whose latest frame is older than this.
        "max_staleness_min": 15,
        # Only one camera per site (e.g. foo-cam01 / foo-cam02).
        "one_per_site": True,
    },
    "schedule": {
        "events": ["sunrise", "sunset"],
        # Minutes relative to the event: [start, end].
        "sunrise_window": [-40, 50],
        "sunset_window": [-50, 30],   # the afterglow is over half an hour after sunset
    },
    "record": {
        "poll_seconds": 240,
        "workers": 4,
        # Raw frames older than this are deleted after rendering (videos are kept).
        # 0 = keep forever.
        "keep_raw_days": 3,
    },
    "render": {
        "fps": "auto",            # or a number; auto = ~8 s of video at 12-24 fps
        "crf": 20,
        # Smaller copy pushed in notifications (the 1080p master stays on disk); 0 disables.
        "share_width": 1280,
        "share_crf": 25,
        "width": 1920,
        "height": 1080,
        # Drama score (0-10) the smoothed curve must reach for a highlight video.
        "highlight_threshold": 4.5,
        "pad_minutes": 4,
        "min_minutes": 8,
        "deflicker": True,
        # ffmpeg filter for dusk sensor noise; "" disables it.
        "denoise": "hqdn3d=2:2:3:3",
        # Also render the whole window when nothing dramatic happened.
        "always_render": False,
    },
    "notify": {
        # Live "it's happening now" alert when the score holds above this.
        "live_threshold": 5.5,
        # Local macOS notification (handy for testing on a Mac; ignored elsewhere).
        "macos": True,
        "ntfy": {"url": ""},                         # e.g. https://ntfy.sh/<secret-topic>
        "telegram": {"bot_token": "", "chat_id": ""},
        "bark": {"url": ""},                         # e.g. https://api.day.app/<device-key>
    },
    "wide": {
        # Wide timelapses from the few cameras that sweep 360° panoramas: three 60° tiles
        # centred on the sun make a 180° view. The sweeps aren't kept in the site's history,
        # so they are captured live during every window.
        "enabled": True,
        "max_sites": 6,
        "tiles": 3,               # 60° each
        "poll_seconds": 45,       # sweeps come every few minutes
        "width": 3840,            # output width; height follows (~700 px for 180°)
        "share_width": 1920,
        "fps": 24,
        "hold": 0.3,              # seconds per sweep, crossfaded into the next
        "min_seconds": 8,         # stretch the hold so short windows still make a watchable clip
    },
    "storage": {
        # Finished videos go to Cloudflare R2 (S3-compatible) when bucket and endpoint are
        # set and R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY are in the environment.
        "bucket": "",
        "endpoint": "",            # https://<account id>.r2.cloudflarestorage.com
        # Where the website loads videos and posters from (the bucket's public domain),
        # e.g. "https://media.example.com/". Empty = this server's /media/.
        "public_url": "",
        # Keep a copy in data/videos after uploading.
        "keep_local": True,
    },
    "sweep": {
        # Full-day timelapses (白天): each evening every camera in bbox is sampled across
        # the day, the vision judge rates the day, and the best become videos.
        "enabled": False,
        "bbox": [36.75, -123.6, 39.0, -121.0],   # lat_min, lon_min, lat_max, lon_max (SF Bay Area)
        # Also every camera at least this high, anywhere: the mountains, where the snow
        # is (~180 cameras at 1,800 m). 0 = only the box.
        "high_elevation_m": 1800,
        "samples": 4,               # frames per camera, spread over the day, shown to the judge
        # Judge rating needed for a video. At 6, 86 sites passed on 2026-12-04 (mostly fog,
        # cloud seas and snow); at 7, 12. So 7 decides how many, and max_clips is only a cap.
        "min_drama": 7,
        "max_clips": 15,            # at most this many videos a day (~9 min each to make)
        "min_hours": 4,             # the camera's main view must cover this much of the day
        "after_sunset_minutes": 40, # start this long after local sunset
    },
    "judge": {
        # Vision-model check before a video or live alert: tells lit clouds (火烧云) from
        # a plain clear-sky glow. Needs ANTHROPIC_API_KEY; without it, or when a call
        # fails, the colour score alone decides.
        "enabled": True,
        "model": "claude-opus-5-5",
        "effort": "low",
        # Colour score (0-10) a window needs before the judge is asked about it...
        "gate_score": 3.0,
        # ...and the judge's rating (0-10) it needs for a video or a live alert.
        "min_drama": 6,
        # Rating a scanned camera needs to start recording (lower than min_drama, since
        # the show may still be building).
        "promote_drama": 4,
        # The all-day watch of followed cameras asks often, one 768 px frame at a time.
        "triage_model": "claude-opus-5-5",
        "triage_effort": "low",
    },
    "follow": {
        # Followed cameras (added on the website) are watched all day. A thumbnail is taken
        # every check_minutes (night_minutes after dark) and kept for the day strip; the
        # vision model is asked when the colour score reaches judge.gate_score, when the
        # view changed, or at least every ask_minutes in daylight.
        "check_minutes": 10,
        "night_minutes": 30,
        "ask_minutes": 60,
        # Recording starts when the model rates the view at least start_drama, and goes back
        # lead_minutes (the site keeps 30 min of 10-second frames, 12 h of 1-minute ones).
        "start_drama": 5,
        "lead_minutes": 20,
        # While recording it's asked every recheck_minutes; the episode ends after
        # calm_minutes below start_drama, or after max_hours.
        "recheck_minutes": 15,
        "calm_minutes": 20,
        "max_hours": 3,
        # A finished episode is kept when the final judge rates it at least keep_drama;
        # otherwise its frames are deleted. Sunrise/sunset windows use judge.min_drama.
        "keep_drama": 6,
        # Day strips (thumbnails of every check) are kept this many days.
        "keep_strip_days": 14,
    },
    "web": {
        # Admin login for following cameras and managing clips. The password comes from
        # ALERTCA_ADMIN_PASSWORD; without one the site is read-only.
        "session_days": 30,
    },
}

# Secrets can come from the environment so config.toml can be committed without them.
ENV_OVERRIDES = {
    "ALERTCA_DATA_DIR": ("general", "data_dir"),
    "ALERTCA_NTFY_URL": ("notify", "ntfy", "url"),
    "ALERTCA_TELEGRAM_BOT_TOKEN": ("notify", "telegram", "bot_token"),
    "ALERTCA_TELEGRAM_CHAT_ID": ("notify", "telegram", "chat_id"),
    "ALERTCA_BARK_URL": ("notify", "bark", "url"),
}


def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_dotenv(*dirs: Path) -> None:
    """Read KEY=VALUE lines from a .env file (first one found) into the environment,
    without overriding variables that are already set. Docker and systemd load .env
    themselves; this covers running `python -m alertca` directly."""
    for d in dirs:
        f = Path(d) / ".env"
        if not f.is_file():
            continue
        for line in f.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip().removeprefix("export ").strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            if k and k not in os.environ:
                os.environ[k] = v
        return


def load_config(path: str | os.PathLike | None = None) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULTS)
    base_dir = Path.cwd()
    if path is None and Path("config.toml").exists():
        path = "config.toml"
    if path is not None:
        p = Path(path).expanduser().resolve()
        with p.open("rb") as fh:
            cfg = _merge(cfg, tomllib.load(fh))
        base_dir = p.parent
    load_dotenv(Path.cwd(), base_dir)

    for env, keys in ENV_OVERRIDES.items():
        val = os.environ.get(env)
        if val:
            node = cfg
            for k in keys[:-1]:
                node = node[k]
            node[keys[-1]] = val

    data_dir = Path(cfg["general"]["data_dir"]).expanduser()
    if not data_dir.is_absolute():
        data_dir = base_dir / data_dir
    cfg["general"]["data_dir"] = str(data_dir)
    return cfg


def data_dir(cfg: dict) -> Path:
    return Path(cfg["general"]["data_dir"])
