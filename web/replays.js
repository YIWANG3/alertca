// 回放: every replay, in four views: 平铺 (a paged gallery), 按日期 (grouped by day), 按地点
// (grouped by county; with a county picked, by camera), and 地图 (cameras with replays; the list
// beside the map follows it). Filters live in the URL, e.g. #/replays?view=date&kind=sunset.

import {
  $, $$, API, MEDIA, KIND, SOURCE, S, esc, hm, mdOf, ymd, daysAgo, countyName, clipCounty,
  getJSON, getPage, loadFacets, REDUCED, F,
} from "./core.js";
import { makeMap, arrowLayout, bboxOf, viewsheds, viewshedLayers, viewshedOn, theme } from "./map.js";
import { icon } from "./icons.js";

const PER = 24;             // replays per page in the gallery
const PER_SIDE = 12;        // in the list beside the map
const GROUPS = {            // grouped views: groups per page, replays shown per group
  date: { by: "day", limit: 4, per: 100 },
  place: { by: "county", limit: 6, per: 10 },
  camera: { by: "camera", limit: 8, per: 10 },
};
const VIEWS = [["grid", "平铺", "grid"], ["date", "按日期", "calendar"], ["place", "按地点", "pin"], ["map", "地图", "map"]];
const KINDS = [["sunrise", "日出"], ["sunset", "日落"], ["day", "白天"]];
const DEFAULTS = { view: "grid", q: "", when: "", day: "", county: "", source: "", kind: "", camera: "", starred: "", sort: "new", page: "1" };
const FILTER_PREF = "sky.rfilters";
const R = {
  f: { ...DEFAULTS }, map: null, cams: [], key: "", sideKey: "", sidePage: 1, tip: null,
  showFilters: localStorage.getItem(FILTER_PREF) !== "0",
};

// ------------------------------------------------------------------ filters <-> URL / API

function parse(query) {
  const p = new URLSearchParams(query || "");
  const f = { ...DEFAULTS };
  for (const k of Object.keys(DEFAULTS)) if (p.has(k)) f[k] = p.get(k);
  if (!VIEWS.some(([v]) => v === f.view)) f.view = "grid";
  if (!KINDS.some(([k]) => k === f.kind)) f.kind = "";     // e.g. an old link's kind=wide
  return f;
}

function hashOf(f) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(f)) if (v && v !== DEFAULTS[k]) p.set(k, v);
  const q = p.toString();
  return `#/replays${q ? `?${q}` : ""}`;
}

function range(f) {
  const today = ymd(Date.now());
  if (f.when === "today") return [today, today];
  if (f.when === "yesterday") return [daysAgo(1), daysAgo(1)];
  if (f.when === "7") return [daysAgo(6), ""];
  if (f.when === "30") return [daysAgo(29), ""];
  if (f.when === "day" && f.day) return [f.day, f.day];
  return ["", ""];
}

function apiQuery(f, extra = {}) {
  const p = new URLSearchParams();
  if (f.q) p.set("q", f.q);
  if (f.county) p.set("county", f.county);
  if (f.source) p.set("source", f.source);
  if (f.kind) p.set("kind", f.kind);
  if (f.camera) p.set("camera", f.camera);
  if (f.starred) p.set("starred", "true");
  const [since, until] = range(f);
  if (since) p.set("since", since);
  if (until) p.set("until", until);
  for (const [k, v] of Object.entries(extra)) if (v !== "" && v != null) p.set(k, v);
  return p.toString();
}

const FILTER_KEYS = ["q", "when", "county", "source", "kind", "camera", "starred"];
const nFilters = (f) => FILTER_KEYS.filter((k) => f[k]).length;

/** A filter changed: update the URL without a history entry, then reload. */
function change(patch, keepPage = false) {
  Object.assign(R.f, patch);
  if (!keepPage) R.f.page = "1";
  history.replaceState(null, "", hashOf(R.f));
  S.back = hashOf(R.f);
  R.sidePage = 1;
  sync();
  load();
}

