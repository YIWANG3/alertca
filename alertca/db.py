"""SQLite store shared by the worker (writes recordings and clips) and the web server
(reads them, edits follows). One file, data/alertca.db, in WAL mode so both processes can
use it at once.

Tables:
  follows  cameras the admin follows: watched all day, recorded when the sky is worth it
  jobs     every recording: a followed camera's episode, a discovery camera, a sun window.
           planned -> recording -> rendering -> kept | discarded | failed
  clips    finished videos (the replays), one row per mp4
  checks   the all-day watch log of followed cameras: thumbnail, colour score, the
           vision model's rating when it was asked
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import data_dir

SCHEMA = [
    # version 1
    """
    CREATE TABLE follows (
        camera_id   TEXT PRIMARY KEY,
        name        TEXT NOT NULL,
        lat         REAL,
        lon         REAL,
        created_at  INTEGER NOT NULL,
        paused      INTEGER NOT NULL DEFAULT 0,
        sun_windows INTEGER NOT NULL DEFAULT 1,  -- always record sunrise/sunset windows
        all_day     INTEGER NOT NULL DEFAULT 1,  -- watch all day, record when it's worth it
        notify      INTEGER NOT NULL DEFAULT 1,
        note        TEXT
    );
    CREATE TABLE jobs (
        id          INTEGER PRIMARY KEY,
        camera_id   TEXT NOT NULL,
        camera_name TEXT,
        source      TEXT NOT NULL,          -- follow | discover | sweep | manual
        kind        TEXT NOT NULL,          -- sunrise | sunset | day | wide
        start_ts    INTEGER NOT NULL,
        end_ts      INTEGER,                -- NULL while an episode is still open
        status      TEXT NOT NULL,          -- planned | recording | rendering | kept | discarded | failed | cancelled
        reason      TEXT,
        dir         TEXT,
        frames      INTEGER NOT NULL DEFAULT 0,
        peak_score  REAL,
        judge       TEXT,                   -- JSON verdict
        clip_id     TEXT,
        created_at  INTEGER NOT NULL,
        updated_at  INTEGER NOT NULL
    );
    CREATE INDEX jobs_start ON jobs (start_ts);
    CREATE INDEX jobs_camera ON jobs (camera_id, start_ts);
    CREATE UNIQUE INDEX jobs_planned ON jobs (camera_id, kind, start_ts) WHERE source = 'follow';
    CREATE TABLE clips (
        id           TEXT PRIMARY KEY,      -- video file stem
        job_id       INTEGER,
        camera_id    TEXT,
        camera       TEXT NOT NULL,
        lat          REAL,
        lon          REAL,
        day          TEXT NOT NULL,
        kind         TEXT,                  -- sunrise | sunset | day
        source       TEXT NOT NULL,         -- follow | discover | manual
        format       TEXT NOT NULL DEFAULT 'normal',
        start        TEXT NOT NULL,
        end          TEXT NOT NULL,
        peak_time    TEXT NOT NULL,
        peak_score   REAL,
        category     TEXT,
        drama        INTEGER,
        caption      TEXT,
        judge        TEXT,
        duration_s   REAL,
        video        TEXT NOT NULL,
        share        TEXT,
        poster       TEXT,
        poster_small TEXT,
        view_deg     REAL,
        size         TEXT,
        extra        INTEGER NOT NULL DEFAULT 0,
        starred      INTEGER NOT NULL DEFAULT 0,
        hidden       INTEGER NOT NULL DEFAULT 0,
        created_at   INTEGER NOT NULL
    );
    CREATE INDEX clips_day ON clips (day, peak_time);
    CREATE INDEX clips_camera ON clips (camera_id, peak_time);
    CREATE TABLE checks (
        camera_id TEXT NOT NULL,
        ts        INTEGER NOT NULL,
        score     REAL,
        bright    REAL,
        sun_alt   REAL,
        drama     INTEGER,
        category  TEXT,
        caption   TEXT,
        thumb     TEXT,
        recording INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (camera_id, ts)
    );
    """,
    # version 2: the camera's county, for the replays' place filter
    """
    ALTER TABLE clips ADD COLUMN county TEXT;
    CREATE INDEX clips_county ON clips (county, day);
    """,
]


def db_path(cfg: dict) -> Path:
    return data_dir(cfg) / "alertca.db"


def connect(cfg: dict | Path) -> sqlite3.Connection:
    path = cfg if isinstance(cfg, Path) else db_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=15, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=15000")
    con.execute("PRAGMA foreign_keys=ON")
    _migrate(con)
    return con


def _migrate(con: sqlite3.Connection) -> None:
    version = con.execute("PRAGMA user_version").fetchone()[0]
    for i, script in enumerate(SCHEMA[version:], start=version + 1):
        try:
            con.executescript("BEGIN IMMEDIATE;" + script + f"PRAGMA user_version={i}; COMMIT;")
        except sqlite3.OperationalError:
            # the other process (worker / web) may have just run the same step
            if con.in_transaction:
                con.execute("ROLLBACK")
            if con.execute("PRAGMA user_version").fetchone()[0] < i:
                raise


@contextmanager
def tx(con: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


def rows(cur: sqlite3.Cursor) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


# ---------------------------------------------------------------------------- follows

FOLLOW_FLAGS = ("paused", "sun_windows", "all_day", "notify")


def list_follows(con: sqlite3.Connection) -> list[dict]:
    return rows(con.execute("SELECT * FROM follows ORDER BY created_at"))


def get_follow(con: sqlite3.Connection, camera_id: str) -> dict | None:
    r = con.execute("SELECT * FROM follows WHERE camera_id = ?", (camera_id,)).fetchone()
    return dict(r) if r else None


def upsert_follow(con: sqlite3.Connection, camera_id: str, name: str, lat: float | None,
                  lon: float | None, **flags) -> dict:
    now = int(time.time())
    vals = {k: int(bool(flags[k])) for k in FOLLOW_FLAGS if flags.get(k) is not None}
    note = flags.get("note")
    with tx(con):
        con.execute(
            "INSERT INTO follows (camera_id, name, lat, lon, created_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(camera_id) DO UPDATE SET name = excluded.name, lat = excluded.lat, "
            "lon = excluded.lon", (camera_id, name, lat, lon, now))
        for k, v in vals.items():
            con.execute(f"UPDATE follows SET {k} = ? WHERE camera_id = ?", (v, camera_id))
        if note is not None:
            con.execute("UPDATE follows SET note = ? WHERE camera_id = ?", (note, camera_id))
    return get_follow(con, camera_id)  # type: ignore[return-value]


def delete_follow(con: sqlite3.Connection, camera_id: str) -> bool:
    with tx(con):
        n = con.execute("DELETE FROM follows WHERE camera_id = ?", (camera_id,)).rowcount
        # Upcoming windows that were only planned for this follow go with it.
        con.execute("DELETE FROM jobs WHERE camera_id = ? AND source = 'follow' AND status = 'planned'",
                    (camera_id,))
    return n > 0


# ---------------------------------------------------------------------------- jobs

def add_job(con: sqlite3.Connection, *, camera_id: str, camera_name: str, source: str, kind: str,
            start_ts: float, end_ts: float | None, status: str, dir: str | None = None,
            reason: str | None = None) -> int:
    now = int(time.time())
    cur = con.execute(
        "INSERT INTO jobs (camera_id, camera_name, source, kind, start_ts, end_ts, status, dir, "
        "reason, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (camera_id, camera_name, source, kind, int(start_ts),
         None if end_ts is None else int(end_ts), status, dir, reason, now, now))
    return int(cur.lastrowid)


def plan_job(con: sqlite3.Connection, **kw) -> None:
    """A followed camera's upcoming sunrise/sunset window (idempotent)."""
    try:
        add_job(con, status="planned", **kw)
    except sqlite3.IntegrityError:
        pass


