// 实况: the camera map with the cameras in view beside it (laid out like ALERTCalifornia's own
// site), and a camera's page: its live picture, playback of the last 5 min to 12 h, and every
// replay this site has made from it.

import {
  $, DATA, C, MEDIA, KIND, S, esc, hm, mdOf, compass, countyName, offline,
  getPage, call, latestFrame, latestThumb, loadFollows, followLive, recordingNow, REDUCED,
} from "./core.js";
import { makeMap, arrowLayout, viewshed, viewsheds, viewshedLayers, viewshedOn } from "./map.js";
import { followSub } from "./follows.js";
import { icon } from "./icons.js";

const EMPTY = { type: "FeatureCollection", features: [] };
const PAGE = 60;            // cards added to the list at a time
const L = {
  map: null, popup: null, tip: null, recPins: [],
  showOffline: false, onlyReels: false, q: "",
  selId: null,              // camera whose popup is open
  hoverId: null,            // camera hovered in the list
  shown: PAGE, focus: null, bar: "",
};

// ------------------------------------------------------------------ map

function visibleCams() {
  return S.cams.filter((c) => (L.showOffline || !offline(c)) && (!L.onlyReels || S.clipCount.has(c.id)));
}

function camFeatures() {
  return {
    type: "FeatureCollection",
    features: visibleCams().map((c) => ({
      type: "Feature", geometry: { type: "Point", coordinates: [c.lon, c.lat] },
      properties: { id: c.id, name: c.name, az: c.az ?? 0, off: offline(c) },
    })),
  };
}

const picked = () => L.hoverId || L.selId;

function pointOf(id) {
  const c = id && S.byId.get(id);
  return c ? { type: "Feature", geometry: { type: "Point", coordinates: [c.lon, c.lat] }, properties: { az: c.az ?? 0 } } : EMPTY;
}

function overlays(map) {
  map.addSource("cams", { type: "geojson", data: camFeatures() });
  map.addSource("views", { type: "geojson", data: viewshedOn() ? viewsheds(visibleCams()) : EMPTY });
  map.addSource("view", { type: "geojson", data: viewshed(S.byId.get(picked())) });
  map.addSource("hl", { type: "geojson", data: pointOf(picked()) });
  viewshedLayers(map, "views", false);
  viewshedLayers(map, "view", true);
  map.addLayer({ id: "cams", type: "symbol", source: "cams",
    layout: arrowLayout(["case", ["get", "off"], "arrow-off", "arrow-on"]) });
  map.addLayer({ id: "hl", type: "symbol", source: "hl",
    layout: { ...arrowLayout("arrow-hit"), "icon-size": 1.3 } });
}

export async function initLive() {
  const map = await makeMap($("#map"), overlays, () => drawViews());
  L.map = map;
  L.tip = new maplibregl.Popup({ closeButton: false, closeOnClick: false, className: "cam-tip", offset: 12 });
  map.on("mousemove", "cams", (e) => {
    const f = e.features[0];
    map.getCanvas().style.cursor = "pointer";
    L.tip.setLngLat(f.geometry.coordinates).setText(f.properties.name).addTo(map);
  });
  map.on("mouseleave", "cams", () => { map.getCanvas().style.cursor = ""; L.tip.remove(); });
  map.on("click", "cams", (e) => openPopup(e.features[0].properties.id));
  let t = 0;
  map.on("moveend", () => { clearTimeout(t); t = setTimeout(() => { if (S.view === "live" && !S.camId) renderList(true); }, 150); });
  drawRecording();
  if (L.focus) focusCam(L.focus);
  if (S.view === "live" && !S.camId) renderList(true);
}

function setData(id, data) { L.map?.getSource(id)?.setData(data); }

function drawViews() {
  setData("views", viewshedOn() ? viewsheds(visibleCams()) : EMPTY);
}

function drawPicked() {
  setData("view", viewshed(S.byId.get(picked())));
  setData("hl", pointOf(picked()));
}

export function drawLiveMap() {
  setData("cams", camFeatures());
  drawViews();
  drawPicked();
  drawRecording();
}

