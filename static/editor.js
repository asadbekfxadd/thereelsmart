// TheReelSmart — редактор клипа в стиле CapCut: инструменты, живое превью поверх видео и таймлайн монтажа.
(function () {
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const root = $("#editor");
  if (!root) return;
  const L = window.I18N || {};
  const D = JSON.parse($("#ed-data").textContent);
  const post = (url, body, json = true) => fetch(url, {
    method: "POST", credentials: "same-origin",
    headers: json ? { "Content-Type": "application/json", "X-CSRF": window.CSRF, "Accept": "application/json" }
                  : { "X-CSRF": window.CSRF, "Accept": "application/json" },
    body: json ? JSON.stringify(body) : body,
  });
  const esc = s => String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const fmt = s => { s = Math.max(0, +s || 0); const m = Math.floor(s / 60); return m + ":" + (s - m * 60).toFixed(1).padStart(4, "0"); };

  // ---------- состояние ----------
  const S = {
    start: +D.start, end: +D.end, title: D.title || "", style: D.style,
    options: { ...D.options }, words: {},
    overlay: { logo: { on: false, pos: "tr", size: 16, opacity: 88, ...(D.overlay.logo || {}) },
               texts: (D.overlay.texts || []).map(x => ({ ...x })), stickers: (D.overlay.stickers || []).map(x => ({ ...x })) },
    audio: { voice: 100, music_on: false, music: 22, sfx_on: false, sfx: 45, ...D.audio },
    video: { filter: "none", zoom: 112, ...D.video },
  };
  D.words.forEach(w => { if (w.d || w.w !== w.orig) S.words[w.i] = { text: w.w !== w.orig ? w.w : undefined, del: w.d || undefined }; });
  let plan = null;
  const video = $("#ed-video");
  const changed = () => { refreshOverlay(); schedulePlan(); };

  // ---------- вкладки инструментов ----------
  $$(".st-tools [data-tool]").forEach(b => b.addEventListener("click", () => {
    $$(".st-tools [data-tool]").forEach(x => x.setAttribute("aria-selected", x === b ? "true" : "false"));
    $$(".st-panel [data-panel]").forEach(p => p.hidden = p.dataset.panel !== b.dataset.tool);
  }));

  // ---------- ✂ обрезка и слова ----------
  const A = $("#trim-a"), B = $("#trim-b");
  [A, B].forEach(r => { r.min = D.min; r.max = D.max; });
  A.value = S.start; B.value = S.end;
  const kw = new Set((D.keywords || []).map(x => x.toLowerCase()));
  const box = $("#words");
  box.innerHTML = D.words.map(w => `<button type="button" data-i="${w.i}">${esc(w.w)}</button>`).join(" ");
  const btns = $$("button", box);
  let sel = null;
  const paintWords = () => {
    let a = +A.value, b = +B.value;
    if (b - a < 3) { if (document.activeElement === A) A.value = a = b - 3; else B.value = b = a + 3; }
    S.start = a; S.end = b;
    const span = D.max - D.min || 1;
    const s = $("#trim-sel"); s.style.left = ((a - D.min) / span * 100) + "%"; s.style.width = ((b - a) / span * 100) + "%";
    $("#ta").textContent = fmt(a); $("#tb").textContent = fmt(b);
    btns.forEach((el, k) => {
      const w = D.words[k], e = S.words[w.i] || {};
      el.classList.toggle("out", !(w.e > a && w.s < b));
      el.classList.toggle("del", !!e.del);
      el.classList.toggle("edited", !!e.text);
      el.classList.toggle("kw", kw.has(w.orig.toLowerCase().replace(/[^\p{L}\p{N}']/gu, "")));
      el.textContent = e.text || w.orig;
    });
  };
  [A, B].forEach(r => r.addEventListener("input", () => { paintWords(); schedulePlan(); }));
  $$("[data-nudge]").forEach(b => b.addEventListener("click", () => {
    const [which, d] = b.dataset.nudge.split(":"); const r = which === "a" ? A : B;
    r.value = Math.min(D.max, Math.max(D.min, +r.value + +d)); paintWords(); schedulePlan();
  }));
  const tool = $("#word-tool"), txt = $("#wt-text"), del = $("#wt-del");
  const selectWord = el => {
    btns.forEach(x => x.classList.toggle("sel", x === el)); sel = el;
    const w = D.words[btns.indexOf(el)], e = S.words[w.i] || {};
    tool.hidden = false; txt.value = e.text || w.orig; del.textContent = e.del ? L.restore : L.cut;
  };
  box.addEventListener("click", e => { const el = e.target.closest("button"); if (el) selectWord(el); });
  txt.addEventListener("input", () => {
    if (!sel) return; const w = D.words[btns.indexOf(sel)];
    const e = S.words[w.i] = S.words[w.i] || {}; const v = txt.value.trim();
    e.text = v && v !== w.orig ? v : undefined; paintWords(); schedulePlan();
  });
  del.addEventListener("click", () => {
    if (!sel) return; const w = D.words[btns.indexOf(sel)];
    const e = S.words[w.i] = S.words[w.i] || {}; e.del = !e.del || undefined; selectWord(sel); paintWords(); schedulePlan();
  });
  $("#wt-reset").addEventListener("click", () => { if (!sel) return; delete S.words[D.words[btns.indexOf(sel)].i]; selectWord(sel); paintWords(); schedulePlan(); });

  // ---------- Aa заголовок и свои надписи ----------
  const title = $("#ed-title"); title.value = S.title;
  title.addEventListener("input", () => { S.title = title.value; changed(); });
  $$("input[name=ed-hook]").forEach(r => r.addEventListener("change", () => { S.options.hook = r.value; changed(); }));
  const now = () => Math.round((video.currentTime || 0) * 10) / 10;
  const renderTexts = () => {
    $("#texts").innerHTML = S.overlay.texts.map((x, i) => `
      <div class="item" data-i="${i}">
        <input type="text" data-k="text" value="${esc(x.text)}" maxlength="140" aria-label="text">
        <div class="row">
          <label class="mini">${L.start}<input type="number" data-k="start" step="0.1" min="0" value="${x.start}"></label>
          <label class="mini">${L.end}<input type="number" data-k="end" step="0.1" min="0" value="${x.end}"></label>
          <button type="button" class="btn ghost small" data-now>${L.now}</button>
        </div>
        <div class="row">
          <select data-k="pos">${["top", "middle", "bottom"].map(p => `<option value="${p}" ${x.pos === p ? "selected" : ""}>${L[p]}</option>`).join("")}</select>
          <input type="color" data-k="color" value="${x.color || "#FFFFFF"}" class="color" aria-label="color">
          <label class="mini chk"><input type="checkbox" data-k="box" ${x.box ? "checked" : ""}>${L.box}</label>
          <button type="button" class="btn danger small" data-del>${L.del}</button>
        </div>
        <label class="mini">${L.size}<input type="range" data-k="size" min="30" max="160" value="${x.size}"></label>
      </div>`).join("");
  };
  $("#texts").addEventListener("input", e => {
    const it = e.target.closest(".item"); if (!it) return; const x = S.overlay.texts[+it.dataset.i], k = e.target.dataset.k;
    if (!k) return;
    x[k] = e.target.type === "checkbox" ? e.target.checked : (["start", "end", "size"].includes(k) ? +e.target.value : e.target.value);
    changed();
  });
  $("#texts").addEventListener("click", e => {
    const it = e.target.closest(".item"); if (!it) return; const i = +it.dataset.i;
    if (e.target.hasAttribute("data-del")) { S.overlay.texts.splice(i, 1); renderTexts(); changed(); }
    if (e.target.hasAttribute("data-now")) { const x = S.overlay.texts[i]; const d = x.end - x.start; x.start = now(); x.end = +(x.start + (d > 0 ? d : 2.5)).toFixed(1); renderTexts(); changed(); }
  });
  $("#add-text").addEventListener("click", () => {
    const t0 = now();
    S.overlay.texts.push({ text: L.newText, start: t0, end: +(t0 + 2.5).toFixed(1), pos: "middle", size: 72, color: "#FFFFFF", box: true });
    renderTexts(); changed();
  });

  // ---------- 💬 стиль субтитров ----------
  $$("input[name=ed-style]").forEach(r => r.addEventListener("change", () => { S.style = r.value; changed(); }));

  // ---------- 😀 стикеры ----------
  const renderStickers = () => {
    $("#stickers").innerHTML = S.overlay.stickers.map((x, i) => `
      <div class="item sticker-item" data-i="${i}"><span class="big">${x.emoji}</span>
        <label class="mini">${L.start}<input type="number" data-k="start" step="0.1" min="0" value="${x.start}"></label>
        <label class="mini">${L.end}<input type="number" data-k="end" step="0.1" min="0" value="${x.end}"></label>
        <label class="mini">${L.size}<input type="range" data-k="size" min="6" max="45" value="${x.size}"></label>
        <button type="button" class="btn danger small" data-del>${L.del}</button></div>`).join("");
  };
  $("#emoji-grid").addEventListener("click", e => {
    const b = e.target.closest("[data-emoji]"); if (!b) return; const t0 = now();
    S.overlay.stickers.push({ emoji: b.dataset.emoji, start: t0, end: +(t0 + 2).toFixed(1), x: 50, y: 35, size: 16 });
    renderStickers(); changed();
  });
  $("#stickers").addEventListener("input", e => {
    const it = e.target.closest(".item"); const k = e.target.dataset.k; if (!it || !k) return;
    S.overlay.stickers[+it.dataset.i][k] = +e.target.value; changed();
  });
  $("#stickers").addEventListener("click", e => {
    const it = e.target.closest(".item"); if (it && e.target.hasAttribute("data-del")) { S.overlay.stickers.splice(+it.dataset.i, 1); renderStickers(); changed(); }
  });

  // ---------- 🏷 логотип ----------
  const lg = S.overlay.logo;
  let logoUrl = D.logo_url;
  const lgOn = $("#lg-on"), lgSize = $("#lg-size"), lgOp = $("#lg-op");
  const paintLogo = () => {
    lgOn.checked = !!lg.on; lgSize.value = lg.size; lgOp.value = lg.opacity;
    $("#lg-size-v").textContent = lg.size + "%"; $("#lg-op-v").textContent = lg.opacity + "%";
    $$("#lg-pos [data-pos]").forEach(b => b.classList.toggle("on", b.dataset.pos === lg.pos));
    const img = $("#lg-img"); img.hidden = !logoUrl; if (logoUrl) img.src = logoUrl; $("#lg-none").hidden = !!logoUrl;
  };
  lgOn.addEventListener("change", () => { lg.on = lgOn.checked; paintLogo(); changed(); });
  lgSize.addEventListener("input", () => { lg.size = +lgSize.value; paintLogo(); changed(); });
  lgOp.addEventListener("input", () => { lg.opacity = +lgOp.value; paintLogo(); changed(); });
  $$("#lg-pos [data-pos]").forEach(b => b.addEventListener("click", () => { lg.pos = b.dataset.pos; paintLogo(); changed(); }));

  // ---------- 🎵 звук ----------
  const au = S.audio;
  let musicUrl = D.music_url;
  const bindRange = (id, obj, key, suffix = "%") => {
    const r = $("#" + id), out = $("#" + id + "-v");
    r.value = obj[key]; out.textContent = obj[key] + suffix;
    r.addEventListener("input", () => { obj[key] = +r.value; out.textContent = r.value + suffix; changed(); applyPreviewAudio(); });
  };
  bindRange("au-voice", au, "voice"); bindRange("au-music", au, "music"); bindRange("au-sfx", au, "sfx");
  const mOn = $("#au-music-on"), fxOn = $("#au-sfx-on");
  mOn.checked = !!au.music_on; fxOn.checked = !!au.sfx_on;
  mOn.addEventListener("change", () => { au.music_on = mOn.checked; changed(); });
  fxOn.addEventListener("change", () => { au.sfx_on = fxOn.checked; changed(); });
  const paintMusic = () => { const a = $("#au-music-prev"); a.hidden = !musicUrl; if (musicUrl) a.src = musicUrl; $("#au-music-none").hidden = !!musicUrl; };
  const applyPreviewAudio = () => { video.volume = Math.min(1, au.voice / 100); };

  // загрузка своего логотипа / музыки для клипа
  $$("input[data-asset]").forEach(inp => inp.addEventListener("change", async () => {
    const f = inp.files[0]; if (!f) return;
    const fd = new FormData(); fd.append("kind", inp.dataset.asset); fd.append("file", f);
    const d = await (await post(root.dataset.asset, fd, false)).json().catch(() => ({}));
    if (d.error) { alert(d.error); return; }
    if (inp.dataset.asset === "logo") { lg.key = d.key; lg.on = true; logoUrl = d.url; paintLogo(); }
    else { au.music_key = d.key; au.music_on = true; mOn.checked = true; musicUrl = d.url; paintMusic(); }
    changed();
  }));

  // ---------- ✨ эффекты и цвет ----------
  const vi = S.video;
  const CSSF = { none: "none", vivid: "saturate(1.18) contrast(1.06)", warm: "sepia(.18) saturate(1.12)",
                 cool: "hue-rotate(-10deg) saturate(1.05) brightness(1.02)", bw: "grayscale(1) contrast(1.12)",
                 cinema: "contrast(1.12) saturate(.88) sepia(.08)" };
  const paintFilter = () => {
    $$("#filters [data-filter]").forEach(b => b.classList.toggle("on", b.dataset.filter === vi.filter));
    video.style.filter = CSSF[vi.filter] || "none";
  };
  $$("#filters [data-filter]").forEach(b => b.addEventListener("click", () => { vi.filter = b.dataset.filter; paintFilter(); changed(); }));
  bindRange("vi-zoom", vi, "zoom", "%");
  $$("#ed-opts input[type=checkbox]").forEach(c => c.addEventListener("change", () => { S.options[c.name] = c.checked; changed(); }));

  // ---------- превью поверх видео: логотип, надписи, стикеры (стикеры можно таскать) ----------
  const ov = $("#ov");
  const refreshOverlay = () => {
    const t = video.currentTime || 0;
    const POS = { tl: "left:6%;top:7.8%", tc: "left:50%;top:7.8%;transform:translateX(-50%)", tr: "right:6%;top:7.8%",
                  bl: "left:6%;bottom:30%", br: "right:6%;bottom:30%" };
    let html = "";
    if (lg.on && logoUrl) html += `<img class="ov-logo" src="${esc(logoUrl)}" style="${POS[lg.pos]};width:${lg.size}%;opacity:${lg.opacity / 100}">`;
    S.overlay.texts.forEach(x => {
      if (t < x.start || t > x.end) return;
      const y = { top: "top:24%", middle: "top:50%;transform:translate(-50%,-50%)", bottom: "bottom:34%" }[x.pos];
      html += `<div class="ov-text${x.box ? " box" : ""}" style="${y};${x.pos !== "middle" ? "transform:translateX(-50%);" : ""}color:${esc(x.color)};font-size:${(x.size / 1080 * 100).toFixed(2)}cqw">${esc(x.text)}</div>`;
    });
    S.overlay.stickers.forEach((x, i) => {
      if (t < x.start || t > x.end) return;
      html += `<div class="ov-st" data-i="${i}" style="left:${x.x}%;top:${x.y}%;font-size:${(x.size * 0.85).toFixed(1)}cqw">${x.emoji}</div>`;
    });
    ov.innerHTML = html;
  };
  let drag = null;
  ov.addEventListener("pointerdown", e => {
    const el = e.target.closest(".ov-st"); if (!el) return;
    drag = { i: +el.dataset.i, el }; el.setPointerCapture(e.pointerId); e.preventDefault();
  });
  ov.addEventListener("pointermove", e => {
    if (!drag) return; const r = ov.getBoundingClientRect();
    const x = S.overlay.stickers[drag.i];
    x.x = Math.round(Math.min(100, Math.max(0, (e.clientX - r.left) / r.width * 100)));
    x.y = Math.round(Math.min(100, Math.max(0, (e.clientY - r.top) / r.height * 100)));
    drag.el.style.left = x.x + "%"; drag.el.style.top = x.y + "%";
  });
  ov.addEventListener("pointerup", () => { if (drag) { drag = null; schedulePlan(); } });

  // ---------- воспроизведение ----------
  const play = $("#ed-play");
  play.addEventListener("click", () => { if (video.paused) video.play(); else video.pause(); });
  video.addEventListener("play", () => play.textContent = "❚❚");
  video.addEventListener("pause", () => play.textContent = "▶");
  video.addEventListener("click", () => play.click());
  const tick = () => {
    $("#ed-tc").textContent = fmt(video.currentTime) + (video.duration ? " / " + fmt(video.duration) : "");
    if (plan) $("#tl-play").style.left = (Math.min(video.currentTime, plan.total) * pxs) + "px";
    refreshOverlay();
  };
  video.addEventListener("timeupdate", tick);
  setInterval(() => { if (!video.paused) tick(); }, 80);

  // ---------- таймлайн: как будет смонтирован клип ----------
  let pxs = 40, timer = null;
  const body = () => ({ start: S.start, end: S.end, title: S.title, style: S.style, options: S.options,
    words: Object.fromEntries(Object.entries(S.words).filter(([, v]) => v && (v.del || v.text))),
    overlay: S.overlay, audio: S.audio, video: S.video });
  const schedulePlan = () => { clearTimeout(timer); timer = setTimeout(loadPlan, 350); };
  const loadPlan = async () => {
    const res = await post(root.dataset.plan, body()); const d = await res.json().catch(() => ({}));
    if (d.error) { $("#tl-note").textContent = d.error; return; }
    plan = d; drawTimeline();
  };
  const drawTimeline = () => {
    const wrap = $(".tl-scroll"); const W = Math.max(wrap.clientWidth - 8, plan.total * 28);
    pxs = W / Math.max(plan.total, 1);
    const cv = $("#tl-canvas"); cv.style.width = W + "px";
    const x = t => (t * pxs).toFixed(1) + "px", w = t => Math.max(2, t * pxs).toFixed(1) + "px";
    let r = "";
    const step = plan.total > 40 ? 5 : plan.total > 15 ? 2 : 1;
    for (let t = 0; t <= plan.total; t += step) r += `<span style="left:${x(t)}">${fmt(t).replace(/\.0$/, "")}</span>`;
    $("#tl-ruler").innerHTML = r;
    const tr = k => $(`.tl-track[data-track=${k}]`);
    tr("video").innerHTML = plan.pieces.map(p => `<div class="blk vid${p.teaser ? " teaser" : ""}${p.replay ? " replay" : ""}${p.cut ? " cut" : ""}" style="left:${x(p.o)};width:${w(p.len)}" title="${fmt(p.a)}–${fmt(p.b)}">${p.teaser ? "🎬 " + esc(L.teaser) : ""}${p.replay ? "🔁 slow-mo" : ""}${p.zoom > 1 ? `<em>🔍${Math.round(p.zoom * 100)}%</em>` : ""}</div>`).join("");
    tr("subs").innerHTML = plan.subs.map(c => `<div class="blk sub" style="left:${x(c.s)};width:${w(c.e - c.s)}">${esc(c.t)}</div>`).join("");
    tr("text").innerHTML = (plan.title ? `<div class="blk ttl" style="left:0;width:${w(S.options.hook === "intro" ? Math.min(4.5, plan.total) : plan.total)}">${esc(plan.title)}</div>` : "")
      + plan.texts.map(t => `<div class="blk txt" style="left:${x(t.start)};width:${w(t.end - t.start)}">${esc(t.text)}</div>`).join("")
      + plan.stickers.map(s => `<div class="blk stk" style="left:${x(s.start)};width:${w(s.end - s.start)}">${s.emoji}</div>`).join("");
    tr("fx").innerHTML = plan.sfx.map(s => `<i class="mk ${s.k}" style="left:${x(s.t)}" title="${s.k}">${s.k === "pop" ? "•" : s.k === "riser" ? "↗" : "≈"}</i>`).join("")
      + plan.emoji.map(e => `<i class="mk em" style="left:${x(e.t)}">${e.e}</i>`).join("");
    tr("music").innerHTML = plan.music ? `<div class="blk mus" style="left:0;width:${w(plan.total)}">♪ ${esc(L.music)}</div>` : "";
    $("#ed-dur").textContent = "≈ " + plan.total.toFixed(1) + " " + L.sec;
  };
  $(".tl-scroll").addEventListener("click", e => {
    const r = $("#tl-canvas").getBoundingClientRect(); const t = (e.clientX - r.left) / pxs;
    if (video.duration) video.currentTime = Math.min(video.duration - 0.05, Math.max(0, t)); tick();
  });
  window.addEventListener("resize", () => plan && drawTimeline());

  // ---------- сохранить и перемонтировать ----------
  $("#ed-save").addEventListener("click", async () => {
    const btn = $("#ed-save"); btn.disabled = true; const old = btn.textContent; btn.textContent = L.busy;
    const res = await post(root.dataset.save, body());
    const d = await res.json().catch(() => ({}));
    if (d.redirect) location.href = d.redirect; else { alert(d.error || res.statusText); btn.disabled = false; btn.textContent = old; }
  });

  paintWords(); renderTexts(); renderStickers(); paintLogo(); paintMusic(); paintFilter(); applyPreviewAudio(); refreshOverlay(); loadPlan();
})();