/** The sidebar's 地区 list: show this county's replays in the current view. */
export function openPlace(county) {
  if (S.view === "replays") change({ county: R.f.county === county ? "" : county, camera: "" });
  else location.hash = hashOf({ ...DEFAULTS, county });
}

const camName = (id) => S.byId.get(id)?.name || R.cams.find((c) => c.camera_id === id)?.camera || id;

// ------------------------------------------------------------------ toolbar + filter row

function toolbar() {
  return `<div class="tb-title"><h1 id="rTitle">回放</h1><p class="tb-sub" id="rtotal" aria-live="polite"></p></div>
    <div class="tb-tools">
      <div class="cap seg" role="group" aria-label="视图">
        ${VIEWS.map(([v, t, ic]) => `<button type="button" data-view="${v}" title="${t}">${icon(ic)}<span>${t}</span></button>`).join("")}
      </div>
      <label class="cap search">${icon("search")}<input id="rq" type="search" placeholder="搜索摄像头" aria-label="搜索摄像头"></label>
      <div class="cap">
        <button class="icb" type="button" id="rsort"></button>
        <button class="icb" type="button" id="rfilt" aria-controls="rfilters" title="筛选">${icon("filter")}<i class="badge" id="rfiltN" hidden></i></button>
      </div>
    </div>`;
}

const fsel = (id, label, ic, opts) => `<span class="fsel" id="${id}Box">${ic ? icon(ic) : ""}
  <select id="${id}" aria-label="${label}">${opts.map(([v, t]) => `<option value="${esc(v)}">${esc(t)}</option>`).join("")}</select>${icon("chevD", "dd")}</span>`;

function filterRow() {
  return `${fsel("rwhen", "时间", "calendar", [["", "全部时间"], ["today", "今天"], ["yesterday", "昨天"], ["7", "最近 7 天"], ["30", "最近 30 天"], ["day", "指定日期…"]])}
    <span class="fsel fdate" id="rdayBox" hidden><input id="rday" type="date" aria-label="日期"></span>
    ${fsel("rcounty", "地区", "pin", [["", "全部地区"]])}
    ${fsel("rsource", "来源", "", [["", "全部来源"]])}
    <span class="fgap" aria-hidden="true"></span>
    <div class="chips" role="group" aria-label="类型">
      ${KINDS.map(([k, t]) => `<button class="chip" type="button" data-kind="${k}">${t}</button>`).join("")}
    </div>
    <button class="chip" type="button" id="rstar" hidden>${icon("star")}收藏</button>
    <span class="chip on rcam" id="rcam" hidden></span>
    <button class="tbtn" type="button" id="rclear" hidden>清除筛选</button>`;
}

function wire() {
  const bar = $("#rbar"), row = $("#rfilters");
  for (const b of $$("[data-view]", bar)) b.addEventListener("click", () => change({ view: b.dataset.view }));
  let t = 0;
  $("#rq", bar).addEventListener("input", (e) => { clearTimeout(t); t = setTimeout(() => change({ q: e.target.value.trim() }), 250); });
  $("#rsort", bar).addEventListener("click", () => change({ sort: R.f.sort === "old" ? "new" : "old" }));
  $("#rfilt", bar).addEventListener("click", () => {
    R.showFilters = !R.showFilters;
    localStorage.setItem(FILTER_PREF, R.showFilters ? "1" : "0");
    sync();
  });
  $("#rwhen", row).addEventListener("change", (e) => {
    const when = e.target.value;
    change({ when, day: when === "day" ? (R.f.day || ymd(Date.now())) : "" });
    if (when === "day") $("#rday").showPicker?.();
  });
  $("#rday", row).addEventListener("change", (e) => change({ day: e.target.value }));
  $("#rcounty", row).addEventListener("change", (e) => change({ county: e.target.value }));
  $("#rsource", row).addEventListener("change", (e) => change({ source: e.target.value }));
  for (const b of $$("[data-kind]", row)) b.addEventListener("click", () => change({ kind: R.f.kind === b.dataset.kind ? "" : b.dataset.kind }));
  $("#rstar", row).addEventListener("click", () => change({ starred: R.f.starred ? "" : "1" }));
  $("#rclear", row).addEventListener("click", () => clearFilters());
}

