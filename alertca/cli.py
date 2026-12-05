"""Command line: python -m alertca <command> --help"""

from __future__ import annotations

import argparse
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import api
from .cameras import Pick, select_cameras
from .config import data_dir, load_config
from .judge import Judge, context_line
from .notify import Notifier
from .recorder import CamRecorder
from .render import render_dir
from .session import backfill, report, run_forever, upcoming_sessions
from . import db
from .site import build_index, import_sidecars
from .sun import solar_position, sun_event
from .wide import WideRecorder, render_wide, ring_repeats, sweeping


def _local(cfg, dt: datetime) -> str:
    return dt.astimezone(ZoneInfo(cfg["general"]["timezone"])).strftime("%m-%d %H:%M")


def _today(cfg) -> date:
    return datetime.now(ZoneInfo(cfg["general"]["timezone"])).date()


def cmd_schedule(cfg, args):
    cams = api.list_cameras()
    pinned = bool(cfg["cameras"]["ids"])
    for s in upcoming_sessions(cfg, days=args.days):
        picks = select_cameras(cams, s.day, s.kind, cfg, limit=None if pinned else cfg["cameras"]["scan_max"])
        print(f"{s.key}: event {_local(cfg, s.event)}, session {_local(cfg, s.start)} → {_local(cfg, s.end)}"
              f"  [{'record' if pinned else 'scan'} {len(picks)} cameras]")
        for p in picks[:args.show]:
            print(f"    {p.cam.id:32s} {p.cam.name:28s} {p.cam.elev_m:5.0f} m  "
                  f"faces {p.cam.az:5.1f}°, sun {p.sun_az:5.1f}°  window {_local(cfg, p.start)}–{_local(cfg, p.end)[6:]}")
        if not picks:
            print("    (no camera faces the sun)")


def cmd_cameras(cfg, args):
    day = date.fromisoformat(args.date) if args.date else _today(cfg)
    cams = api.list_cameras()
    picks = select_cameras(cams, day, args.event, cfg)
    print(f"{len(cams)} cameras; {len(picks)} picked for {day} {args.event}")
    for p in picks:
        print(json.dumps({"id": p.cam.id, "name": p.cam.name, "region": p.cam.region,
                          "elev_m": p.cam.elev_m, "az": p.cam.az, "fov": p.cam.fov, "tilt": p.cam.tilt,
                          "sun_az": round(p.sun_az, 1), "offset_deg": round(p.offset_deg, 1),
                          "window": [_local(cfg, p.start), _local(cfg, p.end)]}, ensure_ascii=False))


def _manual_pick(cam: api.Camera, kind: str, start: datetime, end: datetime) -> Pick:
    sun_az, _ = solar_position(start, cam.lat, cam.lon)
    return Pick(cam, kind, start, start, end, sun_az, 0.0)


def cmd_record(cfg, args):
    """Record one camera right now (plus whatever recent history is still online)."""
    cams = {c.id: c for c in api.list_cameras()}
    cam = cams[args.camera]
    now = datetime.now(timezone.utc)
    start = now - timedelta(minutes=args.back)
    end = now + timedelta(minutes=args.minutes)
    out = data_dir(cfg) / "archive" / f"manual_{now:%Y%m%dT%H%M}" / cam.id
    rec = CamRecorder(_manual_pick(cam, "manual", start, end), out, cfg)
    notifier = Notifier(cfg)
    judge = Judge(cfg)
    alerted: list[float] = []
    print(f"recording {cam.name} into {out} until {_local(cfg, end)}")
    with ThreadPoolExecutor(cfg["record"]["workers"]) as pool:
        while not rec.finished(time.time()):
            rec.poll(pool)
            rec.maybe_alert(notifier, alerted, judge)
            time.sleep(max(5, min(args.poll, rec.end_ts + 31 - time.time())))
    print(f"{len(rec.scores)} frames in {out}")
    if args.render:
        _print(render_dir(out, data_dir(cfg) / "videos" / f"{out.parent.name}_{cam.id}.mp4", cfg, full=True))


def cmd_backfill(cfg, args):
    """Rebuild a sunrise/sunset that already happened (within the ~12 h the site keeps)."""
    day = date.fromisoformat(args.date) if args.date else _today(cfg)
    results = backfill(cfg, day, args.event, camera_ids=args.camera, top=args.top,
                       full=args.full, wide=not args.no_wide, judge=Judge(cfg))
    for r in results:
        _print(r)
    if not results:
        print("nothing rendered" + ("" if args.full else
              " (nothing reached the threshold; --full renders the whole window anyway)"))
    if args.notify:
        report(args.event, day, results, Notifier(cfg))


def cmd_render(cfg, args):
    d = Path(args.dir)
    out = Path(args.out) if args.out else data_dir(cfg) / "videos" / f"{d.parent.name}_{d.name}.mp4"
    _print(render_dir(d, out, cfg, cam_name=args.name, full=args.full, judge=Judge(cfg)))
    build_index(cfg)


