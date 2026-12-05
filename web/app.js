// Entry point: the sidebar (pages, counts, the 地区 list, theme, login, the sunrise/sunset
// clock), routing and refreshes.
//   #/                 实况: map + cameras in view      #/?at=<id>  the map centred on a camera
//   #/cam/<id>         a camera's page                  #/follows   关注
//   #/replays?<filter> 回放                             #/v/<id>    the player, over any page

import { currentEvent } from "./sun.js";
import {
  $, $$, C, BRAND, KIND, S, esc, hm, span, dayWord, call, offline, countyName,
  loadCams, loadMe, loadLive, loadFollows, loadClipCounts, loadFacets,
} from "./core.js";
import { themeChanged } from "./map.js";
import { initLive, showLive, refreshLive, refreshViewer, stopPlayback, clearHist } from "./live.js";
import { showReplays, refreshReplays, openPlace } from "./replays.js";
import { renderFollows, refreshFollows } from "./follows.js";
import { openPlayer, hidePlayer } from "./player.js";
import { icon } from "./icons.js";

const THEME_PREF = "sky.theme";
const PLACES_PREF = "sky.places";
let place = "";               // the county the replays page is narrowed to (lit in the 地区 list)

// ------------------------------------------------------------------ sidebar

function paintIcons(root = document) {
  for (const el of $$("[data-icon]", root)) el.innerHTML = icon(el.dataset.icon);
}

function renderSide() {
  const online = S.cams.filter((c) => !offline(c)).length;
  $("#brandName").textContent = BRAND;
  $("#brandSub").textContent = [C.region, online ? `${online.toLocaleString("zh-CN")} 台摄像头` : ""].filter(Boolean).join(" · ");
  const n = (id, v) => { $(id).textContent = v ? Number(v).toLocaleString("zh-CN") : ""; };
  n("#nLive", online);
  n("#nReplays", S.facets?.total);
  n("#nFollows", S.hasApi ? S.follows.length : 0);
  renderPlaces();
}

function renderPlaces() {
  const box = $("#places");
  const rows = (S.facets?.county || []).filter((r) => r.value);
  box.hidden = !rows.length;
  if (!rows.length) return;
  const open = localStorage.getItem(PLACES_PREF) !== "0";
  $("#placesToggle").setAttribute("aria-expanded", String(open));
  const list = $("#placeList");
  list.hidden = !open;
  const lit = S.view === "replays" ? place : "";
  list.innerHTML = [...rows]
    .sort((a, b) => b.n - a.n || countyName(a.value).localeCompare(countyName(b.value), "zh-CN"))
    .map((r) => `<li><button type="button" data-place="${esc(r.value)}"${r.value === lit ? ' aria-current="true"' : ""}>
      ${icon("pin")}<span class="t">${esc(countyName(r.value))}</span><span class="n">${r.n}</span></button></li>`).join("");
}

function wireSide() {
  paintIcons($(".side"));
  $("#placesToggle").addEventListener("click", () => {
    const open = localStorage.getItem(PLACES_PREF) === "0";
    localStorage.setItem(PLACES_PREF, open ? "1" : "0");
    renderPlaces();
  });
  $("#placeList").addEventListener("click", (e) => {
    const b = e.target.closest("[data-place]");
    if (b) openPlace(b.dataset.place);
  });
  window.addEventListener("sky:replays", (e) => {
    const next = e.detail.county || "";
    if (next !== place) { place = next; renderPlaces(); }
  });
}

// ------------------------------------------------------------------ theme

function paintTheme() {
  const t = document.documentElement.dataset.theme;
  const b = $("#theme");
  const next = t === "light" ? "dark" : "light";
  b.innerHTML = icon(next === "light" ? "sun" : "moon");
  b.setAttribute("aria-label", next === "light" ? "切换到浅色" : "切换到深色");
  b.title = b.getAttribute("aria-label");
  $('meta[name="theme-color"]').setAttribute("content", t === "light" ? "#f4f4f5" : "#060607");
}

function wireTheme() {
  paintTheme();
  $("#theme").addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    document.documentElement.dataset.theme = next;
    localStorage.setItem(THEME_PREF, next);
    paintTheme();
    themeChanged();
  });
}

// ------------------------------------------------------------------ sunrise / sunset clock