const clearFilters = () => change({ ...DEFAULTS, view: R.f.view, sort: R.f.sort });

function fillFacets() {
  const fc = S.facets;
  if (!fc || !$("#rcounty")) return;
  const opts = (rows, label, word) => [["", label], ...rows.filter((r) => r.value).map((r) => [r.value, `${word(r.value)}  ${r.n}`])];
  const put = (id, list) => {
    $(id).innerHTML = list.map(([v, t]) => `<option value="${esc(v)}">${esc(t)}</option>`).join("");
  };
  const counties = fc.county.filter((r) => r.value).sort((a, b) => countyName(a.value).localeCompare(countyName(b.value), "zh-CN"));
  put("#rcounty", opts(counties, "全部地区", countyName));
  put("#rsource", opts(fc.source, "全部来源", (v) => SOURCE[v] || v));
}

/** Show the filters as they are in R.f. */
function sync() {
  const f = R.f;
  for (const b of $$("[data-view]", $("#rbar"))) b.setAttribute("aria-pressed", String(b.dataset.view === f.view));
  const q = $("#rq");
  if (document.activeElement !== q) q.value = f.q;
  const sort = $("#rsort");
  sort.innerHTML = icon(f.sort === "old" ? "sortOld" : "sortNew");
  sort.title = f.sort === "old" ? "最早在前（点一下改成最新在前）" : "最新在前（点一下改成最早在前）";
  sort.setAttribute("aria-label", sort.title);
  const n = nFilters(f);
  const fb = $("#rfilt");
  fb.setAttribute("aria-expanded", String(R.showFilters));
  fb.setAttribute("aria-pressed", String(R.showFilters));
  $("#rfiltN").hidden = !n || R.showFilters;
  $("#rfiltN").textContent = String(n);
  $("#rfilters").hidden = !R.showFilters;

  $("#rwhen").value = f.when;
  $("#rdayBox").hidden = f.when !== "day";
  const day = $("#rday");
  day.value = f.day;
  day.max = ymd(Date.now());
  for (const [id, v] of [["#rwhen", f.when], ["#rcounty", f.county], ["#rsource", f.source]]) {
    const el = $(id);
    if (v && ![...el.options].some((o) => o.value === v)) el.add(new Option(id === "#rcounty" ? countyName(v) : SOURCE[v] || v, v));
    el.value = v;
    $(`${id}Box`).classList.toggle("on", !!v);
  }
  $("#rdayBox").classList.toggle("on", !!f.day);
  for (const b of $$("[data-kind]")) b.setAttribute("aria-pressed", String(b.dataset.kind === f.kind));
  const star = $("#rstar");
  star.hidden = !(S.facets?.starred || S.me.admin || f.starred);
  star.setAttribute("aria-pressed", String(!!f.starred));
  const cam = $("#rcam");
  cam.hidden = !f.camera;
  if (f.camera) {
    cam.innerHTML = `${icon("video")}${esc(camName(f.camera))}<button type="button" aria-label="不限摄像头">${icon("x")}</button>`;
    $("button", cam).addEventListener("click", () => change({ camera: "" }));
  }
  $("#rclear").hidden = !n;

  // title: 回放, or 回放 / 马林县 / 摄像头 when narrowed to a place
  const crumbs = [f.county ? countyName(f.county) : "", f.camera ? camName(f.camera) : ""].filter(Boolean);
  $("#rTitle").innerHTML = crumbs.length
    ? `<button type="button" class="crumb-home">回放</button>${crumbs.map((c) => `<span class="crumb-sep">/</span><span>${esc(c)}</span>`).join("")}`
    : "回放";
  $("#rTitle .crumb-home")?.addEventListener("click", () => change({ county: "", camera: "" }));

  const map = f.view === "map";
  $("#replays").classList.toggle("mapmode", map);
  $("#rside").hidden = !map;
  window.dispatchEvent(new CustomEvent("sky:replays", { detail: { ...f } }));
}

