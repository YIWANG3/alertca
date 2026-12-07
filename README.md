# AlertCA

Watches [ALERTCalifornia](https://cameras.alertcalifornia.org/) cameras and keeps the moments worth seeing as
stabilised, exposure-matched timelapses, with a website to follow cameras and watch the replays.

- **Cameras you follow** are watched all day. Recording starts when the sky gets interesting, and dull
  stretches are thrown away.
- **Discovery:** at every sunrise and sunset, the cameras facing the sun are scanned, and the ones
  that light up are recorded.
- **Full-day sweep:** every evening, one region's cameras are rated on the whole day, and the best
  become daytime timelapses.
- **Replays:** every kept clip in tiles, by date, by place or on a map, filterable by date, county,
  source, type and camera.

## Parts

| Part | Command | What it does |
|------|---------|--------------|
| Worker | `python -m alertca run` | Discovery sessions, the all-day watch of followed cameras and the evening full-day sweep. Records, renders, uploads to R2 and pushes notifications. |
| Website + API | `python -m alertca serve` | FastAPI on port 8080: the static site in `web/`, a JSON API, the videos and the day strips. |
| Database | `data/alertca.db` | SQLite (WAL), shared by both. Tables: `follows`, `jobs` (every recording and its outcome), `clips` (the replays), `checks` (the all-day watch log). |

Reading the site is public. Following cameras, starring, hiding and deleting clips need the
admin password (`ALERTCA_ADMIN_PASSWORD` in `.env`). Without one, the site is read-only.

Footage © ALERTCalifornia | UC San Diego. Their terms allow public/educational use with that credit,
which is burned into every video. The data comes from the public camera map's own endpoints,
which are undocumented and may change.

## How discovery works

1. **Schedule.** Sunrise and sunset are computed for each camera's own location and date (NOAA
   formula, to about a minute; no web service). Each camera is watched from 40 min before
   sunrise to 50 min after, and from 50 min before sunset to 30 min after
   (`schedule.sunrise_window` / `sunset_window`).
2. **Scan.** Every camera whose current heading puts the sun in view, with the horizon in frame,
   is scanned: about 200 statewide, one camera per site, at any height (up to `scan_max`, 250).
   During the window it checks each one's 25 KB thumbnail every 4 minutes, about 4,500 small
   requests a window. What the view shows decides from there, not the camera's height. Until
   2026-12-04 it took only the 24 highest, all mountains above 1,600 m, which left out every Bay
   Area camera (Mission Peak, Mt. Hamilton, Loma Prieta).
3. **Record.** Up to `max_per_event` (6) cameras record at once. The judge decides which:
   - **Rated together:** each scan, every camera whose thumbnail scores at least `promote_score`
     (up to 24, best colour first) and every camera recording go on numbered contact sheets, and
     the judge rates them all in one call. One rated `judge.promote_drama` (4) or more gets a
     free slot.
   - **Slot takeover:** when every slot is taken, a candidate takes over the lowest-rated
     recording camera's slot if it is rated `replace_drama` (2) higher and that camera has
     recorded `min_record_minutes` (10). The displaced camera keeps its frames, still gets
     rendered, and can come back later. A camera rated below `promote_drama` stays off the
     sheets for 10 minutes unless its colour score rises.
   - **Why the judge, not the colour:** on 2026-12-06 the colour score handed the slots to the
     sun. Glare and a bare sun disc read 6-9, fire clouds over Mt. Shasta 3-4, and the fire clouds
     were saved only by the backfill. Patrolling cameras also won slots with one frame of their
     own warm-lit mast. Before that, slots went first come, first served: on 2026-11-29, sunlit
     trees filled two of them and two cloud seas that lit up later were never recorded.
   - **Without the judge** (or when its call fails) the colour score decides: a candidate takes
     over the weakest camera that has recorded 10 minutes if it beats that camera's best of the
     last 10 minutes by `replace_margin`. A candidate's score is the median of its newest three
     10-second frames, and a recording camera's best counts only scores the next frame held, so
     one patrol frame doesn't win or hold a slot.
   - Every promotion and takeover is logged in `slots.json` in the session folder, and every
     rating in `rated.jsonl`.
   - **Backfill:** the site keeps 30 min of 10-second frames, so a promoted camera fills in from its
     window start and starting late loses nothing.
   - **Archive:** after that, 1080p frames are saved as they arrive, since the site only keeps
     12 h of 1-minute frames. After a gap (restart, network) the 1-minute pool fills the hole.
   - **Pinned cameras:** cameras listed in `cameras.ids` are always recorded, with no scanning.
