"""The website's backend: a small JSON API over the database, plus the static site, the
videos and the day-strip thumbnails.

Reading is public. Following cameras and managing clips needs the admin password
(ALERTCA_ADMIN_PASSWORD); a successful login sets a signed, HttpOnly session cookie.
Without a password set the site is read-only.

  GET    /api/me                 {admin, login}
  POST   /api/login              {password}
  POST   /api/logout
  GET    /api/live               what the worker is doing now (live.json)
  GET    /api/follows            followed cameras with their status, next window, last clip
  PUT    /api/follows/{id}       follow / change flags             (admin)
  DELETE /api/follows/{id}       unfollow                          (admin)
  GET    /api/jobs               recordings: planned, running, kept, discarded
  GET    /api/clips              replays (filters: source, camera, day, kind, category, starred, before)
  GET    /api/clips/groups       replays grouped by day, county or camera (by, per, limit, offset)
  GET    /api/clips/{id}
  PATCH  /api/clips/{id}         {starred, hidden}                 (admin)
  DELETE /api/clips/{id}         delete the video files            (admin)
  GET    /api/days               days with clips
  GET    /api/checks             a followed camera's day strip (camera, day)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import api, db, storage
from .config import data_dir
from .site import WEB_DIR, import_sidecars, media_dir

log = logging.getLogger(__name__)

COOKIE = "alertca_admin"


class FollowIn(BaseModel):
    paused: bool | None = None
    sun_windows: bool | None = None
    all_day: bool | None = None
    notify: bool | None = None
    note: str | None = None


class ClipPatch(BaseModel):
    starred: bool | None = None
    hidden: bool | None = None


class LoginIn(BaseModel):
    password: str


def _secret(cfg: dict) -> bytes:
    env = os.environ.get("ALERTCA_SECRET", "").strip()
    if env:
        return env.encode()
    f = data_dir(cfg) / ".secret"
    if not f.exists():
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(secrets.token_hex(32))
        f.chmod(0o600)
    return f.read_text().strip().encode()


def create_app(cfg: dict) -> FastAPI:
    app = FastAPI(title="AlertCA", docs_url=None, redoc_url=None, openapi_url=None)
    tz = ZoneInfo(cfg["general"]["timezone"])
    mdir = media_dir(cfg)
    strip_dir = data_dir(cfg) / "strip"
    mdir.mkdir(parents=True, exist_ok=True)
    strip_dir.mkdir(parents=True, exist_ok=True)
    secret = _secret(cfg)
    failures: list[float] = []
    cams_cache: dict = {"at": 0.0, "by_id": {}}

    def password() -> str:
        return os.environ.get("ALERTCA_ADMIN_PASSWORD", "")

    def _sig(exp: int) -> str:
        pw = hashlib.sha256(password().encode()).hexdigest()
        return hmac.new(secret, f"{exp}|{pw}".encode(), hashlib.sha256).hexdigest()

    def is_admin(request: Request) -> bool:
        tok = request.cookies.get(COOKIE, "")
        if not password() or "." not in tok:
            return False
        exp, sig = tok.split(".", 1)
        return exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig, _sig(int(exp)))

    def admin(request: Request) -> None:
        if not is_admin(request):
            raise HTTPException(401, "需要登录")

    def con():
        c = db.connect(cfg)
        try:
            yield c
        finally:
            c.close()

    def live() -> dict:
        try:
            return json.loads((mdir / "live.json").read_text())
        except (OSError, ValueError):
            return {"state": "idle", "cameras": [], "follows": []}

    def camera(cam_id: str) -> api.Camera:
        if time.time() - cams_cache["at"] > 600 or cam_id not in cams_cache["by_id"]:
            try:
                cams_cache["by_id"] = {c.id: c for c in api.list_cameras()}
                cams_cache["at"] = time.time()
            except Exception as e:
                raise HTTPException(502, f"ALERTCalifornia 摄像头列表获取失败：{e}")
        cam = cams_cache["by_id"].get(cam_id)
        if cam is None:
            raise HTTPException(404, "没有这台摄像头")
        return cam

    def local_midnight(day: str | None = None) -> float:
        d = datetime.strptime(day, "%Y-%m-%d").date() if day else datetime.now(tz).date()
        return datetime(d.year, d.month, d.day, tzinfo=tz).timestamp()

    # ------------------------------------------------------------------ auth

    @app.get("/api/me")
    def me(request: Request):
        return {"admin": is_admin(request), "login": bool(password())}

    @app.post("/api/login")
    def login(body: LoginIn, request: Request, response: Response):
        now = time.time()
        failures[:] = [t for t in failures if now - t < 600]
        if len(failures) >= 8:
            raise HTTPException(429, "尝试太多次，请 10 分钟后再试")
        if not password():
            raise HTTPException(403, "服务器没有设置管理员密码（ALERTCA_ADMIN_PASSWORD）")
        if not hmac.compare_digest(body.password.encode(), password().encode()):
            failures.append(now)
            raise HTTPException(401, "密码不对")
        days = cfg["web"]["session_days"]
        exp = int(now + days * 86400)
        https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        response.set_cookie(COOKIE, f"{exp}.{_sig(exp)}", max_age=days * 86400, httponly=True,
                            samesite="strict", secure=https, path="/")
        return {"admin": True}

    @app.post("/api/logout")
    def logout(response: Response):
        response.delete_cookie(COOKIE, path="/")
        return {"admin": False}

    # ------------------------------------------------------------------ live + follows

    @app.get("/api/live")
    def get_live():
        return live()

    @app.get("/api/follows")
    def follows(c=Depends(con)):
        status = {f["id"]: f for f in live().get("follows", [])}
        midnight = local_midnight()
        now = time.time()
        out = []
        for f in db.list_follows(c):
            cid = f["camera_id"]
            for k in db.FOLLOW_FLAGS:
                f[k] = bool(f[k])
            f["status"] = status.get(cid)
            clips = db.list_clips(c, camera_id=cid, limit=1)
            f["last_clip"] = clips[0] if clips else None
            nxt = c.execute("SELECT kind, start_ts, end_ts FROM jobs WHERE camera_id = ? AND status = 'planned' "
                            "AND end_ts > ? ORDER BY start_ts LIMIT 1", (cid, int(now))).fetchone()
            f["next_window"] = dict(nxt) if nxt else None
            f["today"] = {r["status"]: r["n"] for r in c.execute(
                "SELECT status, COUNT(*) AS n FROM jobs WHERE camera_id = ? AND source = 'follow' "
                "AND start_ts >= ? AND status != 'planned' GROUP BY status", (cid, int(midnight)))}
            out.append(f)
        return out

    @app.put("/api/follows/{camera_id}", dependencies=[Depends(admin)])
    def put_follow(camera_id: str, body: FollowIn, c=Depends(con)):
        existing = db.get_follow(c, camera_id)
        if existing:
            name, lat, lon = existing["name"], existing["lat"], existing["lon"]
        else:
            cam = camera(camera_id)
            name, lat, lon = cam.name, cam.lat, cam.lon
        f = db.upsert_follow(c, camera_id, name, lat, lon, **body.model_dump())
        for k in db.FOLLOW_FLAGS:
            f[k] = bool(f[k])
        return f

    @app.delete("/api/follows/{camera_id}", dependencies=[Depends(admin)])
    def del_follow(camera_id: str, c=Depends(con)):
        if not db.delete_follow(c, camera_id):
            raise HTTPException(404, "没有关注这台摄像头")
        return {"ok": True}

    # ------------------------------------------------------------------ jobs + checks

    @app.get("/api/jobs")
    def jobs(days: float = 2, camera: str | None = None, c=Depends(con)):
        now = time.time()
        return db.list_jobs(c, now - min(days, 60) * 86400, now + 2 * 86400, camera_id=camera)

    @app.get("/api/checks")
    def checks(camera: str, day: str | None = None, c=Depends(con)):
        start = local_midnight(day)
        return db.list_checks(c, camera, start, start + 86400)

    # ------------------------------------------------------------------ clips

    def clip_filters(request: Request, source: str | None = None, camera: str | None = None,
                     day: str | None = None, kind: str | None = None, format: str | None = None,
                     county: str | None = None, category: str | None = None, q: str | None = None,
                     since: str | None = None, until: str | None = None, starred: bool = False,
                     hidden: bool = False, before: str | None = None, bbox: str | None = None) -> dict:
        """The replay filters shared by the list, the per-camera map and the count."""
        box = None
        if bbox:
            try:
                box = tuple(float(x) for x in bbox.split(","))
                if len(box) != 4:
                    raise ValueError
            except ValueError:
                raise HTTPException(400, "bbox 应为 west,south,east,north")
        return dict(source=source, camera=camera, day=day, kind=kind, format=format,
                    county=county, category=category, q=(q or "").strip() or None, since=since,
                    until=until, starred=starred, include_hidden=hidden and is_admin(request),
                    before=before, bbox=box)

    @app.get("/api/clips")
    def clips(response: Response, f: dict = Depends(clip_filters), limit: int = 60,
              offset: int = 0, sort: str = "new", c=Depends(con)):
        """Replays, newest first (sort=old: oldest first). X-Total-Count has the number of
        replays matching the filters, for paging with offset."""
        response.headers["X-Total-Count"] = str(db.count_clips(c, **f))
        return db.list_clips(c, limit=max(1, min(limit, 300)), offset=max(0, offset),
                             sort=sort, **f)

    @app.get("/api/clips/cameras")
    def clip_cameras(f: dict = Depends(clip_filters), c=Depends(con)):
        """Cameras with replays under the filters (for the replays map)."""
        return db.clip_cameras(c, **f)

    @app.get("/api/clips/groups")
    def clip_groups(f: dict = Depends(clip_filters), by: str = "day", per: int = 12,
                    limit: int = 6, offset: int = 0, sort: str = "new", c=Depends(con)):
        """Replays grouped by day, county or camera (the replays page's date and place views):
        a page of groups, each with its count and its first `per` replays."""
        if by not in db.GROUP_KEYS:
            raise HTTPException(400, "by 只能是 day、county 或 camera")
        return db.clip_groups(c, by=by, per=max(1, min(per, 100)), limit=max(1, min(limit, 50)),
                              offset=max(0, offset), sort=sort, **f)

    @app.get("/api/clips/facets")
    def clip_facets(request: Request, c=Depends(con)):
        """Counts per county, source, kind and format, for the filter menus."""
        return db.clip_facets(c, include_hidden=is_admin(request))

    @app.get("/api/clips/{clip_id}")
    def clip(clip_id: str, c=Depends(con)):
        r = db.get_clip(c, clip_id)
        if r is None:
            raise HTTPException(404, "没有这段回放")
        return r

    @app.patch("/api/clips/{clip_id}", dependencies=[Depends(admin)])
    def patch_clip(clip_id: str, body: ClipPatch, c=Depends(con)):
        if db.get_clip(c, clip_id) is None:
            raise HTTPException(404, "没有这段回放")
        for k, v in body.model_dump().items():
            if v is not None:
                c.execute(f"UPDATE clips SET {k} = ? WHERE id = ?", (int(v), clip_id))
        return db.get_clip(c, clip_id)

    @app.delete("/api/clips/{clip_id}", dependencies=[Depends(admin)])
    def delete_clip(clip_id: str, c=Depends(con)):
        r = db.get_clip(c, clip_id)
        if r is None:
            raise HTTPException(404, "没有这段回放")
        names = {r["video"], r.get("share"), r.get("poster"), r.get("poster_small"), f"{clip_id}.json"}
        names = sorted({Path(n).name for n in names if n} - {""})
        for n in names:
            (mdir / n).unlink(missing_ok=True)
        storage.remove(cfg, names)
        c.execute("DELETE FROM clips WHERE id = ?", (clip_id,))
        c.execute("UPDATE jobs SET clip_id = NULL, status = 'discarded', reason = '已手动删除' "
                  "WHERE clip_id = ?", (clip_id,))
        return {"ok": True}

    @app.get("/api/days")
    def days(c=Depends(con)):
        return db.clip_days(c)

    # ------------------------------------------------------------------ static

    @app.get("/config.js")
    def config_js():
        body = (WEB_DIR / "config.js").read_text()
        key = os.environ.get("ALERTCA_GOOGLE_MAPS_KEY", "").strip()
        if key:
            body += f"\nwindow.SKY_CONFIG.googleMapsKey = {json.dumps(key)};\n"
        media = (cfg["storage"].get("public_url") or "").strip()
        if media:
            body += f"\nwindow.SKY_CONFIG.media = {json.dumps(media)};\n"
        return Response(body, media_type="text/javascript; charset=utf-8",
                        headers={"Cache-Control": "no-cache"})

    @app.middleware("http")
    async def cache_headers(request: Request, call_next):
        resp = await call_next(request)
        p = request.url.path
        if p.startswith("/api/") or p.endswith((".json", ".html", ".js", ".css")) or p == "/":
            resp.headers.setdefault("Cache-Control", "no-cache")
        elif p.startswith(("/media/", "/strip/")):
            resp.headers.setdefault("Cache-Control", "public, max-age=86400")
        return resp

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    app.mount("/media", StaticFiles(directory=mdir), name="media")
    app.mount("/strip", StaticFiles(directory=strip_dir), name="strip")
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app


def serve(cfg: dict, host: str = "127.0.0.1", port: int = 8080) -> None:
    import uvicorn
    n = import_sidecars(cfg)
    log.info("%d clips in the database; site on http://%s:%d", n, host, port)
    if not os.environ.get("ALERTCA_ADMIN_PASSWORD"):
        log.warning("ALERTCA_ADMIN_PASSWORD is not set: the site is read-only")
    uvicorn.run(create_app(cfg), host=host, port=port, log_level="warning",
                proxy_headers=True, forwarded_allow_ips="*")