// ------------------------------------------------------------------ cards + pager

/** One replay. `ctx` drops what its group already says: the day (date view), the county
 *  (place view) or the camera (camera groups). */
function card(v, ctx = "grid") {
  const time = `${hm(v.start)}–${hm(v.end)}`;
  const nm = ctx === "camera" ? `${mdOf(v.day)} ${time}` : v.camera;
  const meta = ctx === "date" ? [clipCounty(v), time]
    : ctx === "place" ? [`${mdOf(v.day)} ${time}`]
      : ctx === "camera" ? [SOURCE[v.source] || ""]
        : [clipCounty(v), `${mdOf(v.day)} ${time}`];
  return `<a class="card" href="#/v/${encodeURIComponent(v.id)}" data-share="${MEDIA}${v.share || v.video}">
    <span class="thumb"><img loading="lazy" src="${MEDIA}${v.poster_small || v.poster}" alt="">
      <span class="b">${v.format === "wide" ? `${v.view_deg || 180}° 宽幅` : KIND[v.kind] || ""}</span>
      ${v.starred ? `<span class="star" aria-label="已收藏">${icon("star")}</span>` : ""}
      <span class="dur">${Math.round(v.duration_s)} 秒</span></span>
    <span class="nm">${esc(nm)}</span>
    <span class="meta">${esc(meta.filter(Boolean).join(" · "))}</span>
  </a>`;
}

function pager(page, pages, attr) {
  if (pages <= 1) return "";
  const nums = new Set([1, pages, page - 1, page, page + 1].filter((n) => n >= 1 && n <= pages));
  const list = [...nums].sort((a, b) => a - b);
  let html = `<button class="pg" type="button" ${attr}="${page - 1}" ${page <= 1 ? "disabled" : ""} aria-label="上一页">${icon("chevL")}</button>`;
  let last = 0;
  for (const n of list) {
    if (n - last > 1) html += '<span class="gap">…</span>';
    html += `<button class="pg" type="button" ${attr}="${n}" ${n === page ? 'aria-current="page"' : ""}>${n}</button>`;
    last = n;
  }
  html += `<button class="pg" type="button" ${attr}="${page + 1}" ${page >= pages ? "disabled" : ""} aria-label="下一页">${icon("chevR")}</button>`;
  return `<nav class="pager" aria-label="翻页">${html}</nav>`;
}

function emptyWords() {
  return S.facets?.total === 0
    ? `<div class="empty"><h2>还没有回放</h2><p>后台每次日出日落、每晚的全天扫描，还有关注的摄像头，天空好看时都会剪成延时放在这里。</p></div>`
    : `<div class="empty"><p>没有符合这些条件的回放。</p><button class="btn" type="button" data-clear>清除筛选</button></div>`;
}

function wirePreviews(root) {
  if (REDUCED) return;
  for (const a of $$(".card", root)) {
    a.addEventListener("pointerenter", (e) => {
      if (e.pointerType !== "mouse") return;
      const v = document.createElement("video");
      Object.assign(v, { src: a.dataset.share, muted: true, loop: true, playsInline: true });
      v.setAttribute("aria-hidden", "true");
      $(".thumb", a).insertBefore(v, $(".b", a));
      v.play().then(() => a.classList.add("playing")).catch(() => {});
    });
    a.addEventListener("pointerleave", () => {
      a.classList.remove("playing");
      $(".thumb video", a)?.remove();
    });
  }
}

/** Wire a freshly drawn page: pager, empty-state button, previews. */
function wireBody(box) {
  for (const b of $$("[data-page]", box)) {
    b.addEventListener("click", () => {
      change({ page: b.dataset.page }, true);
      $("#rbody").scrollTo({ top: 0, behavior: REDUCED ? "auto" : "smooth" });
    });
  }
  $("[data-clear]", box)?.addEventListener("click", clearFilters);
  wirePreviews(box);
}

