// Maps: the basemap (Google satellite, or a vector map that follows the light / dark theme),
// ALERTCalifornia-style camera arrows, and the cameras' viewsheds. The live page and the
// replays page each have their own map; the basemap and the viewshed switch are shared.

import { C, $, getJSON } from "./core.js";
import { icon } from "./icons.js";

const STYLES = {
  dark: "https://tiles.openfreemap.org/styles/dark",
  light: "https://tiles.openfreemap.org/styles/positron",
};
const GKEY = C.googleMapsKey || "";
const GTILE = "https://tile.googleapis.com";
const BASE_PREF = "sky.basemap";
const SESSION_CACHE = "sky.gsession";
const VIEW_PREF = "sky.viewshed";
export const CA_BOUNDS = [[-124.5, 32.4], [-114.1, 42.1]];

const maps = [];            // every map made by makeMap, for basemap / theme switches
let base = GKEY && localStorage.getItem(BASE_PREF) === "satellite" ? "satellite" : "map";
let gSession = null;
let viewOn = localStorage.getItem(VIEW_PREF) === "1";

export const theme = () => document.documentElement.dataset.theme === "light" ? "light" : "dark";

// ------------------------------------------------------------------ Google satellite

/** One Map Tiles API session (satellite with roads and Chinese labels). Sessions last two
 *  weeks and can be shared, so it's kept in localStorage instead of made per page load. */
