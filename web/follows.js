// 关注: the followed cameras (today's strip of looks, settings) and the recording log.

import {
  $, $$, API, S, esc, hm, dayWord, getJSON, call, latestThumb, followLive,
  loadFollows, loadJobs, loadLive, SOURCE,
} from "./core.js";

const STATUS = {
  planned: "待录", recording: "录制中", rendering: "剪辑中", kept: "已保留",
  discarded: "已丢弃", failed: "失败", cancelled: "已取消",
};
const JOBKIND = { sunrise: "日出", sunset: "日落", day: "白天", wide: "宽幅" };
const CATS = {
  fire_clouds: "火烧云", colorful_clouds: "彩霞", clear_glow: "晴空霞光", cloud_sea: "云海",
  storm: "风暴云", fog: "雾", rays: "光柱", rainbow: "彩虹", snow: "雪景", smoke: "烟柱",
  plain: "平淡", obstructed: "画面受阻",
};
const catLabel = (k) => CATS[k] || k;

function verdictWord(x) {
  if (x?.drama == null) return x?.score != null ? `色彩 ${Number(x.score).toFixed(1)}` : "";
  return `${x.category ? `${esc(catLabel(x.category))} ` : ""}${x.drama}/10${x.caption ? `「${esc(x.caption)}」` : ""}`;
}

export function followSub(f, st) {
  if (f.paused) return "已暂停";
  if (st?.state === "recording") return `<span class="tag rec">录制中</span> ${st.since ? `${hm(st.since * 1000)} 起` : ""}`;
  if (st?.last) return `${hm(st.last.ts * 1000)} 看过：${verdictWord(st.last)}`;
  return "等后台看第一眼";
}

function windowWord(w) {
  if (!w) return "";
  return `${dayWord(w.start_ts * 1000)}${JOBKIND[w.kind]} ${hm(w.start_ts * 1000)}–${hm(w.end_ts * 1000)} 必录`;
}

const strips = new Map();     // camera id -> today's looks

async function loadStrip(id) {
  try { strips.set(id, await getJSON(`${API}/checks?camera=${encodeURIComponent(id)}`)); } catch { /* keep old */ }
}

function stripHTML(f) {
  const checks = strips.get(f.camera_id);
  if (!checks) return `<div class="strip loading" aria-hidden="true"></div>`;
  if (!checks.length) return `<p class="strip-none">今天还没看过。</p>`;
  return `<div class="strip" role="list" aria-label="今天每次查看的画面">${checks.map((k) => {
    const level = k.drama ?? null;
    const cls = k.recording ? "rec" : level != null && level >= 6 ? "hot" : level != null && level >= 4 ? "warm" : "";
    const tip = `${hm(k.ts * 1000)} ${k.drama != null ? `${catLabel(k.category)} ${k.drama}/10 ${k.caption || ""}` : `色彩 ${Number(k.score ?? 0).toFixed(1)}`}${k.recording ? "（录制中）" : ""}`;
    return `<button type="button" role="listitem" class="sk ${cls}" data-src="/strip/${esc(k.thumb)}" data-tip="${esc(tip)}" title="${esc(tip)}">
      <img loading="lazy" src="/strip/${esc(k.thumb)}" alt=""><i></i></button>`;
  }).join("")}</div>`;
}

function followCard(f) {
  const st = followLive().find((x) => x.id === f.camera_id);
  const t = f.today || {};
  const todayWords = [t.kept ? `留下 ${t.kept} 段` : "", t.discarded ? `丢弃 ${t.discarded} 段` : "",
    t.rendering ? `${t.rendering} 段剪辑中` : ""].filter(Boolean).join("，");
  const toggles = S.me.admin ? `
    <div class="toggles" role="group" aria-label="${esc(f.name)} 的设置">
      <button class="chip" type="button" data-flag="all_day" aria-pressed="${f.all_day}">全天盯</button>
      <button class="chip" type="button" data-flag="sun_windows" aria-pressed="${f.sun_windows}">日出日落必录</button>
      <button class="chip" type="button" data-flag="notify" aria-pressed="${f.notify}">推送</button>
      <button class="chip" type="button" data-flag="paused" aria-pressed="${f.paused}">暂停</button>
      <button class="tbtn" type="button" data-unfollow>取消关注</button>
    </div>` : "";
  const facts = [f.next_window && f.sun_windows ? windowWord(f.next_window) : "", todayWords ? `今天${todayWords}` : ""].filter(Boolean);
  return `<article class="fcard${f.paused ? " paused" : ""}" data-id="${esc(f.camera_id)}">
    <a class="fthumb" href="#/cam/${encodeURIComponent(f.camera_id)}">
      <img class="main" src="${latestThumb(f.camera_id)}" alt="${esc(f.name)} 的最新画面">
      <span class="stamp">最新画面</span></a>
    <div class="fbody-in">
      <h2><a href="#/cam/${encodeURIComponent(f.camera_id)}">${esc(f.name)}</a></h2>
      <p class="fline">${followSub(f, st)}</p>
      ${facts.length || f.last_clip ? `<p class="fline quiet">${facts.join(" · ")}${f.last_clip
        ? `${facts.length ? " · " : ""}<a href="#/v/${encodeURIComponent(f.last_clip.id)}">最近一段回放</a>` : ""}</p>` : ""}
      ${stripHTML(f)}
      ${toggles}
    </div>
  </article>`;
}