function failed(box, key, e) {
  if (R.key === key) box.innerHTML = `<div class="empty"><p>回放读不出来（${esc(e.message)}）。</p></div>`;
}

const total = (n) => `${n.toLocaleString("zh-CN")} 段`;

// ------------------------------------------------------------------ 平铺

async function loadGrid() {
  const f = R.f;
  const page = Math.max(1, +f.page || 1);
  const key = `grid|${apiQuery(f)}|${f.sort}|${page}`;
  if (key === R.key) return;
  R.key = key;
  const box = $("#rbody");
  box.setAttribute("aria-busy", "true");
  let res;
  try {
    res = await getPage(`/clips?${apiQuery(f, { limit: PER, offset: (page - 1) * PER, sort: f.sort })}`);
  } catch (e) { failed(box, key, e); return; }
  if (R.key !== key) return;
  box.removeAttribute("aria-busy");
  S.list = res.items;
  const pages = Math.max(1, Math.ceil(res.total / PER));
  $("#rtotal").textContent = res.total ? `${total(res.total)}${pages > 1 ? ` · 第 ${page} / ${pages} 页` : ""}` : "";
  if (page > pages && res.total) { change({ page: String(pages) }, true); return; }
  box.innerHTML = res.items.length
    ? `<div class="rpage"><div class="gallery">${res.items.map((v) => card(v)).join("")}</div>${pager(page, pages, "data-page")}</div>`
    : emptyWords();
  wireBody(box);
}

// ------------------------------------------------------------------ 按日期 / 按地点

function groupHead(mode, g) {
  if (mode === "date") {
    const kinds = g.items.length === g.n
      ? Object.entries(g.items.reduce((m, v) => {
        const k = v.format === "wide" ? "宽幅" : KIND[v.kind] || "其他";
        m[k] = (m[k] || 0) + 1;
        return m;
      }, {})).map(([k, n]) => `${k} ${n}`).join(" · ")
      : "";
    const d = new Date(Date.parse(`${g.k}T12:00:00Z`));
    const rel = g.k === ymd(Date.now()) ? "今天" : g.k === daysAgo(1) ? "昨天" : F.wd.format(d);
    return `<h2>${esc(mdOf(g.k))}<small>${rel}</small></h2>
      <span class="n">${total(g.n)}${kinds ? ` · ${kinds}` : ""}</span>
      ${g.n > g.items.length ? `<button class="tbtn" type="button" data-day="${esc(g.k)}">这天全部 ${icon("chevR")}</button>` : ""}`;
  }
  const span = g.first_day === g.last_day ? mdOf(g.last_day) : `${mdOf(g.first_day)} – ${mdOf(g.last_day)}`;
  if (mode === "camera") {
    return `<h2>${esc(g.camera || g.k)}</h2>
      <span class="n">${total(g.n)} · ${span}</span>
      <a class="tbtn" href="#/cam/${encodeURIComponent(g.k)}">看这台摄像头 ${icon("chevR")}</a>`;
  }
  return `<h2>${esc(countyName(g.k) || "其他地方")}</h2>
    <span class="n">${total(g.n)} · ${g.cameras} 台摄像头 · ${span}</span>
    ${g.k ? `<button class="tbtn" type="button" data-county="${esc(g.k)}">${g.n > g.items.length ? `全部 ${g.n} 段` : "按摄像头看"} ${icon("chevR")}</button>` : ""}`;
}