def cmd_notify_test(cfg, args):
    n = Notifier(cfg)
    print("channels:", ", ".join(n.channels()) or "none configured")
    n.send("AlertCA 测试", "通知通道工作正常。",
           image=Path(args.image) if args.image else None,
           video=Path(args.video) if args.video else None)


def cmd_judge(cfg, args):
    """Ask the vision judge about some frames (checks the API key, helps calibrate)."""
    judge = Judge(cfg)
    if not judge.enabled:
        print("judge is off (judge.enabled = false, or the anthropic package is missing)")
        return
    paths = [Path(p) for p in args.images]
    ctx = context_line(args.name or paths[0].parent.name, args.time or "unknown")
    v = judge.judge(paths, ctx)
    if v is None:
        print("no verdict (see the log above)")
        return
    ok = "yes" if v.drama >= judge.min_drama else "no"
    print(json.dumps({**v.to_dict(), "passes": ok, "min_drama": judge.min_drama},
                     indent=2, ensure_ascii=False))


def cmd_record_wide(cfg, args):
    """Capture panorama sweeps from one camera now and make a wide timelapse toward a
    bearing (the sun at sunset/sunrise, or degrees)."""
    cams = {c.id: c for c in api.list_cameras()}
    cam = cams[args.camera]
    if not sweeping(cam.id):
        print(f"{cam.id} isn't sweeping panoramas right now")
        return
    if ring_repeats(cam.id):
        print(f"{cam.id} stops at fewer than six headings, so its tiles have gaps between them; "
              "the video will show the one tile facing the bearing")
    now = datetime.now(timezone.utc)
    end = now + timedelta(minutes=args.minutes)
    if args.toward in ("sunrise", "sunset"):
        ev = sun_event(_today(cfg), cam.lat, cam.lon, cfg["general"]["timezone"], args.toward)
        az = solar_position(ev, cam.lat, cam.lon)[0]
    else:
        az = float(args.toward)
    out = data_dir(cfg) / "archive" / f"manual_{now:%Y%m%dT%H%M}" / "wide" / cam.id
    rec = WideRecorder(cam, "manual", now, now, end, az, out, cfg)
    print(f"capturing {cam.name} toward {az:.0f}° (slots {rec.slots}) into {out} until {_local(cfg, end)}")
    with ThreadPoolExecutor(4) as pool:
        while not rec.finished(time.time()):
            rec.poll(pool)
            time.sleep(cfg["wide"]["poll_seconds"])
    print(f"{len(rec.have)} sweeps in {out}")
    if args.render:
        _print(render_wide(out, data_dir(cfg) / "videos" / f"{out.parent.parent.name}_{cam.id}_wide.mp4",
                           cfg, full=True))
        build_index(cfg)


def cmd_render_wide(cfg, args):
    d = Path(args.dir)
    out = Path(args.out) if args.out else data_dir(cfg) / "videos" / f"{d.parent.parent.name}_{d.name}_wide.mp4"
    _print(render_wide(d, out, cfg, full=args.full, judge=None if args.full else Judge(cfg)))
    build_index(cfg)


def cmd_serve(cfg, args):
    try:
        from .server import serve
    except ImportError as e:
        raise SystemExit(f"the website needs FastAPI and uvicorn: pip install -r requirements.txt ({e})")
    serve(cfg, args.host, args.port)


def cmd_index(cfg, args):
    print(f"{import_sidecars(cfg)} videos in the database; {len(build_index(cfg))} in index.json")


def cmd_follow(cfg, args):
    """Follow cameras from the command line (the website does the same)."""
    con = db.connect(cfg)
    if args.remove:
        for cid in args.remove:
            print(cid, "unfollowed" if db.delete_follow(con, cid) else "was not followed")
    if args.add:
        cams = {c.id: c for c in api.list_cameras()}
        for cid in args.add:
            cam = cams.get(cid)
            if cam is None:
                print(f"{cid}: no such camera")
                continue
            db.upsert_follow(con, cid, cam.name, cam.lat, cam.lon,
                             sun_windows=not args.no_sun, all_day=not args.sun_only)
            print(f"{cid}: following {cam.name}")
    for f in db.list_follows(con):
        flags = [k for k in ("paused", "sun_windows", "all_day", "notify") if f[k]]
        print(f"{f['camera_id']:32s} {f['name']:28s} {', '.join(flags)}")


def cmd_sweep(cfg, args):
    from datetime import date, datetime
    from zoneinfo import ZoneInfo
    from . import sweep
    day = (date.fromisoformat(args.day) if args.day
           else datetime.now(ZoneInfo(cfg["general"]["timezone"])).date())
    if args.list_only:
        sweep.snapshot(cfg, day)
        return
    for info in sweep.run(cfg, day, Judge(cfg), max_clips=args.max):
        print(info["video"], (info.get("judge") or {}).get("drama"), info["duration_s"], "s")