function drawRecording() {
  if (!L.map) return;
  for (const m of L.recPins) m.remove();
  L.recPins = recordingNow().map((x) => {
    const el = document.createElement("a");
    el.className = "rec-pin";
    el.href = `#/cam/${encodeURIComponent(x.id)}`;
    el.setAttribute("aria-label", `${x.name}：正在录制`);
    return new maplibregl.Marker({ element: el }).setLngLat([x.lon, x.lat]).addTo(L.map);
  });
}

function openPopup(id) {
  const c = S.byId.get(id);
  if (!c || !L.map) return;
  L.popup?.remove();
  const n = S.clipCount.get(id) || 0;
  const href = `#/cam/${encodeURIComponent(id)}`;
  const el = document.createElement("div");
  el.className = "pop";
  el.innerHTML = `
    <a class="pop-img" href="${href}" tabindex="-1"><img src="${latestThumb(c.id)}" alt=""></a>
    <a class="pop-name" href="${href}">${esc(c.name)}</a>
    <p class="pop-sub">${[countyName(c.county), c.az != null ? `朝${compass(c.az)}` : "", offline(c) ? "已离线" : "",
      n ? `${n} 段回放` : ""].filter(Boolean).join(" · ")}</p>`;
  L.selId = id;
  drawPicked();
  L.popup = new maplibregl.Popup({ className: "cam-pop", offset: 14, maxWidth: "260px" })
    .setLngLat([c.lon, c.lat]).setDOMContent(el).addTo(L.map);
  const mine = L.popup;
  mine.on("close", () => {
    if (L.popup !== mine) return;
    L.popup = null;
    L.selId = null;
    drawPicked();
  });
}

/** "在地图上显示": centre the camera and open its popup (with its viewshed). */
function focusCam(id) {
  const c = S.byId.get(id);
  if (!c || !L.map) return;
  L.focus = null;
  L.map.resize();     // the map may have just come out of a hidden page: fly from its real size
  L.map.flyTo({ center: [c.lon, c.lat], zoom: Math.max(L.map.getZoom(), 10), duration: REDUCED ? 0 : 900 });
  L.map.once("moveend", () => openPopup(id));
}

// ------------------------------------------------------------------ toolbar

function listBar() {
  const rec = recordingNow().length;
  const online = S.cams.filter((c) => !offline(c)).length;
  return `<div class="tb-title"><h1>实况</h1>
      <p class="tb-sub" id="liveSub">${S.camError ? "摄像头列表读不出来" : `${online.toLocaleString("zh-CN")} 台在线摄像头${rec ? ` · ${rec} 台正在录制` : ""}`}</p></div>
    <div class="tb-tools">
      <label class="cap search">${icon("search")}<input id="camSearch" type="search" placeholder="搜索摄像头" aria-label="搜索摄像头" value="${esc(L.q)}"></label>
      <div class="cap" role="group" aria-label="筛选">
        <button type="button" data-flt="showOffline" aria-pressed="${L.showOffline}">离线</button>
        <button type="button" data-flt="onlyReels" aria-pressed="${L.onlyReels}">有回放</button>
      </div>
    </div>`;
}

function camBar(c) {
  const st = c ? (offline(c) ? "已离线" : "在线") : "";
  return `<a class="ib round" href="#/" aria-label="回到地图" title="回到地图">${icon("chevL")}</a>
    <div class="tb-title"><h1>${esc(c?.name || "没有这台摄像头")}</h1>
      <p class="tb-sub">${c ? [countyName(c.county), st].filter(Boolean).join(" · ") : ""}</p></div>
    ${c ? `<div class="tb-tools">
      <a class="pill" href="#/?at=${encodeURIComponent(c.id)}">${icon("locate")}在地图上显示</a>
      <a class="pill" href="https://cameras.alertcalifornia.org/?id=${encodeURIComponent(c.id)}" target="_blank" rel="noopener">ALERTCalifornia${icon("external")}</a>
    </div>` : ""}`;
}

