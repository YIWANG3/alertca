"""Finished videos in Cloudflare R2 (S3-compatible), so the server's disk only ever holds
frames that are still being worked on.

A clip is published by uploading its files under their own names (the video, the 1280 px
share copy, the poster and its 640 px copy, the sidecar), then marking the sidecar
`"stored": "r2"`. The site loads media from storage.public_url, so a clip's record stays
the same wherever its files live. With keep_local off the local copies are deleted once
uploaded; the small sidecar stays, so the database can be rebuilt from the media folder.

Needs R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY in the environment (an R2 API token's S3
credentials) and storage.bucket / storage.endpoint in the config. Without them nothing is
uploaded and the videos stay in data/videos as before.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from .site import _atomic_write, _small_poster, media_dir

log = logging.getLogger(__name__)

TYPES = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".json": "application/json"}
CACHE = "public, max-age=86400"


class Store:
    def __init__(self, cfg: dict):
        s = cfg["storage"]
        self.bucket = s.get("bucket") or ""
        self.endpoint = s.get("endpoint") or ""
        self.keep_local = bool(s.get("keep_local", True))
        self._key = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
        self._secret = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
        self.enabled = bool(self.bucket and self.endpoint and self._key and self._secret)
        self._client = None

    def describe(self) -> str:
        if self.enabled:
            return f"R2 bucket {self.bucket}" + ("" if self.keep_local else " (local copies deleted)")
        if self.bucket:
            return "off (R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY not set)"
        return "local only"

    def client(self):
        if self._client is None:
            import boto3
            from botocore.config import Config
            self._client = boto3.client(
                "s3", endpoint_url=self.endpoint, region_name="auto",
                aws_access_key_id=self._key, aws_secret_access_key=self._secret,
                config=Config(retries={"max_attempts": 5, "mode": "standard"},
                              s3={"addressing_style": "path"}))
        return self._client

    def put(self, path: Path, key: str | None = None) -> None:
        self.client().upload_file(
            str(path), self.bucket, key or path.name,
            ExtraArgs={"ContentType": TYPES.get(path.suffix, "application/octet-stream"),
                       "CacheControl": CACHE})


def _files(mdir: Path, info: dict) -> list[str]:
    names = [Path(info["video"]).name, Path(info["poster"]).name]
    if info.get("share"):
        names.append(Path(info["share"]).name)
    small = _small_poster(mdir / Path(info["poster"]).name)
    if small is not None:
        names.append(small.name)
    return names


def publish(cfg: dict, stem: str, store: Store | None = None) -> bool:
    """Upload one clip (by video stem) and mark its sidecar stored. True when the clip is
    in R2 now (or already was); False when storage is off or a file is missing."""
    store = store or Store(cfg)
    if not store.enabled:
        return False
    mdir = media_dir(cfg)
    side = mdir / f"{stem}.json"
    info = json.loads(side.read_text())
    if info.get("stored") == "r2":
        return True
    names = _files(mdir, info)
    missing = [n for n in names if not (mdir / n).exists()]
    if Path(info["video"]).name in missing or Path(info["poster"]).name in missing:
        log.warning("%s: can't upload, missing %s", stem, ", ".join(missing))
        return False
    names = [n for n in names if n not in missing]
    for n in names:
        store.put(mdir / n)
    info["stored"] = "r2"
    small = [n for n in names if n.endswith("_640.jpg")]
    info["poster_small"] = small[0] if small else None
    _atomic_write(side, json.dumps(info, indent=2, ensure_ascii=False))
    store.put(side)
    if not store.keep_local:
        for n in names:
            (mdir / n).unlink(missing_ok=True)
    log.info("%s: uploaded %d files to %s", stem, len(names) + 1, store.bucket)
    return True


def _drop_local(mdir: Path, info: dict) -> int:
    """Delete the local copies of a clip that is already in R2 (keep_local off). The sidecar
    stays. Returns how many files were deleted."""
    names = [Path(info["video"]).name, Path(info["poster"]).name]
    if info.get("share"):
        names.append(Path(info["share"]).name)
    if info.get("poster_small"):
        names.append(info["poster_small"])
    n = 0
    for name in names:
        p = mdir / name
        if p.exists():
            p.unlink()
            n += 1
    return n


def sync(cfg: dict) -> int:
    """Upload every clip in the media folder that is not in R2 yet: uploads that failed,
    and clips made before R2 was set up. With keep_local off, also delete the local copies
    left behind by clips already in R2. Returns how many clips were uploaded."""
    store = Store(cfg)
    if not store.enabled:
        return 0
    mdir = media_dir(cfg)
    n = dropped = 0
    for side in sorted(mdir.glob("*.json")):
        if side.name in ("index.json", "live.json"):
            continue
        try:
            info = json.loads(side.read_text())
        except (OSError, ValueError):
            continue
        if "video" not in info:
            continue
        if info.get("stored") == "r2":
            if not store.keep_local:
                dropped += _drop_local(mdir, info)
            continue
        try:
            if publish(cfg, side.stem, store):
                n += 1
        except Exception as e:
            log.warning("%s: upload failed (%s), will retry", side.stem, e)
    if dropped:
        log.info("deleted %d local copies of clips already in %s", dropped, store.bucket)
    return n


def remove(cfg: dict, names: list[str]) -> None:
    """Delete a clip's files from R2 (when a clip is deleted on the site). Does nothing when
    storage is off; a failure is logged and leaves the objects behind."""
    store = Store(cfg)
    if not store.enabled or not names:
        return
    try:
        store.client().delete_objects(
            Bucket=store.bucket, Delete={"Objects": [{"Key": n} for n in names], "Quiet": True})
    except Exception as e:
        log.warning("could not delete %s from %s: %s", ", ".join(names), store.bucket, e)
