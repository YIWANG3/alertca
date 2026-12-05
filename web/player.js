// The replay player (#/v/<id>), a lightbox in AfterFrame's manner: where and when it was filmed
// top left, actions top right, previous / next at the sides, and a filmstrip of the list it was
// opened from. Admins can star, hide or delete.

import { $, API, MEDIA, KIND, S, esc, hm, mdOf, clipCounty, getJSON, call, go } from "./core.js";
import { icon } from "./icons.js";

const cache = new Map();    // clips opened by direct link

async function find(id) {
  const v = S.list.find((x) => x.id === id) || cache.get(id);
  if (v) return v;
  try {
    const r = await getJSON(`${API}/clips/${encodeURIComponent(id)}`);
    cache.set(id, r);
    return r;
  } catch {
    return null;
  }
}

function strip(v) {
  if (S.list.length < 2) return "";
  return `<div class="lb-strip" role="list" aria-label="同一列表里的回放">${S.list.map((x) => `
    <a role="listitem" class="lb-sk${x.id === v.id ? " on" : ""}" href="#/v/${encodeURIComponent(x.id)}"
      title="${esc(`${x.camera} · ${mdOf(x.day)} ${hm(x.start)}`)}"${x.id === v.id ? ' aria-current="true"' : ""}>
      <img loading="lazy" draggable="false" src="${MEDIA}${x.poster_small || x.poster}" alt=""></a>`).join("")}</div>`;
}

export async function openPlayer(id) {
  const el = $("#player");
  const v = await find(id);
  if (!location.hash.startsWith("#/v/")) return;      // closed while loading
  const close = `<button class="lb-x" type="button" data-close aria-label="关闭">${icon("x")}</button>`;
  if (!v) {
    el.innerHTML = `<div class="lb-top"><div class="lb-title"><h2 id="playerTitle">找不到这段回放</h2><p>它可能已经被删掉了。</p></div>
      <div class="lb-acts">${close}</div></div><div class="lb-stage"></div>`;
  } else {
    const i = S.list.findIndex((x) => x.id === v.id);
    const prev = i > 0 ? S.list[i - 1] : null;
    const next = i >= 0 ? S.list[i + 1] : null;
    const what = v.format === "wide" ? `${v.view_deg || 180}° 宽幅` : KIND[v.kind] || "";
    const sub = [clipCounty(v), `${mdOf(v.day)}${what ? ` ${what}` : ""}`, `${hm(v.start)}–${hm(v.end)}`,
      `${Math.round(v.duration_s)} 秒`, i >= 0 && S.list.length > 1 ? `${i + 1} / ${S.list.length}` : ""].filter(Boolean).join(" · ");
    el.innerHTML = `
      <div class="lb-top">
        <div class="lb-title"><h2 id="playerTitle">${esc(v.camera)}</h2><p>${esc(sub)}</p></div>
        <div class="lb-acts">
          ${v.camera_id ? `<a class="opill" href="#/cam/${encodeURIComponent(v.camera_id)}">${icon("video")}看这台摄像头</a>` : ""}
          <a class="opill" href="${MEDIA}${v.video}" download target="_blank" rel="noopener">${icon("download")}下载</a>
          ${S.me.admin ? `<button class="opill" type="button" data-act="star" aria-pressed="${!!v.starred}">${icon("star")}${v.starred ? "已收藏" : "收藏"}</button>
          <button class="opill" type="button" data-act="hide">${icon("hide")}隐藏</button>
          <button class="opill danger" type="button" data-act="delete">${icon("trash")}删除</button>` : ""}
          ${close}
        </div>
      </div>
      <div class="lb-stage">
        <video controls autoplay playsinline loop draggable="false" src="${MEDIA}${v.video}" poster="${MEDIA}${v.poster}"></video>
        ${prev ? `<a class="lb-nav prev" href="#/v/${encodeURIComponent(prev.id)}" data-step="prev" aria-label="上一段">${icon("chevL")}</a>` : ""}
        ${next ? `<a class="lb-nav next" href="#/v/${encodeURIComponent(next.id)}" data-step="next" aria-label="下一段">${icon("chevR")}</a>` : ""}
      </div>
      ${strip(v)}`;
    wireActions(el, v);
    const on = $(".lb-sk.on", el);
    if (on) {
      const s = on.parentElement;
      s.scrollLeft = on.offsetLeft - s.clientWidth / 2 + on.clientWidth / 2;
    }
  }
  const wasHidden = el.hidden;
  el.hidden = false;
  document.body.style.overflow = "hidden";
  $("[data-close]", el).addEventListener("click", closePlayer);
  if (wasHidden) $("[data-close]", el).focus({ preventScroll: true });
}