function renderBar(mode) {
  const bar = $("#liveBar");
  const key = mode === "list" ? "list" : `cam:${mode?.id || "?"}`;
  if (L.bar === key) {
    if (mode === "list") {
      const sub = $("#liveSub");
      const tmp = document.createElement("div");
      tmp.innerHTML = listBar();
      if (sub) sub.textContent = $("#liveSub", tmp).textContent;
    }
    return;
  }
  L.bar = key;
  bar.innerHTML = mode === "list" ? listBar() : camBar(mode);
  if (mode !== "list") return;
  let t = 0;
  $("#camSearch", bar).addEventListener("input", (e) => {
    clearTimeout(t);
    t = setTimeout(() => { L.q = e.target.value; renderList(true); }, 120);
  });
  for (const b of bar.querySelectorAll("[data-flt]")) {
    b.addEventListener("click", () => {
      const k = b.dataset.flt;
      L[k] = !L[k];
      b.setAttribute("aria-pressed", String(L[k]));
      drawLiveMap();
      renderList(true);
    });
  }
}

// ------------------------------------------------------------------ list beside the map

function inView() {
  const q = L.q.trim().toLowerCase();
  const list = visibleCams();
  if (q) return list.filter((c) => c.name.toLowerCase().includes(q) || c.id.includes(q));
  if (!L.map) return list;
  const b = L.map.getBounds();
  return list.filter((c) => b.contains([c.lon, c.lat]));
}

function camCard(c) {
  const n = S.clipCount.get(c.id) || 0;
  const rec = recordingNow().some((x) => x.id === c.id);
  const off = offline(c);
  const meta = [countyName(c.county), off ? "离线" : "", n ? `${n} 段回放` : ""].filter(Boolean).join(" · ");
  return `<li><a class="ccard${off ? " off" : ""}" href="#/cam/${encodeURIComponent(c.id)}" data-id="${esc(c.id)}">
    <span class="thumb"><img loading="lazy" src="${latestThumb(c.id)}" alt="">${rec ? '<span class="rec-tag">录制中</span>' : ""}</span>
    <span class="nm">${esc(c.name)}</span>
    <span class="meta">${esc(meta)}</span>
  </a></li>`;
}

/** The list mode of the inspector; only the cards are redrawn when the map moves. */
function renderPanelList() {
  const p = $("#panel");
  if (S.camError) {
    p.innerHTML = `<div class="iempty"><h2>读不到摄像头列表</h2><p>ALERTCalifornia 的数据暂时打不开。过几分钟刷新页面再试。</p></div>`;
    return;
  }
  if (!$("#camGrid", p)) {
    p.innerHTML = `<div class="insp-h"><h2 id="pTitle">视野内</h2><span class="n" id="pcount" aria-live="polite"></span></div>
      <ul class="cam-grid" id="camGrid"></ul>
      <p class="credit">画面来自 <a href="https://cameras.alertcalifornia.org/" target="_blank" rel="noopener">ALERTCalifornia | UC San Diego</a></p>`;
    const grid = $("#camGrid", p);
    grid.addEventListener("pointerover", (e) => hover(e.target.closest?.(".ccard")?.dataset.id || null));
    grid.addEventListener("pointerleave", () => hover(null));
    p.scrollTop = 0;
  }
  renderList(true);
}

function hover(id) {
  if (id === L.hoverId) return;
  L.hoverId = id;
  drawPicked();
}

let more = null;
function renderList(reset) {
  const grid = $("#camGrid");
  if (!grid) return;
  if (reset) L.shown = PAGE;
  const list = inView();
  const q = L.q.trim();
  $("#pTitle").textContent = q ? "搜索结果" : "视野内";
  $("#pcount").textContent = `${list.length} 台`;
  grid.innerHTML = list.slice(0, L.shown).map(camCard).join("")
    || `<li class="none">${q ? "没有叫这个名字的摄像头。" : "这一片没有摄像头，拖动或缩小地图看看。"}</li>`;
  more?.disconnect();
  if (list.length > L.shown) {
    const s = document.createElement("li");
    s.className = "more";
    s.textContent = `还有 ${list.length - L.shown} 台`;
    grid.appendChild(s);
    more = new IntersectionObserver((es) => {
      if (es.some((x) => x.isIntersecting)) { L.shown += PAGE; renderList(false); }
    }, { root: $("#panel"), rootMargin: "400px" });
    more.observe(s);
  }
}

// ------------------------------------------------------------------ camera page