4. **Score.** Each frame gets a colour score (0-10) from the share of red/orange/pink sky plus
   saturation. When it holds above `live_threshold`, you get an alert with the current frame.
5. **Judge.** Colour alone can't tell clouds lit from below (火烧云) from a plain clear-sky glow.
   Before a live alert goes out, and before a window is rendered (any window whose colour
   score reaches `judge.gate_score`), a few frames go to Claude. It names what it sees (fire
   clouds, cloud sea, storm, clear glow, ...), rates it 0-10 and writes a short caption for the
   push. Below `judge.min_drama` nothing is sent. Without `ANTHROPIC_API_KEY`, or if a call fails,
   the colour score decides as before (`render.highlight_threshold`).
6. **Render.** When the window closes:
   - **View grouping:** PTZ cameras patrol away every couple of minutes, so frames are grouped by view
     and only the main view is kept.
   - **Highlight:** the segment is picked from the smoothed score curve.
   - **Privacy-mask & whiteout check:** some cameras burn solid grey privacy-mask blocks over
     nearby homes (Smith Ridge, Nichol Knob); views where those blocks cover 5% or more of
     the scene (`PRIVACY_MASK_MAX` in `score.py`) are skipped during scanning and dropped at
     render time (「画面有大块隐私打码」). A camera inside a cloud or thick fog sees a flat grey or tan wall, and
     the judge can still pass it on the few frames it sees (Bear Mtn. (Fresno), 2026-12-05).
     Each frame's scene detail (edge strength after a blur that hides noise) is ~2 there, ~3
     for a hazy view with just a ridge line, 6 and up for a clear one. A bright frame below
     2.5 counts as blank: when 40% of the highlight is blank it is dropped
     (「镜头在云雾里」), otherwise the blank frames are left out, so fog drifting past doesn't
     flash grey. The bars are constants at the top of `render.py` (`WHITEOUT_*`).
   - **Alignment:** each frame is aligned to a reference by phase correlation, then refined with ECC
     on the static parts of the scene (ridges, masts), not clouds or overlays (partner logos
     included). Each pair is split into 6×4 tiles and the shift most tiles agree on wins, so
     fog, smoke or a drop on the lens in one part of the view can't drag it.
   - **Shake check:** after rendering, the leftover shift between neighbouring output frames is
     measured and saved in the sidecar as `shake` (p95 and jumps in px; a warning when it fails).
   - **Exposure and white balance:** per-channel gains follow a smoothed trend. This removes
     auto-exposure and white-balance jumps but keeps the sunset's real darkening.
   - **Finish:** deflicker and denoise, crop out the status bar, stamp time and credit, encode H.264.
7. **Deliver.** The best video is pushed (Telegram sends it inline; ntfy attaches it if under 15 MB).
8. **Backfill what the slots missed.** Only 6 cameras record at once, but often more than 6 light
   up. After the window's videos are rendered, every scanned camera that reached
   `promote_score` but never got a slot is a candidate. The judge sees one frame of each, from
   when its thumbnail scored best, before anything is fetched: lens fog and glare score high
   on colour alone. Up to `cameras.backfill` (8) of those it rates at least
   `judge.promote_drama`, best first, are rebuilt from the site's 1-minute frames (the
   10-second ones are gone by then) and judged again like any window. They show as 事后回补
   clips: less smooth than real-time ones, but not lost. With frames a minute apart a
   highlight would be a second of video, so these take at least 40 frames of the window and
   play at 8 fps (down to 5 fps when the window has fewer), at least 5 s. 0 turns this off.