export function hidePlayer() {
  const el = $("#player");
  if (el.hidden) return;
  $("video", el)?.pause();
  el.hidden = true;
  el.innerHTML = "";
  document.body.style.overflow = "";
}

export function closePlayer() {
  go(S.back);
}

function wireActions(el, v) {
  $("[data-act=star]", el)?.addEventListener("click", async () => {
    try {
      Object.assign(v, await call("PATCH", `/clips/${encodeURIComponent(v.id)}`, { starred: !v.starred }));
      const b = $("[data-act=star]", el);
      b.setAttribute("aria-pressed", String(!!v.starred));
      b.innerHTML = `${icon("star")}${v.starred ? "已收藏" : "收藏"}`;
    } catch (err) { alert(err.message); }
  });
  $("[data-act=hide]", el)?.addEventListener("click", async () => {
    if (!confirm("从回放列表里隐藏这一段？文件保留，以后还能恢复。")) return;
    try {
      await call("PATCH", `/clips/${encodeURIComponent(v.id)}`, { hidden: true });
      window.dispatchEvent(new Event("sky:clips"));
      closePlayer();
    } catch (err) { alert(err.message); }
  });
  $("[data-act=delete]", el)?.addEventListener("click", async () => {
    if (!confirm("永久删除这段回放的视频文件？删除后无法恢复。")) return;
    try {
      await call("DELETE", `/clips/${encodeURIComponent(v.id)}`);
      window.dispatchEvent(new Event("sky:clips"));
      closePlayer();
    } catch (err) { alert(err.message); }
  });
}

document.addEventListener("keydown", (e) => {
  const el = $("#player");
  if (el.hidden) return;
  if (e.key === "Escape") { e.preventDefault(); closePlayer(); }
  if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
    if (e.target.closest?.("video")) return;
    const a = $(`[data-step=${e.key === "ArrowLeft" ? "prev" : "next"}]`, el);
    if (a) { e.preventDefault(); location.hash = a.getAttribute("href"); }
  }
  // Space plays and pauses wherever the focus is (the close button has it when the player
  // opens, and would otherwise close it). The video's own controls handle it when the video
  // has focus; text fields keep their space.
  if (e.key === " " && !e.metaKey && !e.ctrlKey && !e.altKey && !e.target.closest?.("video, input, textarea, select, [contenteditable]")) {
    const v = $("video", el);
    if (!v) return;
    e.preventDefault();
    if (e.repeat) return;
    if (v.paused) v.play().catch(() => {});
    else v.pause();
  }
});

// No native drag out of the player. Eagle's extension makes any <video> without a draggable
// attribute draggable on mousedown, so scrubbing the timeline dragged the video into its save
// panel: the video carries draggable="false", and a drag that starts here anyway (a filmstrip
// still) is cancelled before it reaches the page's listeners.
window.addEventListener("dragstart", (e) => {
  const t = e.target.nodeType === 1 ? e.target : e.target.parentElement;
  if (t?.closest("#player")) { e.preventDefault(); e.stopPropagation(); }
}, true);

// keep the filmstrip's wheel scrolling sideways
document.addEventListener("wheel", (e) => {
  const s = e.target.closest?.(".lb-strip");
  if (!s || Math.abs(e.deltaY) < Math.abs(e.deltaX)) return;
  s.scrollLeft += e.deltaY;
  e.preventDefault();
}, { passive: false });