const RANGES = [
  ["live", "实时"], ["10sec/5-min", "5 分钟"], ["10sec/15-min", "15 分钟"], ["10sec/30-min", "30 分钟"],
  ["1min/1-hour", "1 小时"], ["1min/3-hour", "3 小时"], ["1min/6-hour", "6 小时"], ["1min/12-hour", "12 小时"],
];
const MAX_FRAMES = 150;     // longer ranges are sampled down so they load in seconds
const HIST_SHOWN = 8;
const hist = new Map();     // camera id -> its replays

function renderViewer(c) {
  const v = $("#viewer");
  v.innerHTML = `
    <div class="vstage">
      <img id="vimg" alt="${esc(c.name)} 的画面" src="${latestFrame(c.id)}">
    </div>
    <div class="vctl" role="group" aria-label="回放控制">
      <button class="vb" id="vplay" type="button" aria-label="播放" disabled>${icon("play")}</button>
      <button class="vb" id="vback" type="button" aria-label="上一帧" disabled>${icon("stepBack")}</button>
      <button class="vb" id="vfwd" type="button" aria-label="下一帧" disabled>${icon("stepFwd")}</button>
      <span class="vtrack"><input class="vscrub" id="vscrub" type="range" min="0" max="0" value="0" aria-label="回放位置" disabled><i class="vload" hidden></i></span>
      <span class="vtime" id="vtime"></span>
      <span class="vsel">${icon("chevD")}<select id="vrange" aria-label="回放范围">${RANGES.map(([k, t]) => `<option value="${k}">${t}</option>`).join("")}</select></span>
    </div>`;
  $("#vrange", v).addEventListener("change", (e) => setRange(c, e.target.value));
  $("#vplay", v).addEventListener("click", () => P?.toggle());
  $("#vback", v).addEventListener("click", () => P?.step(-1));
  $("#vfwd", v).addEventListener("click", () => P?.step(1));
  $("#vscrub", v).addEventListener("input", (e) => P?.seek(+e.target.value));
  $("#vimg", v).addEventListener("click", () => P?.toggle());
  liveStamp(c);
}

function liveStamp(c) {
  const t = $("#vtime");
  if (t) t.textContent = c.lastFrame ? `${offline(c) ? "最后画面" : "实时"} ${hm(c.lastFrame * 1000)}` : "";
}

/** Refresh the live picture (every minute while the camera page is open). */
export function refreshViewer() {
  const c = S.camId && S.byId.get(S.camId);
  if (!c || P || S.view !== "live") return;
  const img = $("#vimg");
  if (img) img.src = latestFrame(c.id);
  liveStamp(c);
  const lf = $("#kvFrame");
  if (lf && c.lastFrame) lf.textContent = hm(c.lastFrame * 1000);
}

let P = null;               // the playback in progress
export function stopPlayback() {
  P?.stop();
  P = null;
}