function renderClock() {
  const el = $("#sunClock");
  S.ev = currentEvent(Date.now(), C.home[0], C.home[1]);
  const ev = S.ev;
  if (!ev) { el.textContent = ""; return; }
  const k = KIND[ev.kind];
  const now = Date.now();
  el.innerHTML = ev.t <= now
    ? `${k} <b>${hm(ev.t)}</b><span>刚过 ${span(now - ev.t)}</span>`
    : `${dayWord(ev.t)}${k} <b>${hm(ev.t)}</b><span>还有 ${span(ev.t - now)}</span>`;
}

// ------------------------------------------------------------------ admin login

function renderWho() {
  const b = $("#who");
  b.hidden = !S.me.login;
  b.innerHTML = icon(S.me.admin ? "logout" : "login");
  b.setAttribute("aria-label", S.me.admin ? "退出管理员登录" : "管理员登录");
  b.title = b.getAttribute("aria-label");
  b.setAttribute("aria-pressed", String(!!S.me.admin));
}

function openLogin() {
  const d = $("#login");
  if (d.open) return;
  $("#loginErr").textContent = "";
  $("#pw").value = "";
  d.showModal();
  $("#pw").focus();
}

function wireLogin() {
  $("#who").addEventListener("click", async () => {
    if (!S.me.admin) { openLogin(); return; }
    await call("POST", "/logout").catch(() => {});
    S.me.admin = false;
    rerender();
  });
  $("#loginCancel").addEventListener("click", () => $("#login").close());
  $("#loginForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await call("POST", "/login", { password: $("#pw").value });
      $("#login").close();
      S.me.admin = true;
      rerender();
    } catch (err) {
      $("#loginErr").textContent = err.message;
    }
  });
  window.addEventListener("sky:login", () => { renderWho(); openLogin(); });
}

/** Login state changed: redraw what's on screen. */
function rerender() {
  renderWho();
  route();
}

// ------------------------------------------------------------------ routing

function show(view) {
  if (S.view !== view) {
    S.view = view;
    for (const id of ["live", "follows", "replays"]) $(`#${id}`).hidden = id !== view;
    for (const a of $$(".snav a")) {
      if (a.dataset.nav === view) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    }
    if (view !== "live") stopPlayback();
    renderPlaces();
  }
  document.title = { replays: `回放 | ${BRAND}`, follows: `关注 | ${BRAND}` }[view] || BRAND;
}

function route() {
  const h = location.hash || "#/";
  const pm = h.match(/^#\/v\/(.+)$/);
  if (pm) {
    if (!S.view) { show("replays"); showReplays(""); }
    openPlayer(decodeURIComponent(pm[1]));
    return;
  }
  hidePlayer();
  if (h.startsWith("#/replays")) {
    show("replays");
    showReplays(h.split("?")[1] || "");
    return;
  }
  if (h.startsWith("#/follows")) {
    S.back = "#/follows";
    show("follows");
    renderFollows();
    refreshFollows().then(() => { if (S.view === "follows") renderFollows(); renderSide(); });
    return;
  }
  const cm = h.match(/^#\/cam\/(.+)$/);
  const at = h.match(/^#\/\?at=(.+)$/);
  S.back = h;
  show("live");
  if (cm) document.title = `${S.byId.get(decodeURIComponent(cm[1]))?.name || "摄像头"} | ${BRAND}`;
  showLive(cm ? decodeURIComponent(cm[1]) : null, at ? decodeURIComponent(at[1]) : null);
}

// ------------------------------------------------------------------ start

async function init() {
  wireSide();
  wireTheme();
  wireLogin();
  window.addEventListener("hashchange", route);
  window.addEventListener("sky:clips", async () => {
    clearHist();
    await refreshReplays();
    await loadClipCounts();
    refreshLive();
    renderSide();
  });
  window.addEventListener("sky:follows", renderSide);
  await loadMe();
  renderWho();
  await Promise.all([loadCams(), loadLive(), loadFollows(), loadClipCounts(), loadFacets()]);
  renderClock();
  renderSide();
  route();
  initLive().catch((e) => console.error(e));

  setInterval(renderClock, 30000);
  setInterval(async () => {
    await Promise.all([loadLive(), loadFollows()]);
    refreshLive();
    refreshViewer();
    if (S.view === "follows") { await refreshFollows(); renderFollows(); }
    renderSide();
  }, 60000);
  setInterval(async () => {
    await Promise.all([loadCams(), loadClipCounts()]);
    await refreshReplays();
    refreshLive();
    renderSide();
  }, 5 * 60000);
}

init();