def cmd_upload(cfg, args):
    from . import storage
    store = storage.Store(cfg)
    print("storage:", store.describe())
    print("uploaded", storage.sync(cfg), "clips")


def cmd_run(cfg, args):
    run_forever(cfg)


def _print(info):
    print(json.dumps(info, indent=2, ensure_ascii=False) if info else "no video (nothing dramatic or too few frames)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="alertca", description=__doc__)
    ap.add_argument("--config", help="config.toml (default: ./config.toml if present)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="the worker: discovery at every sunrise/sunset plus the all-day watch of followed cameras")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("schedule", help="show upcoming sessions and the cameras they would use")
    p.add_argument("--days", type=int, default=1)
    p.add_argument("--show", type=int, default=6, help="cameras to list per session")
    p.set_defaults(fn=cmd_schedule)

    p = sub.add_parser("cameras", help="list cameras picked for an event")
    p.add_argument("--event", choices=["sunrise", "sunset"], default="sunset")
    p.add_argument("--date")
    p.set_defaults(fn=cmd_cameras)

    p = sub.add_parser("record", help="record one camera now")
    p.add_argument("--camera", required=True)
    p.add_argument("--minutes", type=float, default=10)
    p.add_argument("--back", type=float, default=0, help="also fetch this many minutes of history")
    p.add_argument("--poll", type=float, default=60)
    p.add_argument("--render", action="store_true")
    p.set_defaults(fn=cmd_record)

    p = sub.add_parser("backfill", help="rebuild a past sunrise/sunset from frames still online")
    p.add_argument("--event", choices=["sunrise", "sunset"], required=True)
    p.add_argument("--date")
    p.add_argument("--camera", action="append",
                   help="camera id (repeatable); default: the best cameras of that session's scan")
    p.add_argument("--top", type=int, default=3, help="how many cameras to fetch again when none are named")
    p.add_argument("--full", action="store_true",
                   help="render the whole window whatever the score, not just a highlight")
    p.add_argument("--no-wide", action="store_true",
                   help="skip the panorama sweeps the session captured but did not render")
    p.add_argument("--notify", action="store_true")
    p.set_defaults(fn=cmd_backfill)

    p = sub.add_parser("render", help="render a folder of <ts>.jpg frames")
    p.add_argument("dir")
    p.add_argument("--out")
    p.add_argument("--name", help="camera name for the caption")
    p.add_argument("--full", action="store_true")
    p.set_defaults(fn=cmd_render)

    p = sub.add_parser("record-wide", help="capture panorama sweeps from one camera now, render a wide timelapse")
    p.add_argument("--camera", required=True)
    p.add_argument("--minutes", type=float, default=20)
    p.add_argument("--toward", default="sunset", help="sunset, sunrise, or a bearing in degrees")
    p.add_argument("--render", action="store_true")
    p.set_defaults(fn=cmd_record_wide)

    p = sub.add_parser("render-wide", help="render a folder of captured panorama sweeps")
    p.add_argument("dir")
    p.add_argument("--out")
    p.add_argument("--full", action="store_true")
    p.set_defaults(fn=cmd_render_wide)

    p = sub.add_parser("serve", help="serve the website and videos")
    p.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to reach it from other machines")
    p.add_argument("--port", type=int, default=8080)
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("index", help="load video sidecars into the database (and index.json)")
    p.set_defaults(fn=cmd_index)

    p = sub.add_parser("follow", help="list, add or remove followed cameras")
    p.add_argument("--add", nargs="+", metavar="CAMERA")
    p.add_argument("--remove", nargs="+", metavar="CAMERA")
    p.add_argument("--no-sun", action="store_true", help="don't force-record sunrise/sunset windows")
    p.add_argument("--sun-only", action="store_true", help="only sunrise/sunset windows, no all-day watch")
    p.set_defaults(fn=cmd_follow)

    p = sub.add_parser("sweep", help="the full-day sweep of the sweep.bbox region (normally run by the worker each evening)")
    p.add_argument("--day", help="local date, default today (frames stay online about a day)")
    p.add_argument("--max", type=int, help="at most this many videos (default sweep.max_clips)")
    p.add_argument("--list-only", action="store_true", help="only take the frame lists (the midday step)")
    p.set_defaults(fn=cmd_sweep)

    p = sub.add_parser("upload", help="upload clips not yet in R2 (storage.*)")
    p.set_defaults(fn=cmd_upload)

    p = sub.add_parser("judge", help="ask the vision judge to rate one or more frames")
    p.add_argument("images", nargs="+")
    p.add_argument("--name", help="camera name given as context")
    p.add_argument("--time", help="local time given as context, e.g. '2026-11-29 16:50'")
    p.set_defaults(fn=cmd_judge)

    p = sub.add_parser("notify-test", help="send a test notification on every configured channel")
    p.add_argument("--image")
    p.add_argument("--video")
    p.set_defaults(fn=cmd_notify_test)

    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpx2", "botocore", "boto3", "s3transfer", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    cfg = load_config(args.config)
    args.fn(cfg, args)
    return 0