async function setRange(c, value) {
  stopPlayback();
  const img = $("#vimg"), scrub = $("#vscrub"), time = $("#vtime"), load = $(".vload"), play = $("#vplay");
  const ctrls = [play, scrub, $("#vback"), $("#vfwd")];
  const setPlay = (on) => {
    play.innerHTML = icon(on ? "pause" : "play");
    play.setAttribute("aria-label", on ? "暂停" : "播放");
  };
  if (value === "live") {
    ctrls.forEach((x) => { x.disabled = true; });
    scrub.max = "0";
    scrub.value = "0";
    scrub.style.setProperty("--p", "0%");
    load.hidden = true;
    setPlay(false);
    img.src = latestFrame(c.id);
    liveStamp(c);
    return;
  }
  const [pool, file] = value.split("/");
  const token = {};
  P = { token, stop() {}, toggle() {}, step() {}, seek() {} };
  time.textContent = "读取中…";
  let data;
  try {
    data = await (await fetch(`${DATA}/${c.id}/${pool}/${file}.json`, { cache: "no-cache" })).json();
  } catch {
    if (P?.token === token) time.textContent = "这段时间没有画面";
    return;
  }
  if (P?.token !== token) return;
  const all = (data.frames || [])
    .map((f) => (typeof f === "string"
      ? { ts: parseInt(f, 10), url: `${DATA}/${c.id}/${pool}/${f}` }
      : { ts: +f.ts, url: `${C.source}/${String(f.path).replace(/^\//, "")}` }))
    .filter((f) => f.ts)
    .sort((a, b) => a.ts - b.ts);
  const step = Math.max(1, Math.ceil(all.length / MAX_FRAMES));
  const frames = all.filter((_, i) => i % step === 0 || i === all.length - 1);
  if (!frames.length) { time.textContent = "这段时间没有画面"; return; }

  const loaded = new Array(frames.length).fill(false);
  let alive = true, idx = -1, playing = true, timer = 0, next = 0, count = 0;
  load.hidden = false;
  load.style.width = "0%";
  scrub.max = String(frames.length - 1);
  ctrls.forEach((x) => { x.disabled = false; });
  const show = (i) => {
    idx = i;
    img.src = frames[i].url;
    time.textContent = hm(frames[i].ts * 1000);
    scrub.value = String(i);
    scrub.style.setProperty("--p", `${(i / Math.max(1, frames.length - 1)) * 100}%`);
  };
  const nearest = (i) => { let k = i; while (k > 0 && !loaded[k]) k--; return loaded[k] ? k : -1; };
  const worker = async () => {
    while (alive && next < frames.length) {
      const i = next++;
      const im = new Image();
      im.src = frames[i].url;
      try { await im.decode(); loaded[i] = true; } catch { /* skip */ }
      count++;
      load.style.width = `${(count / frames.length) * 100}%`;
      if (count === frames.length) setTimeout(() => { load.hidden = true; }, 400);
    }
  };
  for (let k = 0; k < 4; k++) worker();
  const tick = () => {
    if (!alive) return;
    let wait = 125;
    if (playing) {
      const j = idx + 1 >= frames.length ? 0 : idx + 1;
      if (loaded[j]) { show(j); if (j === frames.length - 1) wait = 1200; }
      else if (count >= frames.length) idx = j;      // a frame that failed: skip it
    }
    timer = setTimeout(tick, wait);
  };
  P = {
    token,
    stop() { alive = false; clearTimeout(timer); },
    toggle() { playing = !playing; setPlay(playing); },
    step(d) {
      playing = false; setPlay(false);
      let k = idx;
      do { k = (k + d + frames.length) % frames.length; } while (!loaded[k] && k !== idx);
      if (loaded[k]) show(k);
    },
    seek(i) { playing = false; setPlay(false); const k = nearest(i); if (k >= 0) show(k); },
  };
  setPlay(true);
  tick();
}

function histCard(v) {
  return `<a class="hcard" href="#/v/${encodeURIComponent(v.id)}">
    <span class="thumb"><img loading="lazy" src="${MEDIA}${v.poster_small || v.poster}" alt=""></span>
    <span class="nm">${esc(mdOf(v.day))} ${hm(v.start)}–${hm(v.end)}</span>
    <span class="meta">${v.format === "wide" ? "宽幅" : KIND[v.kind] || ""} · ${Math.round(v.duration_s)} 秒</span>
  </a>`;
}

function renderHist(id, all) {
  const box = $("#hist");
  if (!box || S.camId !== id) return;
  const list = hist.get(id);
  $("#histN").textContent = list?.length ? String(list.length) : "";
  if (!list) { box.innerHTML = '<p class="quiet">读取中…</p>'; return; }
  if (!list.length) { box.innerHTML = '<p class="quiet">这台摄像头还没有回放。</p>'; return; }
  S.list = list;
  const shown = all ? list : list.slice(0, HIST_SHOWN);
  box.innerHTML = `<div class="hgrid">${shown.map(histCard).join("")}</div>
    <div class="iacts">
      ${shown.length < list.length ? `<button class="btn" type="button" id="histAll">显示全部 ${list.length} 段</button>` : ""}
      <a class="btn" href="#/replays?camera=${encodeURIComponent(id)}">在回放里看</a>
    </div>`;
  $("#histAll", box)?.addEventListener("click", () => renderHist(id, true));
}

async function loadHist(id) {
  try {
    const { items } = await getPage(`/clips?camera=${encodeURIComponent(id)}&limit=300`);
    hist.set(id, items);
  } catch {
    hist.set(id, []);
  }
  renderHist(id);
}

/** Replays changed (one deleted or hidden): forget the cached lists. */
export function clearHist() {
  hist.clear();
  if (S.view === "live" && S.camId) loadHist(S.camId);
}