def update_job(con: sqlite3.Connection, job_id: int, **fields) -> None:
    if not fields:
        return
    if "judge" in fields and isinstance(fields["judge"], dict):
        fields["judge"] = json.dumps(fields["judge"], ensure_ascii=False)
    fields["updated_at"] = int(time.time())
    cols = ", ".join(f"{k} = ?" for k in fields)
    con.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job_id))


def get_job(con: sqlite3.Connection, job_id: int) -> dict | None:
    r = con.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(r) if r else None


def open_jobs(con: sqlite3.Connection, camera_id: str, source: str = "follow") -> list[dict]:
    return rows(con.execute(
        "SELECT * FROM jobs WHERE camera_id = ? AND source = ? AND status = 'recording' "
        "ORDER BY start_ts", (camera_id, source)))


def list_jobs(con: sqlite3.Connection, since: float, until: float | None = None,
              camera_id: str | None = None, limit: int = 300) -> list[dict]:
    q = "SELECT * FROM jobs WHERE COALESCE(end_ts, start_ts + 86400) >= ?"
    args: list = [int(since)]
    if until is not None:
        q += " AND start_ts <= ?"
        args.append(int(until))
    if camera_id:
        q += " AND camera_id = ?"
        args.append(camera_id)
    q += " ORDER BY start_ts DESC LIMIT ?"
    args.append(limit)
    out = rows(con.execute(q, args))
    for j in out:
        j["judge"] = json.loads(j["judge"]) if j.get("judge") else None
    return out