async function loadGroups() {
  const f = R.f;
  // 按地点 with a county picked lists that county's cameras
  const mode = f.view === "place" && (f.county || f.camera) ? "camera" : f.view;
  const G = GROUPS[mode];
  const page = Math.max(1, +f.page || 1);
  const key = `${mode}|${apiQuery(f)}|${f.sort}|${page}`;
  if (key === R.key) return;
  R.key = key;
  const box = $("#rbody");
  box.setAttribute("aria-busy", "true");
  let res;
  try {
    res = await getJSON(`${API}/clips/groups?${apiQuery(f, { by: G.by, per: G.per, limit: G.limit, offset: (page - 1) * G.limit, sort: f.sort })}`);
  } catch (e) { failed(box, key, e); return; }
  if (R.key !== key) return;
  box.removeAttribute("aria-busy");
  S.list = res.groups.flatMap((g) => g.items);
  const pages = Math.max(1, Math.ceil(res.total / G.limit));
  const unit = { date: "天", place: "个地区", camera: "台摄像头" }[mode];
  const n = res.groups.reduce((a, g) => a + g.n, 0);
  $("#rtotal").textContent = res.total ? `${res.total} ${unit}${pages > 1 ? ` · 第 ${page} / ${pages} 页` : ` · ${total(n)}`}` : "";
  if (page > pages && res.total) { change({ page: String(pages) }, true); return; }
  const ctx = mode === "date" ? "date" : mode === "camera" ? "camera" : "place";
  box.innerHTML = res.groups.length
    ? `<div class="rpage">${res.groups.map((g) => `<section class="grp">
        <header class="grp-h">${groupHead(mode, g)}</header>
        <div class="gallery">${g.items.map((v) => card(v, ctx)).join("")}</div>
      </section>`).join("")}${pager(page, pages, "data-page")}</div>`
    : emptyWords();
  for (const b of $$("[data-county]", box)) b.addEventListener("click", () => change({ county: b.dataset.county }));
  for (const b of $$("[data-day]", box)) b.addEventListener("click", () => change({ view: "grid", when: "day", day: b.dataset.day }));
  wireBody(box);
}

// ------------------------------------------------------------------ 地图

function camGeo() {
  return {
    type: "FeatureCollection",
    features: R.cams.filter((r) => r.lat != null && r.lon != null).map((r) => ({
      type: "Feature", geometry: { type: "Point", coordinates: [r.lon, r.lat] },
      properties: { id: r.camera_id, name: r.camera, n: r.n, az: S.byId.get(r.camera_id)?.az ?? 0, sel: r.camera_id === R.f.camera },
    })),
  };
}

function viewGeo() {
  if (!viewshedOn()) return { type: "FeatureCollection", features: [] };
  return viewsheds(R.cams.map((r) => S.byId.get(r.camera_id)).filter(Boolean));
}

function overlays(map) {
  const dark = theme() === "dark" || map.getContainer().parentElement.dataset.base === "satellite";
  map.addSource("rviews", { type: "geojson", data: viewGeo() });
  viewshedLayers(map, "rviews", false);
  map.addSource("rcams", { type: "geojson", data: camGeo() });
  map.addLayer({
    id: "rcams", type: "symbol", source: "rcams",
    layout: {
      ...arrowLayout(["case", ["get", "sel"], "arrow-hit", "arrow-on"]),
      "text-field": ["to-string", ["get", "n"]], "text-size": 12, "text-offset": [1.05, 0],
      "text-anchor": "left", "text-allow-overlap": true, "text-ignore-placement": true,
      "text-font": ["Noto Sans Regular"],
    },
    paint: dark
      ? { "text-color": "#f2f2f2", "text-halo-color": "rgba(0,0,0,0.8)", "text-halo-width": 1.4 }
      : { "text-color": "#1d1d1f", "text-halo-color": "rgba(255,255,255,0.9)", "text-halo-width": 1.4 },
  });
}

async function ensureMap() {
  if (R.map) return R.map;
  R.map = await makeMap($("#rmap"), overlays, () => R.map?.getSource("rviews")?.setData(viewGeo()));
  const map = R.map;
  R.tip = new maplibregl.Popup({ closeButton: false, closeOnClick: false, className: "cam-tip", offset: 12 });
  map.on("mousemove", "rcams", (e) => {
    const p = e.features[0].properties;
    map.getCanvas().style.cursor = "pointer";
    R.tip.setLngLat(e.features[0].geometry.coordinates).setText(`${p.name}：${p.n} 段`).addTo(map);
  });
  map.on("mouseleave", "rcams", () => { map.getCanvas().style.cursor = ""; R.tip.remove(); });
  map.on("click", "rcams", (e) => {
    const id = e.features[0].properties.id;
    change({ camera: R.f.camera === id ? "" : id });
  });
  let t = 0;
  map.on("moveend", () => { clearTimeout(t); t = setTimeout(() => { R.sidePage = 1; loadSide(); }, 200); });
  return map;
}