async function googleSession() {
  const tag = GKEY.slice(-6);
  try {
    const c = JSON.parse(localStorage.getItem(SESSION_CACHE) || "null");
    if (c && c.tag === tag && c.expiry * 1000 > Date.now() + 86400000) return c.session;
  } catch { /* ignore */ }
  const r = await fetch(`${GTILE}/v1/createSession?key=${encodeURIComponent(GKEY)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mapType: "satellite", language: "zh-CN", region: "US", layerTypes: ["layerRoadmap"] }),
  });
  if (!r.ok) {
    let msg = `Google 返回 ${r.status}`;
    try { msg += `：${(await r.json()).error?.message || ""}`; } catch { /* ignore */ }
    throw new Error(msg);
  }
  const d = await r.json();
  localStorage.setItem(SESSION_CACHE, JSON.stringify({ session: d.session, expiry: +d.expiry, tag }));
  return d.session;
}

function googleStyle() {
  const q = `session=${encodeURIComponent(gSession)}&key=${encodeURIComponent(GKEY)}`;
  return {
    version: 8,
    glyphs: "https://tiles.openfreemap.org/fonts/{fontstack}/{range}.pbf",
    sources: { google: { type: "raster", tiles: [`${GTILE}/v1/2dtiles/{z}/{x}/{y}?${q}`], tileSize: 256, maxzoom: 20 } },
    layers: [
      { id: "bg", type: "background", paint: { "background-color": "#111" } },
      { id: "google", type: "raster", source: "google" },
    ],
  };
}

/** Google's required credits, laid out as Google Maps does: the "Google Maps" mark bottom left
 *  (the text form, which the Map Tiles policy accepts in place of the logo) and the current
 *  viewport's copyright in full, in a thin strip at the bottom-right edge. */
class GoogleAttribution {
  onAdd(map) {
    this.mark = document.createElement("div");
    this.mark.className = "maplibregl-ctrl g-mark";
    this.mark.setAttribute("role", "img");
    this.mark.setAttribute("aria-label", "Google Maps");
    this.mark.textContent = "Google Maps";
    map.getContainer().querySelector(".maplibregl-ctrl-bottom-left").append(this.mark);
    this.el = document.createElement("div");
    this.el.className = "maplibregl-ctrl g-copy";
    return this.el;
  }
  onRemove() { this.el.remove(); this.mark.remove(); }
  set(text) { this.el.textContent = text; }
}

function updateCopyright(m) {
  clearTimeout(m.copyTimer);
  m.copyTimer = setTimeout(async () => {
    if (base !== "satellite" || !m.gAttr) return;
    const b = m.map.getBounds();
    const lat = (v) => Math.max(-85, Math.min(85, v)).toFixed(4);
    const lon = (v) => (((((v + 180) % 360) + 360) % 360) - 180).toFixed(4);
    const q = new URLSearchParams({
      session: gSession, key: GKEY, zoom: String(Math.round(m.map.getZoom())),
      north: lat(b.getNorth()), south: lat(b.getSouth()), east: lon(b.getEast()), west: lon(b.getWest()),
    });
    try { m.gAttr?.set((await getJSON(`${GTILE}/tile/v1/viewport?${q}`)).copyright || ""); } catch { /* keep */ }
  }, 400);
}

// ------------------------------------------------------------------ map tools (top left)

/** Two capsules over the map: 地图 / 卫星 (when there's a Google key) and the 视域 switch,
 *  which draws every camera's viewshed. Both choices are shared by all maps and remembered. */
class MapTools {
  onAdd() {
    this.el = document.createElement("div");
    this.el.className = "maplibregl-ctrl map-tools";
    this.el.innerHTML = `${GKEY ? `<div class="cap seg" role="group" aria-label="底图">
        <button type="button" data-base="map">地图</button><button type="button" data-base="satellite">卫星</button></div>` : ""}
      <div class="cap"><button type="button" data-viewshed title="显示所有摄像头的视域">${icon("wedge")}视域</button></div>`;
    for (const b of this.el.querySelectorAll("[data-base]")) b.addEventListener("click", () => setBase(b.dataset.base));
    this.el.querySelector("[data-viewshed]").addEventListener("click", () => setViewshed(!viewOn));
    this.sync();
    return this.el;
  }
  onRemove() { this.el.remove(); }
  sync() {
    for (const b of this.el.querySelectorAll("[data-base]")) b.setAttribute("aria-pressed", String(b.dataset.base === base));
    this.el.querySelector("[data-viewshed]").setAttribute("aria-pressed", String(viewOn));
  }
}

export const viewshedOn = () => viewOn;

/** Turn every camera's viewshed on or off, on every map. */
export function setViewshed(on) {
  viewOn = on;
  localStorage.setItem(VIEW_PREF, on ? "1" : "0");
  for (const m of maps) { m.tools?.sync(); m.onViewshed?.(on); }
}

function note(m, text) {
  const wrap = m.map.getContainer().parentElement;
  let el = $(".map-note", wrap);
  if (!el) {
    el = document.createElement("p");
    el.className = "map-note";
    el.setAttribute("role", "status");
    wrap.appendChild(el);
  }
  el.textContent = text;
  el.hidden = false;
  clearTimeout(el.t);
  el.t = setTimeout(() => { el.hidden = true; }, 9000);
}

async function styleFor(next) {
  if (next !== "satellite") return STYLES[theme()];
  if (!gSession) gSession = await googleSession();
  return googleStyle();
}

export async function setBase(next) {
  if (next === base && maps.every((m) => m.base === next)) return;
  let style;
  try {
    style = await styleFor(next);
  } catch (e) {
    for (const m of maps) note(m, `卫星图打不开（${e.message}），继续用地图。`);
    return;
  }
  base = next;
  localStorage.setItem(BASE_PREF, next);
  for (const m of maps) {
    m.base = next;
    m.tools?.sync();
    m.map.setStyle(style, { diff: false });
  }
}

/** The theme changed: vector maps swap to the matching style. */
export function themeChanged() {
  for (const m of maps) if (m.base === "map") m.map.setStyle(STYLES[theme()], { diff: false });
}

// ------------------------------------------------------------------ camera arrows

const ARROW = { on: "#62c0ee", off: "#9a9ea6" };
const BLUE = "#62c0ee";

/** A navigation arrow like ALERTCalifornia's (pointing up, rotated by the camera's
 *  heading), drawn at 2x for sharp edges. */
function arrowImage(fill) {
  const w = 36, h = 56, k = 2;
  const cv = document.createElement("canvas");
  cv.width = w; cv.height = h;
  const g = cv.getContext("2d");
  g.lineJoin = "round";
  g.beginPath();
  g.moveTo(w / 2, 2 * k);
  g.lineTo(w - 2 * k, h - 3 * k);
  g.lineTo(w / 2, h - 9 * k);
  g.lineTo(2 * k, h - 3 * k);
  g.closePath();
  g.fillStyle = fill;
  g.fill();
  g.lineWidth = 1.4 * k;
  g.strokeStyle = "#2b2b2b";
  g.stroke();
  return { width: w, height: h, data: new Uint8Array(g.getImageData(0, 0, w, h).data.buffer) };
}

function addArrows(map, b) {
  // the picked camera's arrow is in the page's ink: white on dark maps, near-black on light
  const hit = b === "satellite" || theme() === "dark" ? "#ffffff" : "#1d1d1f";
  for (const [k, fill] of Object.entries({ ...ARROW, hit })) {
    const id = `arrow-${k}`;
    if (!map.hasImage(id)) map.addImage(id, arrowImage(fill), { pixelRatio: 2 });
  }
}

/** Layout for an arrow symbol layer; `image` is an expression picking arrow-on/off/hit. */
export function arrowLayout(image) {
  return {
    "icon-image": image,
    "icon-rotate": ["coalesce", ["get", "az"], 0],
    "icon-rotation-alignment": "map",
    "icon-allow-overlap": true,
    "icon-ignore-placement": true,
    "icon-size": ["interpolate", ["linear"], ["zoom"], 4, 0.62, 7, 0.82, 10, 1],
  };
}

const EMPTY = { type: "FeatureCollection", features: [] };

/** The camera's field of view as a sector (ALERTCalifornia's "viewshed") and its centre line,
 *  using the published view edges (they reach ~30 km). Null without a known view. */
function sector(c) {
  if (!c || !c.fovL || !c.fovR || c.az == null || c.fov == null) return null;
  const R = 6371e3, rad = Math.PI / 180;
  const dist = (p) => {
    const dLat = (p[1] - c.lat) * rad, dLon = (p[0] - c.lon) * rad * Math.cos(c.lat * rad);
    return Math.hypot(dLat, dLon) * R;
  };
  const d = (dist(c.fovL) + dist(c.fovR)) / 2;
  const at = (bearing) => {
    const b = bearing * rad;
    return [c.lon + ((d * Math.sin(b)) / (R * Math.cos(c.lat * rad))) / rad, c.lat + ((d * Math.cos(b)) / R) / rad];
  };
  const ring = [[c.lon, c.lat]];
  for (let i = 0; i <= 24; i++) ring.push(at(c.az - c.fov / 2 + (c.fov * i) / 24));
  ring.push([c.lon, c.lat]);
  return { ring, axis: [[c.lon, c.lat], at(c.az)] };
}

/** One camera's viewshed with its centre line (the picked camera). */
export function viewshed(c) {
  const s = sector(c);
  if (!s) return EMPTY;
  return {
    type: "FeatureCollection",
    features: [
      { type: "Feature", properties: { part: "area" }, geometry: { type: "Polygon", coordinates: [s.ring] } },
      { type: "Feature", properties: { part: "axis" }, geometry: { type: "LineString", coordinates: s.axis } },
    ],
  };
}

/** Many cameras' viewsheds, areas only (the 视域 switch). */
export function viewsheds(cams) {
  const features = [];
  for (const c of cams) {
    const s = sector(c);
    if (s) features.push({ type: "Feature", properties: { part: "area" }, geometry: { type: "Polygon", coordinates: [s.ring] } });
  }
  return { type: "FeatureCollection", features };
}

/** Layers for a viewshed source: `strong` for the picked camera, faint for all of them. */
export function viewshedLayers(map, source, strong = true) {
  const area = ["==", ["get", "part"], "area"];
  map.addLayer({ id: `${source}-area`, type: "fill", source, filter: area,
    paint: { "fill-color": BLUE, "fill-opacity": strong ? 0.24
      : ["interpolate", ["linear"], ["zoom"], 5, 0.05, 8, 0.09, 11, 0.13] } });
  map.addLayer({ id: `${source}-edge`, type: "line", source, filter: area,
    paint: { "line-color": BLUE, "line-opacity": strong ? 0.8 : 0.28, "line-width": strong ? 1.2 : 0.6 } });
  if (strong) {
    map.addLayer({ id: `${source}-axis`, type: "line", source, filter: ["==", ["get", "part"], "axis"],
      paint: { "line-color": BLUE, "line-width": 2, "line-dasharray": [2, 1.5] } });
  }
}

// ------------------------------------------------------------------ making a map

function addRelief(map) {
  if (!map.getSource("ne2_shaded") || map.getLayer("relief")) return;
  const light = theme() === "light";
  const below = map.getLayer("water") ? "water" : undefined;
  map.addLayer({
    id: "relief", type: "raster", source: "ne2_shaded",
    paint: {
      "raster-saturation": -1, "raster-contrast": light ? 0.05 : 0.15,
      "raster-brightness-max": light ? 1 : 0.5, "raster-brightness-min": light ? 0.25 : 0,
      "raster-opacity": ["interpolate", ["linear"], ["zoom"], 4, light ? 0.35 : 0.5, 8, 0.25, 10, 0],
    },
  }, below);
}

/** A map in `container`. `overlays(map)` adds the page's sources and layers; it runs again
 *  whenever the basemap changes (setStyle wipes them). `onViewshed(on)` runs when the 视域
 *  switch flips. Resolves once the first style is up. */
export async function makeMap(container, overlays, onViewshed) {
  let style;
  try {
    style = await styleFor(base);
  } catch (e) {
    base = "map";
    style = STYLES[theme()];
    setTimeout(() => m && note(m, `卫星图打不开（${e.message}），先用地图。`), 500);
  }
  const map = new maplibregl.Map({
    container, style, bounds: CA_BOUNDS, fitBoundsOptions: { padding: 12 },
    minZoom: 4, maxZoom: 18, attributionControl: false, dragRotate: false, pitchWithRotate: false,
  });
  const m = { map, base, tools: null, onViewshed, gAttr: null, osmAttr: null, copyTimer: 0 };
  maps.push(m);
  map.touchZoomRotate.disableRotation();
  // follow the container's size; a map made while hidden frames California once it shows
  const sized = () => container.clientWidth > 40 && container.clientHeight > 40;
  let framed = sized();
  map.on("movestart", () => { framed = true; });     // someone already chose a view
  new ResizeObserver(() => {
    if (!sized()) return;
    map.resize();
    if (!framed) { framed = true; map.fitBounds(CA_BOUNDS, { padding: 12, duration: 0 }); }
  }).observe(container);
  map.on("styleimagemissing", (e) => {
    if (!map.hasImage(e.id)) map.addImage(e.id, { width: 1, height: 1, data: new Uint8Array(4) });
  });
  m.tools = new MapTools();
  map.addControl(m.tools, "top-left");
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "bottom-right");
  map.on("moveend", () => { if (m.base === "satellite") updateCopyright(m); });
  let ready;
  const first = new Promise((r) => { ready = r; });
  map.on("style.load", () => {
    container.parentElement.dataset.base = m.base;
    map.setMaxZoom(m.base === "satellite" ? 18 : 15);
    if (m.base === "map") addRelief(map);
    addArrows(map, m.base);
    overlays(map);
    // attribution: Google's own mark on satellite, OpenStreetMap's otherwise
    if (m.base === "satellite") {
      if (m.osmAttr) { map.removeControl(m.osmAttr); m.osmAttr = null; }
      if (!m.gAttr) {
        m.gAttr = new GoogleAttribution();
        map.addControl(m.gAttr, "bottom-right");
        m.gAttr.el.parentElement.append(m.gAttr.el);      // under the zoom buttons, on the edge
      }
      updateCopyright(m);
    } else {
      if (m.gAttr) { map.removeControl(m.gAttr); m.gAttr = null; }
      if (!m.osmAttr) { m.osmAttr = new maplibregl.AttributionControl({ compact: true }); map.addControl(m.osmAttr, "bottom-right"); }
      // start folded to the (i) button: MapLibre unfolds it once the sources' credits arrive
      map.once("idle", () => {
        const a = map.getContainer().querySelector(".maplibregl-ctrl-attrib");
        a?.classList.remove("maplibregl-compact-show");
        a?.removeAttribute("open");
      });
    }
    ready(map);
  });
  return first;
}

/** Bounds of the visible map as "west,south,east,north" for the API. */
export function bboxOf(map) {
  const b = map.getBounds();
  return [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()].map((v) => v.toFixed(4)).join(",");
}