# ---------------------------------------------------------------------------- clips

CLIP_COLS = ("id", "job_id", "camera_id", "camera", "county", "lat", "lon", "day", "kind", "source", "format",
             "start", "end", "peak_time", "peak_score", "category", "drama", "caption", "judge",
             "duration_s", "video", "share", "poster", "poster_small", "view_deg", "size", "extra",
             "created_at")


def save_clip(con: sqlite3.Connection, clip: dict) -> None:
    c = {k: clip.get(k) for k in CLIP_COLS}
    j = clip.get("judge")
    if isinstance(j, dict):
        c["category"], c["drama"], c["caption"] = j.get("category"), j.get("drama"), j.get("caption")
        c["judge"] = json.dumps(j, ensure_ascii=False)
    if isinstance(c.get("size"), (list, tuple)):
        c["size"] = json.dumps(c["size"])
    c["extra"] = int(bool(c.get("extra")))
    c["created_at"] = c.get("created_at") or int(time.time())
    cols = ", ".join(CLIP_COLS)
    marks = ", ".join("?" for _ in CLIP_COLS)
    # Re-rendering the same video keeps the admin's star/hide flags.
    updates = ", ".join(f"{k} = excluded.{k}" for k in CLIP_COLS if k not in ("id", "created_at"))
    con.execute(f"INSERT INTO clips ({cols}) VALUES ({marks}) ON CONFLICT(id) DO UPDATE SET {updates}",
                [c[k] for k in CLIP_COLS])


def _clip_out(r: dict) -> dict:
    r["judge"] = json.loads(r["judge"]) if r.get("judge") else None
    r["size"] = json.loads(r["size"]) if r.get("size") else None
    for k in ("extra", "starred", "hidden"):
        r[k] = bool(r.get(k))
    return r


CLIP_FILTERS = ("source", "camera", "day", "kind", "format", "county", "category", "q", "since",
                "until", "starred", "include_hidden", "before", "bbox")


def _clip_where(*, source: str | None = None, camera: str | None = None, day: str | None = None,
                kind: str | None = None, format: str | None = None, county: str | None = None,
                category: str | None = None, q: str | None = None, since: str | None = None,
                until: str | None = None, starred: bool = False, include_hidden: bool = False,
                before: str | None = None,
                bbox: tuple[float, float, float, float] | None = None) -> tuple[str, list]:
    """WHERE clause for the replay filters. since / until are days (YYYY-MM-DD, inclusive),
    q matches the camera's name or id, bbox is (west, south, east, north)."""
    where, args = ["1 = 1"], []
    for col, val in (("source", source), ("camera_id", camera), ("day", day), ("kind", kind),
                     ("format", format), ("county", county), ("category", category)):
        if val:
            where.append(f"{col} = ?")
            args.append(val)
    if q:
        where.append("(camera LIKE ? OR camera_id LIKE ?)")
        args += [f"%{q}%", f"%{q}%"]
    if since:
        where.append("day >= ?")
        args.append(since)
    if until:
        where.append("day <= ?")
        args.append(until)
    if starred:
        where.append("starred = 1")
    if not include_hidden:
        where.append("hidden = 0")
    if before:
        where.append("peak_time < ?")
        args.append(before)
    if bbox:
        w, so, e, n = bbox
        where.append("lon BETWEEN ? AND ? AND lat BETWEEN ? AND ?")
        args += [w, e, so, n]
    return " AND ".join(where), args


def list_clips(con: sqlite3.Connection, *, limit: int = 60, offset: int = 0, sort: str = "new",
               camera_id: str | None = None, **filters) -> list[dict]:
    where, args = _clip_where(camera=camera_id or filters.pop("camera", None), **filters)
    order = "day ASC, start ASC" if sort == "old" else "day DESC, start DESC"
    rs = con.execute(f"SELECT * FROM clips WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
                     [*args, limit, max(0, offset)])
    return [_clip_out(r) for r in rows(rs)]


def count_clips(con: sqlite3.Connection, **filters) -> int:
    where, args = _clip_where(**filters)
    return con.execute(f"SELECT COUNT(*) FROM clips WHERE {where}", args).fetchone()[0]