function kv(label, value, id) {
  return value ? `<div><dt>${label}</dt><dd${id ? ` id="${id}"` : ""}>${value}</dd></div>` : "";
}

// ------------------------------------------------------------------ nearby cameras

const SAME_SITE_KM = 0.15;  // closer than this: the same mast or roof
const NEAR_SHOWN = 4;
const NEAR_MAX_KM = 30;

function kmBetween(a, b) {
  const r = Math.PI / 180;
  const h = Math.sin(((b.lat - a.lat) * r) / 2) ** 2
    + Math.cos(a.lat * r) * Math.cos(b.lat * r) * Math.sin(((b.lon - a.lon) * r) / 2) ** 2;
  return 12742 * Math.asin(Math.sqrt(h));
}

/** Cameras near c, nearest first: every one at the same spot (a mast often carries two to
 *  four, facing different ways, and their map arrows sit on top of each other), then the
 *  nearest others that are online, up to NEAR_SHOWN in all. */
function nearbyCams(c) {
  const all = S.cams.filter((o) => o.id !== c.id)
    .map((o) => ({ c: o, km: kmBetween(c, o) }))
    .filter((x) => x.km <= NEAR_MAX_KM)
    .sort((a, b) => a.km - b.km);
  const same = all.filter((x) => x.km < SAME_SITE_KM);
  const rest = all.filter((x) => x.km >= SAME_SITE_KM && !offline(x.c));
  return [...same, ...rest.slice(0, Math.max(0, NEAR_SHOWN - same.length))];
}

const distLabel = (km) => (km < SAME_SITE_KM ? "同一位置"
  : km < 1 ? `${Math.round(km * 100) * 10} 米`
  : `${km < 10 ? km.toFixed(1) : Math.round(km)} 公里`);

function nearCard({ c, km }) {
  const off = offline(c);
  const rec = recordingNow().some((x) => x.id === c.id);
  const meta = [distLabel(km), c.az != null ? `朝${compass(c.az)}` : "", off ? "离线" : ""].filter(Boolean).join(" · ");
  return `<a class="ccard${off ? " off" : ""}" href="#/cam/${encodeURIComponent(c.id)}">
    <span class="thumb"><img loading="lazy" src="${latestThumb(c.id)}" alt="">${rec ? '<span class="rec-tag">录制中</span>' : ""}</span>
    <span class="nm">${esc(c.name)}</span>
    <span class="meta">${esc(meta)}</span>
  </a>`;
}

function nearbyBox(c) {
  const near = nearbyCams(c);
  return near.length ? `<section class="isec">
      <h3 class="isec-h">附近摄像头</h3>
      <div class="hgrid">${near.map(nearCard).join("")}</div>
    </section>` : "";
}

function renderCamPanel(c) {
  const p = $("#panel");
  const off = offline(c);
  p.innerHTML = `
    <section class="isec">
      <h3 class="isec-h">属性</h3>
      <dl class="kv">
        ${kv("状态", `<i class="dot ${off ? "off" : "on"}"></i>${off ? "已离线" : "在线"}`)}
        ${kv(off ? "最后画面" : "最新画面", c.lastFrame ? hm(c.lastFrame * 1000) : "", "kvFrame")}
        ${kv("地区", esc(countyName(c.county)))}
        ${kv("海拔", c.elev != null ? `${Math.round(c.elev).toLocaleString("zh-CN")} 米` : "")}
        ${kv("朝向", c.az != null ? `${compass(c.az)} ${Math.round(c.az)}°` : "")}
        ${kv("视角", c.fov != null ? `${Math.round(c.fov)}°` : "")}
      </dl>
    </section>
    ${nearbyBox(c)}
    <section class="isec" id="followBox">${followBox(c)}</section>
    <section class="isec">
      <h3 class="isec-h">历史回放 <span class="n" id="histN"></span></h3>
      <div id="hist"></div>
    </section>
    <p class="credit">画面来自 ALERTCalifornia | UC San Diego</p>`;
  p.scrollTop = 0;
  $("#followBox").hidden = !$("#followBox").innerHTML.trim();
  wireFollowBox(c);
  renderHist(c.id);
  loadHist(c.id);
}