async function loadMapView() {
  const f = R.f;
  const box = $("#rbody");
  if (!$("#rmap", box)) {
    // the map's element is kept between visits: MapLibre owns it
    box.innerHTML = "";
    box.appendChild(R.mapEl || (R.mapEl = Object.assign(document.createElement("div"), {
      className: "map-wrap", innerHTML: '<div id="rmap" class="map" role="application" aria-label="回放地图"></div>',
    })));
  }
  const key = `map|${apiQuery(f)}`;
  const map = await ensureMap();
  requestAnimationFrame(() => map.resize());
  if (key !== R.key) {
    R.key = key;
    try { R.cams = await getJSON(`${API}/clips/cameras?${apiQuery({ ...f, camera: "" })}`); } catch { R.cams = []; }
    if (R.key !== key) return;
    map.getSource("rcams")?.setData(camGeo());
    map.getSource("rviews")?.setData(viewGeo());
    sync();
  }
  loadSide();
}

async function loadSide() {
  if (R.f.view !== "map" || !R.map || S.view !== "replays") return;
  const f = R.f;
  const bbox = f.camera ? "" : bboxOf(R.map);
  const key = `${apiQuery(f, { bbox })}|${f.sort}|${R.sidePage}`;
  if (key === R.sideKey) return;
  R.sideKey = key;
  const side = $("#rside");
  let res;
  try {
    res = await getPage(`/clips?${apiQuery(f, { bbox, limit: PER_SIDE, offset: (R.sidePage - 1) * PER_SIDE, sort: f.sort })}`);
  } catch (e) {
    side.innerHTML = `<div class="iempty"><p>回放读不出来（${esc(e.message)}）。</p></div>`;
    return;
  }
  if (R.sideKey !== key) return;
  S.list = res.items;
  const all = R.cams.reduce((a, r) => a + r.n, 0);
  $("#rtotal").textContent = all ? `${total(all)} · ${R.cams.length} 台摄像头` : "";
  const pages = Math.max(1, Math.ceil(res.total / PER_SIDE));
  side.innerHTML = `<div class="insp-h"><h2>${f.camera ? esc(camName(f.camera)) : "地图范围内"}</h2><span class="n">${total(res.total)}</span></div>
    ${res.items.length ? `<div class="rlist">${res.items.map((v) => card(v, f.camera ? "camera" : "grid")).join("")}</div>` : '<p class="quiet">这一片没有回放，拖动或缩小地图看看。</p>'}
    ${pager(R.sidePage, pages, "data-side")}`;
  for (const b of $$("[data-side]", side)) {
    b.addEventListener("click", () => { R.sidePage = +b.dataset.side; loadSide(); side.scrollTop = 0; });
  }
  wirePreviews(side);
}

// ------------------------------------------------------------------ page

function load() {
  if (R.f.view === "map") loadMapView();
  else if (R.f.view === "grid") loadGrid();
  else loadGroups();
}

export function showReplays(query) {
  if (!$("#rbar .tb-tools")) {
    $("#rbar").innerHTML = toolbar();
    $("#rfilters").innerHTML = filterRow();
    wire();
    fillFacets();
  }
  const f = parse(query);
  if (f.view !== R.f.view) R.key = "";
  R.f = f;
  S.back = hashOf(R.f);
  sync();
  load();
}

/** New replays may have come in (or one was deleted): the next showReplays fetches again;
 *  the filter menus get the new counts now. */
export async function refreshReplays() {
  R.key = "";
  R.sideKey = "";
  await loadFacets();
  fillFacets();
  if ($("#rq")) sync();
}