def clip_cameras(con: sqlite3.Connection, **filters) -> list[dict]:
    """One row per camera that has replays under the filters: where it is and how many."""
    where, args = _clip_where(**filters)
    return rows(con.execute(
        f"SELECT camera_id, MAX(camera) AS camera, AVG(lat) AS lat, AVG(lon) AS lon, "
        f"MAX(county) AS county, COUNT(*) AS n, MAX(day) AS last_day FROM clips "
        f"WHERE {where} AND camera_id IS NOT NULL GROUP BY camera_id ORDER BY n DESC", args))


GROUP_KEYS = {"day": "day", "county": "COALESCE(county, '')", "camera": "camera_id"}


def clip_groups(con: sqlite3.Connection, *, by: str = "day", per: int = 12, limit: int = 6,
                offset: int = 0, sort: str = "new", **filters) -> dict:
    """Replays grouped by day, county or camera, a page of groups at a time. Each group has
    its count, first and last day, and its first `per` replays. Newest first (sort=old: oldest
    first), for the groups and for the replays in each."""
    key = GROUP_KEYS[by]
    where, args = _clip_where(**filters)
    if by == "camera":
        where += " AND camera_id IS NOT NULL"
    old = sort == "old"
    gorder = ("k ASC" if old else "k DESC") if by == "day" else ("first ASC" if old else "last DESC")
    inner = "day ASC, start ASC" if old else "day DESC, start DESC"
    total = con.execute(f"SELECT COUNT(DISTINCT {key}) FROM clips WHERE {where}", args).fetchone()[0]
    groups = rows(con.execute(
        f"SELECT {key} AS k, COUNT(*) AS n, MIN(day) AS first_day, MAX(day) AS last_day, "
        f"COUNT(DISTINCT camera_id) AS cameras, MAX(camera) AS camera, MAX(county) AS county, "
        f"MIN(start) AS first, MAX(start) AS last FROM clips WHERE {where} "
        f"GROUP BY k ORDER BY {gorder} LIMIT ? OFFSET ?", [*args, limit, max(0, offset)]))
    if groups:
        keys = [g["k"] for g in groups]
        marks = ", ".join("?" for _ in keys)
        items = rows(con.execute(
            f"SELECT * FROM (SELECT *, {key} AS k_, ROW_NUMBER() OVER "
            f"(PARTITION BY {key} ORDER BY {inner}) AS rn_ FROM clips "
            f"WHERE {where} AND {key} IN ({marks})) WHERE rn_ <= ? ORDER BY rn_",
            [*args, *keys, per]))
        by_k: dict = {}
        for r in items:
            k = r.pop("k_")
            r.pop("rn_")
            by_k.setdefault(k, []).append(_clip_out(r))
        for g in groups:
            g["items"] = by_k.get(g["k"], [])
            g.pop("first")
            g.pop("last")
    return {"total": total, "groups": groups}


def clip_facets(con: sqlite3.Connection, include_hidden: bool = False) -> dict:
    """What the replay filters can offer: counts per county, source, kind and format."""
    hid = "" if include_hidden else "WHERE hidden = 0"
    out = {}
    for col in ("county", "source", "kind", "format"):
        out[col] = rows(con.execute(
            f"SELECT {col} AS value, COUNT(*) AS n FROM clips {hid} GROUP BY {col} ORDER BY n DESC"))
    r = con.execute(f"SELECT MIN(day), MAX(day), COUNT(*), SUM(starred) FROM clips {hid}").fetchone()
    out.update(first_day=r[0], last_day=r[1], total=r[2], starred=r[3] or 0)
    return out


def get_clip(con: sqlite3.Connection, clip_id: str) -> dict | None:
    r = con.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
    return _clip_out(dict(r)) if r else None


def clip_days(con: sqlite3.Connection, limit: int = 120) -> list[dict]:
    return rows(con.execute(
        "SELECT day, COUNT(*) AS n, MAX(drama) AS best FROM clips WHERE hidden = 0 "
        "GROUP BY day ORDER BY day DESC LIMIT ?", (limit,)))


# ---------------------------------------------------------------------------- checks

def add_check(con: sqlite3.Connection, camera_id: str, ts: int, **vals) -> None:
    cols = ["camera_id", "ts", *vals]
    con.execute(f"INSERT OR REPLACE INTO checks ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                (camera_id, ts, *vals.values()))


def list_checks(con: sqlite3.Connection, camera_id: str, since: float, until: float) -> list[dict]:
    return rows(con.execute(
        "SELECT * FROM checks WHERE camera_id = ? AND ts BETWEEN ? AND ? ORDER BY ts",
        (camera_id, int(since), int(until))))


def prune_checks(con: sqlite3.Connection, before: float) -> int:
    return con.execute("DELETE FROM checks WHERE ts < ?", (int(before),)).rowcount