## Following cameras (all-day watch)

Follow a camera from its page on the live map, with "关注这台" (or `python -m alertca follow --add <id>`).
The worker picks it up within ~20 s.

- **Look:** every 10 minutes (30 after dark) the worker takes the camera's 25 KB thumbnail. It
  scores the colour and keeps the thumbnail for the day strip on the 关注 page.
- **Ask:** the vision model gets the current frame when something may be happening: the colour score
  reaches `judge.gate_score`, the view changed, or an hour has passed in daylight.
- **Record:** when the model rates the view at least `follow.start_drama` (5), recording starts. It
  reaches back `follow.lead_minutes` (20), which the site's 30-minute 10-second pool allows, so the
  build-up is in it. While recording, it asks every 15 minutes.
- **Stop:** after 20 calm minutes, or after 3 hours (then a new episode starts if it's still going).
- **Keep or discard:** the whole episode goes to the final judge. At `follow.keep_drama` (6) or more
  it becomes a clip and a notification goes out. Below that, its frames are deleted, and the 关注
  page lists it as discarded, with the reason.
- **Sunrise/sunset windows** are always recorded while "日出日落必录" is on, then judged the same way.
- **Live alert:** when the model rates a moment at least `judge.min_drama`, a "正在上演" alert goes out.
- **Bandwidth:** this avoids downloading ~2.5 GB of 10-second frames per camera per day. A quiet day
  costs a few MB of thumbnails. Recording costs ~100 MB an hour while it runs.
- **Without `ANTHROPIC_API_KEY`:** the colour score decides when to record (≥ `cameras.promote_score`),
  and episodes are kept.
- **Cost:** with the default `claude-opus-5-5` the watch is roughly 1 US cent per look (one 768 px
  frame), and 15–30 looks a day per camera. That is about $5–9 a month per followed camera (an estimate,
  not measured). `judge.triage_model = "claude-haiku-5-5"` makes it ~40× cheaper. The final keep/discard
  judgement stays on `judge.model`.

## Full-day sweep (全天扫描)

With `sweep.enabled`, the worker makes whole-day timelapses of one region every evening. The
default `sweep.bbox` is the Bay Area, about 240 cameras. It also takes every camera at least
`sweep.high_elevation_m` (1,800 m) high anywhere in the state, about 150 more, so snow in the
mountains is caught too; set it to 0 for the box alone.

1. **List.** At midday, then again after sunset, it takes each online camera's 1-minute frame
   list. The site only lists the last 12 hours, so the two lists are merged.
2. **Judge.** `sweep.samples` (4) frames per camera, spread over the day, go to the vision model.
   It rates the day as a sped-up timelapse.
3. **Pick.** It keeps the cameras rated at least `sweep.min_drama` (7) that are not plain or
   obstructed. It takes one camera per site, at most `sweep.max_clips` (15). The bar is
   what decides: on 2026-12-04, 86 sites rated 6 (mostly fog, cloud seas and snow) and 12
   rated 7. Each video takes about 9 minutes to fetch and render on a 2-vCPU server.
4. **Render.** For each pick it downloads the daylight frames (~700 in December, about 200 MB), renders them
   whole, registers the clip (source 全天扫描) and deletes the frames. A clip shorter than
   `sweep.min_hours` is dropped.

`python -m alertca sweep --day 2026-12-03 --max 2` runs it by hand. `--list-only` only takes the
lists, which only works while the day is still within the site's 12 hours. Working files are in
`data/sweep/<day>/` and are deleted after 7 days.

## Wide timelapses

A few cameras (about a dozen on 2026-11-30, around LA and the high desert, e.g. El Mirage,
Mountain Top Junction, Africa Lookout, Corral Canyon) sweep a 360° panorama every few minutes.
They visit 12 headings 30° apart, and the site publishes the newest 1920x1080 frame at every
other one as `panogrid/latest-pg-{slot}.jpg`. Older sweeps stay on the server under
`latest-pg-{slot}.jpg?ts=<exact sweep timestamp>` (any other `ts` is a 404), but nothing lists
those timestamps. During a sweep the camera's 10-second frame list pauses for ~30 s, and the
sweep's timestamp falls 1-8 s before the pause ends. So the last 30 minutes can be recovered
with a few probes per pause; anything older has to have been captured live.

- **Capture:** at each session the daemon finds the cameras sweeping right now (one per site, up
  to `wide.max_sites`). For each, it saves the three 60° tiles centred on that camera's
  sunrise/sunset bearing every time a new sweep appears (`archive/<session>/wide/<camera>/`).
  Every poll also backfills missing sweeps from the last 30 minutes, so a late start or a
  restart loses nothing.
- **Cameras that stop at fewer headings are skipped.** Some cameras publish the same view under
  two slots. El Mirage 2, for example, stops at only three headings 120° apart, so its views
  have 60° gaps between them. The status bar prints each tile's pan/tilt/zoom, so two
  neighbouring tiles with identical bars mean a repeat. The camera is then left out of wide
  capture, and another camera at the same site is used if it sweeps properly. If an older
  recording turns out to have repeats, it is rendered from the sun-facing tile alone, as a
  normal 16:9 clip.
- **Stitch:** the burned-in logo is inpainted and the status bar dropped. Each tile is aligned to
  the same heading in a reference sweep. Exposure between tiles is evened out: a gain per tile,
  smoothed over time, then a per-row correction spread across each seam. The ~19 px overlaps
  are feathered, which gives a seamless 180° strip (about 5.5:1).
- **Render:** the same highlight / judge / exposure-smoothing rules as normal clips. Sweeps
  are minutes apart, so they are crossfaded (`wide.hold` seconds each, stretched to at least
  `wide.min_seconds`) and encoded at `wide.width` (3840 by default, ~700 px tall).
- **Output:** `videos/<session>_<camera>_wide.mp4`, shown on the site with a "180° 宽幅" tag.
- **Test now:** `python -m alertca record-wide --camera elmirage-cam01 --minutes 25 --render`.

## Website

`web/` is the site, named 天色 (`brand` and `region` at the top of `web/config.js`, so it can
cover webcams beyond California later). Its look follows AfterFrame's: monochrome, with colour
only from the pictures. It has no divider lines, and its controls are filled capsules. The page is
three rounded panels: a sidebar, the page itself, and an inspector on the right.
- **Themes:** dark or light. The button at the bottom of the sidebar switches; until you pick one,
  the site follows the system.
- **Sidebar:** the pages with their counts, and a 地区 list of counties that have replays. Click a
  county to open its replays.
- **Cameras on the map:** drawn the way ALERTCalifornia draws them, as a blue arrow turned to where
  the camera points, grey when offline.
- **视域:** the button at the top left of every map draws every camera's view wedge. It is one
  switch for the whole site and is remembered.

- **Live (实况):** laid out like ALERTCalifornia's own map.
  - The map of every camera, with the cameras in view as thumbnails in the inspector (search, show
    offline, only those with replays).
  - Click an arrow for its picture and name. Hovering a thumbnail lights up its camera and wedge.
    Cameras recording right now pulse.
  - A camera's page shows its latest frame, plays back its last 5 minutes to 12 hours, and lists
    its properties and every replay this site kept of it in the inspector. When logged in, you
    can follow or unfollow it there.
- **Follows (关注):** one card per followed camera, plus the last 48 hours of recordings.
  - Each card shows its state (watching or recording), the model's latest rating, and the next
    sunrise/sunset window.
  - Today's strip has one thumbnail per look, coloured by rating. Click a thumbnail to see it.
  - When logged in, a card also has switches: all-day watch, always record sunrise/sunset,
    notifications, pause, unfollow.
  - Recordings list as planned, recording, kept (linked) or discarded (with the reason).
- **Replays (回放):** every clip, in four views.
  - 平铺 (tiles): 24 to a page, newest first.
  - 按日期 (by date): one section per day, with that day's count by type.
  - 按地点 (by place): one section per county. 按摄像头看 opens a county split by camera.
  - 地图 (map): the cameras that have replays, each with its count. The list in the inspector
    follows what's in view; click a camera to list only its replays.
  - Filters: camera name, date (today, yesterday, last 7 or 30 days, or one day), county, source
    (followed, discovered, full-day sweep), type (sunrise, sunset, daytime, wide), starred, and
    the order. The filter button in the toolbar hides or shows the filter row.
  - The view and filters live in the address, so a list can be bookmarked or shared.
  - The player is a dark lightbox. It shows a filmstrip of the list it was opened from, and the
    arrow keys step through it. When logged in, it can star, hide or delete a clip.

Camera data and live frames load straight from ALERTCalifornia (their endpoints allow
cross-origin use). Everything else comes from the API (`alertca/server.py` lists the endpoints).

- `/api/live`: what the worker is doing now.
- `/api/follows`, `/api/jobs`, `/api/checks`.
- `/api/clips`: filters and paging (the total is in the `X-Total-Count` header).
  `/api/clips/groups?by=day|county|camera` feeds the grouped views; `/api/clips/cameras` and
  `/api/clips/facets` feed the replay map, the filter menus and the 地区 list.
- `/media/`: the `.mp4` videos and posters.
- `/strip/`: the day-strip thumbnails.

`python -m alertca index` loads video sidecars from `data/videos/` into the database, for example
after copying videos in by hand. It also writes a static `index.json` snapshot.

**Satellite basemap (optional).** With a Google Map Tiles API key the live map shows Google's
satellite imagery with Chinese place names and roads, and a switch flips back to the dark map. Without a
key, or if Google refuses the key, the dark OpenFreeMap map is used and the reason shows on the map.

1. In the Google Cloud console, create a project, attach a billing account, and enable
   **Map Tiles API**. Billing is needed even inside the free tier: 100,000 2D tile requests a
   month, roughly a few thousand map views.
2. Create an API key. Under *Application restrictions* choose *Websites* and add
   `http://localhost:8080/*` plus your site's domain. Under *API restrictions* allow only
   Map Tiles API. A browser key is visible to anyone who opens the page, so these limits are
   what protect it.
3. Optionally cap usage: set a daily quota on Map Tiles API (e.g. 3,000 requests a day keeps a
   month under the free 100,000) and add a budget alert on the billing account.
4. Put the key in `.env` as `ALERTCA_GOOGLE_MAPS_KEY=...`. `serve` (and the Docker `web` service)
   adds it to `config.js` when serving; on Cloudflare the Worker passes `/config.js` to the backend,
   so the key still comes from the server's `.env`.

The map shows Google's required attribution bottom right: "Google Maps" plus the copyright string
Google returns for the current view. Google prefers its official logo, which comes in their
attribution asset pack, over the text mark.

`python -m alertca serve` serves the site, API and media on http://127.0.0.1:8080. Byte ranges are
supported, so video seeking works. In Docker the `web` service does the same on port 8080.

**Admin login.**
- Put `ALERTCA_ADMIN_PASSWORD=...` in `.env`; the 登录 button logs in.
- The session is a signed, HttpOnly, SameSite=Strict cookie that lasts `web.session_days`.
- Changing the password logs everyone out.
- Put HTTPS in front before logging in over the internet (Cloudflare Tunnel or Caddy, for example).

**Videos in Cloudflare R2.** With `[storage]` set and `R2_ACCESS_KEY_ID` /
`R2_SECRET_ACCESS_KEY` (an R2 API token's S3 credentials) in `.env`, every new clip is uploaded
when it is registered: the video, the 1280 px share copy, the poster and its 640 px copy, and the
sidecar. The sidecar is then marked `"stored": "r2"`.
- With `keep_local = false` the local copies are deleted. Only the small sidecar stays, so the
  database can still be rebuilt from the media folder.
- The worker retries failed uploads every 10 minutes. `python -m alertca upload` uploads
  everything not in R2 yet, for example the clips made before R2 was set up.
- `storage.public_url` (the bucket's public domain) goes into `/config.js` as the media base, so
  the site loads videos from R2 directly.

See [Cloudflare](#cloudflare-workers--tunnel--r2) below for the whole setup.

## Run locally

```bash
pip install -r requirements.txt          # plus ffmpeg on PATH
cp config.example.toml config.toml
python -m alertca schedule               # upcoming sessions + cameras
python -m alertca backfill --event sunset --full   # rebuild today's sunset (see Backfill below)
python -m alertca record --camera mtdisappointment-cam02 --minutes 10 --render
python -m alertca follow --add mtdisappointment-cam02   # or follow from the website
python -m alertca run                    # the worker
python -m alertca serve                  # the website + API, http://127.0.0.1:8080
```

### Backfill

`backfill` rebuilds a sunrise or sunset that already happened. The clips go in the replays
marked 事后回补. The worker does this by itself after every window (step 8 above); the command
is for redoing one by hand.

- **Ordinary cameras** are fetched again from the frames the site still keeps (about 12 h, one
  a minute, so clips are short). By default it takes the `--top` 3 best-scoring cameras from
  that session's scan; `--camera` names them instead.
- **Panorama sweeps** the session captured but did not render are rendered too. They can't be
  fetched again later.
- Cameras that already have a clip of that event are skipped, unless you name them.
- Without `--full` the usual threshold (or the vision judge) still decides. With `--full` the
  whole window is rendered whatever the score.
- Frames go in `data/archive/<day>_<event>_missed/`. Each camera tried gets a job row, and
  each video a clip row (source `discover`).

## Deploy on a server

```bash
cp config.example.toml config.toml       # set notify channels, or put secrets in .env
echo 'ANTHROPIC_API_KEY=...' >> .env     # vision judge; leave out to use the colour score only
echo 'ALERTCA_ADMIN_PASSWORD=...' >> .env  # admin login on the website
docker compose up -d --build
docker compose logs -f
```

Videos land in `./data/videos/` (`<date>_<sunrise|sunset>_<camera>.mp4` plus a poster `.jpg` and a
`.json` with timings and scores). Raw frames live under `./data/archive/` and are pruned after
`keep_raw_days`.

Without Docker, see `deploy/alertca.service` (systemd) or `deploy/ecosystem.config.js` (PM2:
`pm2 start deploy/ecosystem.config.js && pm2 save`). Run only one worker per database: a second
worker on another machine would record the same sessions twice.

### Updating

The server's copy is a clone of this repository; `.env`, `config.toml`, `data/` and `.venv/`
stay out of git. Push to `main`, then on the server:

```bash
cd ~/alertca && git pull --ff-only
.venv/bin/pip install -r requirements.txt     # only when requirements.txt changed
pm2 restart alertca-worker alertca-web --update-env   # only when Python changed
```

Restart only while nothing is recording or rendering: a session is marked done before its
videos are rendered, so a restart in the middle loses them. Changes to `web/` reach the site
with `cd deploy/site && npx wrangler deploy` (from any checkout); the server doesn't serve them.

### Cloudflare (Workers + Tunnel + R2)

The server keeps the worker, the API and the database. Cloudflare serves the site and the
videos. No domain and no open ports are needed. All of it fits in the free plans.

| Piece | Where | What |
|-------|-------|------|
| Site | a Cloudflare Worker (`deploy/site/`) on `<name>.<subdomain>.workers.dev` | Serves the static `web/` folder. `/api/*`, `/strip/*`, `/media/*` and `/config.js` go to the backend, so the site, the API and the login cookie share one origin. |
| Backend | the server, reached through Workers VPC | `serve` on `127.0.0.1:8080`. The server's Cloudflare Tunnel (`cloudflared`, outbound only) carries the Worker's requests to it. |
| Videos | R2 bucket, public `r2.dev` URL (or a custom domain) | Uploaded by the worker (see *Videos in Cloudflare R2* above). |

1. **Tunnel:**
   - Run `npx wrangler tunnel create alertca`.
   - Get its token: `GET /accounts/<account>/cfd_tunnel/<id>/token`.
   - On the server, run `sudo cloudflared service install <token>`. Workers VPC needs QUIC, which
     means outbound UDP 7844. No ingress rules are needed.
2. **VPC service:** run `npx wrangler vpc service create alertca-backend --type http
   --tunnel-id <id> --ipv4 127.0.0.1 --http-port 8080`. Put its id in
   `deploy/site/wrangler.jsonc`.
3. **Site:** run `cd deploy/site && npx wrangler deploy`.
4. **R2:**
   - Create the bucket and its public URL: `npx wrangler r2 bucket create alertca-media`, then
     `npx wrangler r2 bucket dev-url enable alertca-media`.
   - Create an R2 API token with Object Read & Write on that bucket. Put its two S3 keys in the
     server's `.env`.
   - Fill in `[storage]` (bucket, `https://<account id>.r2.cloudflarestorage.com`) and restart
     the worker.
   - Run `python -m alertca upload` once to move the existing clips.
   - Then set `public_url` and, if you like, `keep_local = false`.
5. **Maps key:** add the site's address to the Google key's website restrictions.

With a domain later:
- Add a custom domain to the Worker (`routes` in `wrangler.jsonc`) and to the bucket
  (`media.<domain>`, which replaces the rate-limited `r2.dev` URL in `public_url`).
- Nothing on the server changes.

## Notifications

| Channel  | Config                         | Gets                         |
|----------|--------------------------------|------------------------------|
| Telegram | `bot_token` + `chat_id`        | the video itself (≤ 50 MB)   |
| ntfy     | topic URL                      | video or poster (≤ 15 MB)    |
| Bark     | `https://api.day.app/<key>`    | text only                    |
| macOS    | `macos = true`                 | local banner, for testing    |

`python -m alertca notify-test` sends a test message to every configured channel.

## Tuning

- `render.highlight_threshold` (4.5) / `notify.live_threshold` (5.5): calibrated on 2026-11-29.
  Clouds lit up over a sea of clouds on Mt. Disappointment peaked at 6.3 (smoothed). Plain
  clear-sky glows on Bear Mtn and Snow Summit reached about 3.9–4.2 (single frame), which is why
  the judge exists.
- `judge.min_drama` (6): the judge is told a clear-sky glow without lit clouds rates at most 5, so
  6 keeps those out. `python -m alertca judge frame1.jpg frame2.jpg` rates frames by hand, to check
  the API key and calibrate. Verdicts are cached in each camera folder's `judge.json`, so
  re-rendering doesn't pay twice.
- `judge.model`: a look is up to 3 images at 1024 px (~3K input tokens), roughly 1–3 US cents on
  `claude-opus-5-5` (an estimate, not measured). Up to 4 cameras per session plus the odd live
  alert puts a busy month at a few dollars. Only windows that pass `gate_score` are looked at.
- `cameras.ids`: pin favourite cameras instead of auto-picking.
- `render.fps`: 10-second frames at 24 fps run 240× real time; a 60-minute window gives ~10-15 s.

## License

MIT, see [LICENSE](LICENSE). Camera images belong to ALERTCalifornia / UC San Diego and are
credited on every video.