function renderCamMissing() {
  $("#panel").innerHTML = `<div class="iempty"><h2>没有这台摄像头</h2>
    <p>${S.camError ? "摄像头列表还没读到。" : "它可能下线了，或者换了编号。"}</p></div>`;
  $("#viewer").innerHTML = "";
}

// ------------------------------------------------------------------ follow box (admin)

function followBox(c) {
  if (!S.hasApi) return "";
  const f = S.followById.get(c.id);
  const st = followLive().find((x) => x.id === c.id);
  if (!S.me.admin) {
    return f ? `<h3 class="isec-h">关注</h3><p class="fol-note">${followSub(f, st)}</p>` : "";
  }
  if (!f) {
    return `<h3 class="isec-h">关注</h3>
      <button class="btn primary wide" type="button" data-follow>${icon("plus")}关注这台</button>
      <p class="fol-help">关注后后台全天盯着它，天空有看头时自动录，平淡的片段自动丢掉；日出日落窗口必录。</p>`;
  }
  return `<h3 class="isec-h">关注 <span class="n">关注中</span></h3>
    <p class="fol-note">${followSub(f, st)}</p>
    <div class="iacts"><a class="btn" href="#/follows">设置和动态</a>
    <button class="btn" type="button" data-unfollow>取消关注</button></div>`;
}

function wireFollowBox(c) {
  const box = $("#followBox");
  if (!box) return;
  $("[data-follow]", box)?.addEventListener("click", async (e) => {
    e.currentTarget.disabled = true;
    try {
      await call("PUT", `/follows/${encodeURIComponent(c.id)}`, {});
      await loadFollows();
    } catch (err) { alert(`关注失败：${err.message}`); }
    refreshFollowBox();
    window.dispatchEvent(new Event("sky:follows"));
  });
  $("[data-unfollow]", box)?.addEventListener("click", async () => {
    if (!confirm(`不再关注 ${c.name}？已经存下的回放会保留。`)) return;
    try {
      await call("DELETE", `/follows/${encodeURIComponent(c.id)}`);
      await loadFollows();
    } catch (err) { alert(`取消失败：${err.message}`); }
    refreshFollowBox();
    window.dispatchEvent(new Event("sky:follows"));
  });
}

export function refreshFollowBox() {
  const c = S.camId && S.byId.get(S.camId);
  const box = $("#followBox");
  if (!c || !box) return;
  box.innerHTML = followBox(c);
  box.hidden = !box.innerHTML.trim();
  wireFollowBox(c);
}

// ------------------------------------------------------------------ route

/** Show the live page: the map and list, or (camId) a camera's page. `at` centres the map
 *  on a camera ("在地图上显示"). */
export function showLive(camId, at) {
  const changed = camId !== S.camId;
  S.camId = camId;
  const viewer = $("#viewer");
  const mapWrap = $("#live .map-wrap");
  if (camId) {
    const c = S.byId.get(camId);
    viewer.hidden = false;
    mapWrap.hidden = true;
    if (!c) { $("#liveBar").innerHTML = camBar(null); L.bar = ""; renderCamMissing(); return; }
    renderBar(c);
    if (changed || !$("#vimg")) { stopPlayback(); renderViewer(c); }
    renderCamPanel(c);
    return;
  }
  stopPlayback();
  viewer.hidden = true;
  viewer.innerHTML = "";
  mapWrap.hidden = false;
  renderBar("list");
  requestAnimationFrame(() => L.map?.resize());
  renderPanelList();
  if (at) {
    if (L.map) focusCam(at);
    else L.focus = at;
  }
}

/** Data changed (cameras, replays, recording status): redraw what's on screen. */
export function refreshLive() {
  drawLiveMap();
  if (S.view !== "live") return;
  if (S.camId) refreshFollowBox();
  else { renderBar("list"); renderList(false); }
}

document.addEventListener("keydown", (e) => {
  if (S.view !== "live" || !S.camId || !P || !$("#player").hidden) return;
  if (e.target.closest?.("input, select, textarea, button")) return;
  if (e.key === " ") { e.preventDefault(); P.toggle(); }
  if (e.key === "ArrowLeft") { e.preventDefault(); P.step(-1); }
  if (e.key === "ArrowRight") { e.preventDefault(); P.step(1); }
});
