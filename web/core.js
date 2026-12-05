// Shared state, data loading and wording for every page of the site.

export const C = window.SKY_CONFIG;
export const BRAND = C.brand || "天色";
export const DATA = `${C.source}/public-camera-data`;
export const MEDIA = C.media.endsWith("/") ? C.media : `${C.media}/`;
export const API = (C.api ?? "/api").replace(/\/$/, "");
export const KIND = { sunrise: "日出", sunset: "日落", day: "白天" };
export const SOURCE = { follow: "关注", discover: "自动发现", sweep: "全天扫描", manual: "手动" };
export const REDUCED = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

export const $ = (s, el = document) => el.querySelector(s);
export const $$ = (s, el = document) => [...el.querySelectorAll(s)];
export const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

// ------------------------------------------------------------------ time words

const tz = C.timezone;
export const F = {
  time: new Intl.DateTimeFormat("zh-CN", { timeZone: tz, hour: "2-digit", minute: "2-digit", hour12: false }),
  md: new Intl.DateTimeFormat("zh-CN", { timeZone: tz, month: "long", day: "numeric" }),
  wd: new Intl.DateTimeFormat("zh-CN", { timeZone: tz, weekday: "short" }),
  ymd: new Intl.DateTimeFormat("en-CA", { timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit" }),
};
export const hm = (t) => F.time.format(new Date(t));
export const ymd = (t) => F.ymd.format(new Date(t));
const noon = (day) => new Date(Date.parse(`${day}T12:00:00Z`));
export const mdOf = (day) => F.md.format(noon(day));
export const dayLabel = (day) => `${mdOf(day)} ${F.wd.format(noon(day))}`;
export const daysAgo = (n) => ymd(Date.now() - n * 86400000);

export function dayWord(t) {
  const d = ymd(t);
  if (d === ymd(Date.now())) return "今天";
  if (d === ymd(Date.now() + 86400000)) return "明天";
  return F.md.format(new Date(t));
}

export function span(ms) {
  const m = Math.max(1, Math.round(ms / 60000));
  if (m < 60) return `${m} 分钟`;
  const h = Math.floor(m / 60);
  return m % 60 ? `${h} 小时 ${m % 60} 分` : `${h} 小时`;
}

const WIND = ["北", "东北", "东", "东南", "南", "西南", "西", "西北"];
export const compass = (az) => WIND[Math.round(((az % 360) + 360) % 360 / 45) % 8];

// ------------------------------------------------------------------ places

/** ALERTCalifornia's county slugs ("losangeles") in Chinese. */
const COUNTIES = {
  alameda: "阿拉米达县", alpine: "阿尔派恩县", amador: "阿马多尔县", butte: "比尤特县",
  calaveras: "卡拉维拉斯县", colusa: "科卢萨县", contracosta: "康特拉科斯塔县", delnorte: "德尔诺特县",
  eldorado: "埃尔多拉多县", fresno: "弗雷斯诺县", glenn: "格伦县", humboldt: "洪堡县",
  imperial: "帝国县", inyo: "因约县", kern: "克恩县", kings: "金斯县", lake: "莱克县",
  lassen: "拉森县", losangeles: "洛杉矶县", madera: "马德拉县", marin: "马林县",
  mariposa: "马里波萨县", mendocino: "门多西诺县", merced: "默塞德县", modoc: "莫多克县",
  mono: "莫诺县", monterey: "蒙特雷县", napa: "纳帕县", nevada: "内华达县", orange: "橙县",
  placer: "普莱瑟县", plumas: "普卢马斯县", riverside: "河滨县", sacramento: "萨克拉门托县",
  sanbenito: "圣贝尼托县", sanbernardino: "圣贝纳迪诺县", sandiego: "圣地亚哥县",
  sanfrancisco: "旧金山", sanjoaquin: "圣华金县", sanluisobispo: "圣路易斯奥比斯波县",
  sanmateo: "圣马特奥县", santabarbara: "圣巴巴拉县", santaclara: "圣克拉拉县",
  santacruz: "圣克鲁兹县", shasta: "沙斯塔县", sierra: "塞拉县", siskiyou: "锡斯基尤县",
  solano: "索拉诺县", sonoma: "索诺玛县", stanislaus: "斯坦尼斯劳斯县", sutter: "萨特县",
  tehama: "特哈马县", trinity: "特里尼蒂县", tulare: "图莱里县", tuolumne: "图奥勒米县",
  ventura: "文图拉县", yolo: "约洛县", yuba: "尤巴县",
};
export const countyName = (slug) =>
  !slug ? "" : COUNTIES[slug] || slug.replace(/(^|[^a-z])([a-z])/g, (_, a, b) => a + b.toUpperCase());

/** Where a replay was filmed: the camera, then its county. */
export const clipCounty = (v) => countyName(v.county || S.byId.get(v.camera_id)?.county);
export const clipWhen = (v) => `${mdOf(v.day)} ${hm(v.start)}–${hm(v.end)}`;

// ------------------------------------------------------------------ state

export const S = {
  cams: [], byId: new Map(), camError: null,
  clipCount: new Map(),          // camera id -> number of replays
  facets: null,                  // replay counts per county / source / kind (the filters, the sidebar)
  live: null, ev: null,
  me: { admin: false, login: false }, hasApi: false,
  follows: [], followById: new Map(), jobs: [],
  view: null, camId: null, back: "#/replays",
  list: [],                      // the replays on screen, in order (the player's prev / next)
};

// ------------------------------------------------------------------ data

export async function getJSON(url) {
  const r = await fetch(url, { cache: "no-cache" });
  if (!r.ok) throw new Error(`${r.status} ${url}`);
  return r.json();
}

/** GET from the backend with the response's total (X-Total-Count) for paged lists. */
export async function getPage(path) {
  const r = await fetch(`${API}${path}`, { cache: "no-cache" });
  if (!r.ok) throw new Error(`${r.status} ${path}`);
  return { items: await r.json(), total: +(r.headers.get("X-Total-Count") ?? 0) };
}

/** JSON request to the backend; a 401 asks the page to open the login dialog. */
export async function call(method, path, body) {
  const r = await fetch(`${API}${path}`, {
    method, credentials: "same-origin",
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await r.json().catch(() => ({}));
  if (r.status === 401) {
    S.me.admin = false;
    window.dispatchEvent(new Event("sky:login"));
  }
  if (!r.ok) throw new Error(data.error || `${r.status}`);
  return data;
}

const num = (v) => (v === null || v === undefined || v === "" || Number.isNaN(+v) ? null : +v);

export async function loadCams() {
  try {
    const geo = await getJSON(`${DATA}/all_cameras-v3.json`);
    S.cams = (geo.features || [])
      .filter((f) => f.properties?.id && f.geometry?.coordinates?.[0] != null)
      .map((f) => {
        const p = f.properties;
        const c = f.geometry.coordinates;
        return {
          id: p.id, name: p.name || p.id, lon: +c[0], lat: +c[1], elev: num(c[2]),
          az: num(p.az_current), tilt: num(p.tilt_current), fov: num(p.fov),
          fovL: p.fov_lft, fovR: p.fov_rt, county: p.county || "", state: p.state || "",
          lastFrame: +p.last_frame_ts || 0,
        };
      })
      .sort((a, b) => a.name.localeCompare(b.name, "en"));
    S.byId = new Map(S.cams.map((c) => [c.id, c]));
    S.camError = null;
  } catch (e) {
    S.camError = e;
  }
}

export const offline = (c) => Date.now() / 1000 - c.lastFrame > 3600;

export async function loadClipCounts() {
  try {
    const rows = await getJSON(`${API}/clips/cameras`);
    S.clipCount = new Map(rows.map((r) => [r.camera_id, r.n]));
  } catch { /* keep the old counts */ }
}

export async function loadFacets() {
  try { S.facets = await getJSON(`${API}/clips/facets`); } catch { /* keep the old ones */ }
}

export async function loadLive() {
  try { S.live = await getJSON(`${API}/live`); } catch { S.live = null; }
}

export async function loadMe() {
  try {
    S.me = await getJSON(`${API}/me`);
    S.hasApi = true;
  } catch {
    S.me = { admin: false, login: false };
    S.hasApi = false;
  }
}

export async function loadFollows() {
  if (!S.hasApi) return;
  try { S.follows = await getJSON(`${API}/follows`); } catch { S.follows = []; }
  S.followById = new Map(S.follows.map((f) => [f.camera_id, f]));
}

export async function loadJobs() {
  if (!S.hasApi) return;
  try { S.jobs = await getJSON(`${API}/jobs?days=2`); } catch { S.jobs = []; }
}

/** Follow status of the cameras the worker is watching (from live.json, if it's fresh). */
export function followLive() {
  const L = S.live;
  return L && Date.now() / 1000 - L.updated < 900 ? L.follows || [] : [];
}

/** Cameras recording right now: the sunrise/sunset session's and the followed ones. */
export function recordingNow() {
  const out = new Map();
  const L = S.live;
  const fresh = L && Date.now() / 1000 - L.updated < 900;
  if (fresh && L.state === "session" && Date.parse(L.end) > Date.now()) {
    for (const x of L.cameras || []) if (x.state === "recording") out.set(x.id, x);
  }
  for (const x of followLive()) if (x.state === "recording") out.set(x.id, x);
  return [...out.values()];
}

// ------------------------------------------------------------------ routing

export function go(hash) {
  if (location.hash === hash) window.dispatchEvent(new HashChangeEvent("hashchange"));
  else location.hash = hash;
}

export const minuteStamp = () => Math.floor(Date.now() / 60000);
export const latestFrame = (id) => `${DATA}/${id}/latest-frame.jpg?t=${minuteStamp()}`;
export const latestThumb = (id) => `${DATA}/${id}/latest-thumb.jpg?t=${minuteStamp()}`;