function jobRow(j) {
  const start = j.start_ts * 1000;
  const end = j.end_ts ? j.end_ts * 1000 : null;
  const when = `${dayWord(start)} ${hm(start)}${end ? `–${hm(end)}` : " 起"}`;
  const reason = j.status === "kept" && j.clip_id
    ? `<a href="#/v/${encodeURIComponent(j.clip_id)}">${esc(j.reason || "看回放")}</a>`
    : esc(j.reason || "");
  return `<li class="job ${j.status}">
    <span class="when">${when}</span>
    <span class="cam"><a href="#/cam/${encodeURIComponent(j.camera_id)}">${esc(j.camera_name || j.camera_id)}</a></span>
    <span class="what">${SOURCE[j.source] || j.source} · ${JOBKIND[j.kind] || j.kind}</span>
    <span class="st">${STATUS[j.status] || j.status}</span>
    <span class="why">${reason}</span>
  </li>`;
}

export function renderFollows() {
  const el = $("#followsBody");
  const n = S.follows.length;
  $("#fbar").innerHTML = `<div class="tb-title"><h1>关注</h1>
    <p class="tb-sub">${S.hasApi ? (n ? `${n} 台摄像头，后台全天盯着` : "还没有关注") : "需要后台"}</p></div>`;
  if (!S.hasApi) {
    el.innerHTML = `<div class="empty"><h2>需要后台</h2><p>关注功能要连上 AlertCA 后台才能用（python -m alertca serve）。</p></div>`;
    return;
  }
  const lede = `<p class="lede">每 10 分钟看一眼（天黑后 30 分钟），天空可能有看头时请视觉模型判断，够好就开始录，还能往回补 20 分钟。平淡下来就停，整段再评一次，不好看的直接丢掉。</p>`;
  const body = n
    ? `<div class="fcards">${S.follows.map(followCard).join("")}</div>`
    : `<div class="empty"><p>${S.me.admin
      ? "还没有关注。在<a href=\"#/\">实况地图</a>上点一台摄像头，再点「关注这台」。"
      : "站长还没有关注摄像头。"}</p></div>`;
  const upcoming = S.jobs.filter((j) => j.status === "planned").sort((a, b) => a.start_ts - b.start_ts);
  const past = S.jobs.filter((j) => j.status !== "planned");
  const acts = `
    <section class="activity" aria-label="录制动态">
      <h2 class="sec-h">最近 48 小时 <span class="n">${past.length || ""}</span></h2>
      ${past.length ? `<ul class="jobs">${past.map(jobRow).join("")}</ul>` : `<p class="quiet">还没有录过。</p>`}
      ${upcoming.length ? `<h2 class="sec-h">接下来 <span class="n">${upcoming.length}</span></h2><ul class="jobs">${upcoming.slice(0, 12).map(jobRow).join("")}</ul>` : ""}
    </section>`;
  el.innerHTML = `<div class="fpage">${lede}${body}${acts}</div>`;
  wireCards(el);
}

function wireCards(el) {
  for (const card of $$(".fcard", el)) {
    const id = card.dataset.id;
    const f = S.followById.get(id);
    for (const b of $$("[data-flag]", card)) {
      b.addEventListener("click", async () => {
        const flag = b.dataset.flag;
        b.disabled = true;
        try {
          await call("PUT", `/follows/${encodeURIComponent(id)}`, { [flag]: !f[flag] });
          await loadFollows();
          renderFollows();
        } catch (err) { alert(`没改成：${err.message}`); b.disabled = false; }
      });
    }
    $("[data-unfollow]", card)?.addEventListener("click", async () => {
      if (!confirm(`不再关注 ${f.name}？已经存下的回放会保留。`)) return;
      try {
        await call("DELETE", `/follows/${encodeURIComponent(id)}`);
        await loadFollows();
        renderFollows();
      } catch (err) { alert(`取消失败：${err.message}`); }
    });
    const main = $("img.main", card);
    const stamp = $(".fthumb .stamp", card);
    for (const sk of $$(".sk", card)) {
      sk.addEventListener("click", () => {
        $$(".sk", card).forEach((x) => x.classList.toggle("on", x === sk));
        main.src = sk.dataset.src;
        stamp.textContent = sk.dataset.tip;
      });
    }
    const strip = $(".strip", card);
    if (strip && !strip.classList.contains("loading")) strip.scrollLeft = strip.scrollWidth;
    if (!strips.has(id)) loadStrip(id).then(() => { if (S.view === "follows") renderFollows(); });
  }
}

export async function refreshFollows() {
  await Promise.all([loadFollows(), loadJobs(), loadLive(), ...S.follows.map((f) => loadStrip(f.camera_id))]);
}
