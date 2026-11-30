// TheReelSmart — немного JS: демо-субтитры, загрузка с прогрессом, статус задачи, копирование подписи.
(function () {
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const post = (url, body, json = true) => fetch(url, {
    method: "POST", credentials: "same-origin",
    headers: json ? { "Content-Type": "application/json", "X-CSRF": window.CSRF, "Accept": "application/json" }
                  : { "X-CSRF": window.CSRF, "Accept": "application/json" },
    body: json ? JSON.stringify(body) : body,
  });

  // --- Демо-кадр на главной: слова подсвечиваются по очереди, как в настоящих клипах ---
  const subs = $("#demo-subs");
  if (subs) {
    const words = subs.dataset.text.split(" ");
    const groups = [];
    for (let i = 0; i < words.length; i += 3) groups.push(words.slice(i, i + 3));
    const reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
    let g = 0, w = 0;
    const draw = () => {
      subs.innerHTML = groups[g].map((x, i) => `<span class="w${i === w ? " on" : ""}">${x}</span>`).join(" ");
    };
    draw();
    if (!reduce) setInterval(() => {
      w++;
      if (w >= groups[g].length) { w = 0; g = (g + 1) % groups.length; }
      draw();
    }, 420);
  }

  // --- Новая задача: вкладки источника ---
  const form = $("#job-form");
  if (form) {
    const srcInput = $("#source_type");
    $$(".tabs [data-src]").forEach(btn => btn.addEventListener("click", () => {
      if (btn.disabled) return;
      $$(".tabs [data-src]").forEach(b => b.setAttribute("aria-selected", b === btn));
      $$("[data-pane]").forEach(p => p.hidden = p.dataset.pane !== btn.dataset.src);
      srcInput.value = btn.dataset.src;
    }));

    const drop = $("#drop"), file = $("#file"), name = $("#file-name"), bar = $("#bar"), err = $("#form-error");
    let picked = null;
    const pick = f => { if (f && f.type.startsWith("video/")) { picked = f; name.textContent = `${f.name}, ${(f.size / 1048576).toFixed(0)} MB`; } };
    file.addEventListener("change", () => pick(file.files[0]));
    drop.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); file.click(); } });
    ["dragenter", "dragover"].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add("over"); }));
    ["dragleave", "drop"].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove("over"); }));
    drop.addEventListener("drop", e => pick(e.dataTransfer.files[0]));

    const put = (url, f, type, viaSite) => new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("PUT", url);
      xhr.setRequestHeader("Content-Type", type);
      if (viaSite) xhr.setRequestHeader("X-CSRF", window.CSRF);
      bar.hidden = false;
      xhr.upload.onprogress = e => {
        if (!e.lengthComputable) return;
        const p = Math.round(e.loaded / e.total * 100);
        bar.firstElementChild.style.width = p + "%";
        const upl = $("#upl"); if (upl) { upl.hidden = false; $("#upl-pct").textContent = p + "%"; const ic = $(".drop-ico"); if (ic) ic.hidden = true; }
        $("#submit").textContent = window.I18N.uploading + " " + p + "%";
      };
      xhr.onload = () => (xhr.status >= 200 && xhr.status < 300) ? resolve() : reject(`upload ${xhr.status}`);
      xhr.onerror = () => reject("network");
      xhr.send(f);
    });

    const upload = async (f) => {
      const sign = await (await post("/upload/sign", { name: f.name, type: f.type || "video/mp4" })).json();
      if (sign.error) throw sign.error;
      if (sign.direct) {
        try { await put(sign.url, f, sign.type, false); return sign.key; }
        catch (x) { if (x !== "network") throw x; }  // бакет не пустил (CORS) — грузим через сайт
      }
      await put("/upload/direct?key=" + encodeURIComponent(sign.key), f, sign.type, true);
      return sign.key;
    };

    form.addEventListener("submit", async e => {
      e.preventDefault();
      err.textContent = "";
      const btn = $("#submit");
      if (srcInput.value === "upload") {
        if (!picked) { err.textContent = window.I18N.noSource; return; }
        btn.disabled = true; btn.textContent = window.I18N.uploading;
        try {
          $("#source_key").value = await upload(picked);
          $("#source_name").value = picked.name;
        } catch (x) { err.textContent = String(x); btn.disabled = false; return; }
      }
      btn.disabled = true;
      const res = await post(form.action, new FormData(form), false);
      const data = await res.json().catch(() => ({}));
      if (data.redirect) location.href = data.redirect;
      else { err.textContent = data.error || res.statusText; btn.disabled = false; }
    });
  }

  // --- Страница задачи: обновляем прогресс, по готовности перезагружаем ---
  const prog = $("#progress");
  if (prog) {
    const tick = async () => {
      try {
        const d = await (await fetch(prog.dataset.url, { credentials: "same-origin" })).json();
        $(".bar i", prog).style.width = d.progress + "%";
        const op = $("#orb-pct"); if (op) op.textContent = d.progress + "%";
        const ml = $("#mlog");
        if (ml && d.log && d.log.length > ml.children.length) {
          d.log.slice(ml.children.length).forEach(e => {
            const li = document.createElement("li");
            li.innerHTML = `<time></time><span></span>`;
            li.firstChild.textContent = e.t; li.lastChild.textContent = e.m;
            ml.appendChild(li);
          });
          ml.scrollTop = ml.scrollHeight;
        }
        const order = $$(".pipeline li", prog).map(li => li.dataset.st);
        $$(".pipeline li", prog).forEach((li, i) => {
          li.classList.toggle("on", li.dataset.st === d.status);
          li.classList.toggle("past", order.indexOf(d.status) > i);
        });
        $("#progress-label").innerHTML = `<b>${d.label}</b> ${d.status === "queued" ? "" : d.progress + "%"}`;
        if (d.status === "done" || d.status === "failed") return location.reload();
      } catch (_) {}
      setTimeout(tick, 4000);
    };
    setTimeout(tick, 3000);
  }

  // --- Копирование и автосохранение подписи ---
  $$("[data-copy]").forEach(b => b.addEventListener("click", async () => {
    await navigator.clipboard.writeText($("#" + b.dataset.copy).value);
    const old = b.textContent; b.textContent = b.dataset.done; setTimeout(() => b.textContent = old, 1500);
  }));
  $$("[data-copy-text]").forEach(b => b.addEventListener("click", async () => {
    await navigator.clipboard.writeText(b.dataset.copyText);
    const old = b.textContent; b.textContent = b.dataset.done; setTimeout(() => b.textContent = old, 1500);
  }));
  $$("textarea[data-save]").forEach(ta => {
    let timer;
    ta.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        const [caption, ...rest] = ta.value.split(/\n\s*\n(?=#)/);
        const fd = new FormData();
        fd.append("caption", caption.trim());
        fd.append("hashtags", rest.join(" "));
        post(ta.dataset.save, fd, false);
      }, 800);
    });
  });
  $$("form[data-caption-from]").forEach(f => f.addEventListener("submit", () => {
    f.querySelector("[name=caption]").value = $("#" + f.dataset.captionFrom).value;
  }));
  $$("form[data-confirm]").forEach(f => f.addEventListener("submit", e => { if (!confirm(f.dataset.confirm)) e.preventDefault(); }));

  // --- Возврат после оплаты: ждём подтверждения ---
  const pay = $("#pay");
  if (pay && pay.dataset.status !== "paid" && pay.dataset.status !== "cancelled") {
    const check = async () => {
      const d = await (await fetch(pay.dataset.url, { credentials: "same-origin" })).json();
      if (d.status !== pay.dataset.status) location.reload(); else setTimeout(check, 5000);
    };
    setTimeout(check, 2000);
  }

  // --- Превью стилей субтитров: слова подсвечиваются по очереди ---
  const tiles = $$(".sp-text[data-words]");
  if (tiles.length) {
    const reduceM = matchMedia("(prefers-reduced-motion: reduce)").matches;
    tiles.forEach(el => {
      const words = el.dataset.words.split(" ");
      el.innerHTML = words.map((w, i) => `<span class="w${i === words.length - 1 ? " kw" : ""}">${w}</span>`).join(" ");
    });
    let k = 0;
    const step = () => {
      tiles.forEach(el => { const ws = el.children; [...ws].forEach((w, i) => w.classList.toggle("on", i === k % ws.length)); });
      k++;
    };
    step();
    if (!reduceM) setInterval(step, 520);
  }

  // --- Готовые запросы ---
  $$("[data-preset]").forEach(b => b.addEventListener("click", () => {
    const ta = $("#prompt");
    ta.value = b.dataset.preset;
    $$("[data-preset]").forEach(x => x.classList.toggle("on", x === b));
    ta.focus();
  }));

  // --- Жанр монтажа «как у про»: подставляем стиль, длину, хук и эффекты ---
  $$("[data-genre]").forEach(b => b.addEventListener("click", () => {
    const on = !b.classList.contains("on");
    $$("[data-genre]").forEach(x => x.classList.toggle("on", on && x === b));
    $("#genre").value = on ? b.dataset.genre : "";
    if (!on) return;
    const gp = JSON.parse(b.dataset.gp || "{}");
    const set = (sel, v) => { const el = document.querySelector(sel); if (el) { el.checked = v; el.dispatchEvent(new Event("change", {bubbles: true})); } };
    if (gp.style) set(`input[name=caption_style][value="${gp.style}"]`, true);
    if (gp.hook) set(`input[name=hook][value="${gp.hook}"]`, true);
    const len = $("#clip_length"); if (len && gp.length) len.value = gp.length;
    (gp.on || []).forEach(n => set(`input[type=checkbox][name="${n}"]`, true));
    (gp.off || []).forEach(n => set(`input[type=checkbox][name="${n}"]`, false));
    const ta = $("#prompt");
    if (ta && (!ta.value.trim() || ta.dataset.auto === "1")) { ta.value = b.dataset.text; ta.dataset.auto = "1"; }
  }));
  const pta = $("#prompt"); if (pta) pta.addEventListener("input", () => { pta.dataset.auto = ""; });

  // --- AI переписывает подпись ---
  $$("[data-ai]").forEach(b => b.addEventListener("click", async () => {
    const box = b.closest(".pop");
    $$("[data-ai]", box).forEach(x => x.disabled = true);
    const fd = new FormData(); fd.append("tone", b.dataset.tone);
    try {
      const d = await (await post(b.dataset.ai, fd, false)).json();
      if (d.caption) { $("#" + b.dataset.target).value = d.caption; }
      const tl = $(".ai-title", box);
      tl.hidden = false; tl.textContent = d.error ? d.error : "→ " + d.title;
    } finally { $$("[data-ai]", box).forEach(x => x.disabled = false); }
  }));

  // --- Клипы, которые перемонтируются: ждём и обновляем страницу ---
  const busy = $$("[data-state]");
  if (busy.length) {
    const poll = async () => {
      for (const el of busy) {
        try {
          const d = await (await fetch(el.dataset.state, { credentials: "same-origin" })).json();
          if (d.status === "ready" || d.status === "failed") return location.reload();
        } catch (_) {}
      }
      setTimeout(poll, 4000);
    };
    setTimeout(poll, 3000);
  }

  // --- «Шар из точек» вместо обычной загрузки: мелкие точки, мягкий градиент как в iOS ---
  const orbs = $$("canvas[data-orb]");
  if (orbs.length) {
    const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
    const N = 1100, pts = [];
    for (let i = 0; i < N; i++) {  // точки равномерно по сфере (спираль Фибоначчи)
      const y = 1 - (i + 0.5) * 2 / N, r = Math.sqrt(1 - y * y), a = i * 2.399963;
      pts.push([Math.cos(a) * r, y, Math.sin(a) * r]);
    }
    const draw = (cv, t) => {
      const ctx = cv.getContext("2d"), dpr = window.devicePixelRatio || 1;
      const size = cv.clientWidth || cv.width;
      if (cv.width !== Math.round(size * dpr)) { cv.width = cv.height = Math.round(size * dpr); }
      const W = cv.width, R = W * 0.44, c = W / 2;
      ctx.clearRect(0, 0, W, W);
      const ry = t * 0.00035, rx = 0.35 + Math.sin(t * 0.00025) * 0.08;
      const cy = Math.cos(ry), sy = Math.sin(ry), cx = Math.cos(rx), sx = Math.sin(rx);
      const light = cv.hasAttribute("data-light");
      const dot = Math.max(0.55, W / 300);           // точки мелкие и ровные
      const shift = t * 0.02;                        // градиент медленно «перетекает»
      for (const [x, y, z] of pts) {
        const x1 = x * cy + z * sy, z1 = -x * sy + z * cy;
        const y2 = y * cx - z1 * sx, z2 = y * sx + z1 * cx;
        const d = (z2 + 1) / 2;                      // 0 — сзади, 1 — спереди
        if (d < 0.08) continue;
        const hue = light ? 0 : (215 + (x1 + y2) * 55 + Math.sin(shift * 0.05) * 25 + 360) % 360;
        ctx.globalAlpha = 0.08 + d * d * 0.92;
        ctx.fillStyle = light ? "#FFFFFF" : `hsl(${hue}, 90%, ${48 + d * 10}%)`;
        ctx.beginPath(); ctx.arc(c + x1 * R, c + y2 * R, dot * (0.55 + d * 0.75), 0, 6.2832); ctx.fill();
      }
      ctx.globalAlpha = 1;
    };
    const loop = t => { orbs.forEach(cv => { if (cv.offsetParent !== null) draw(cv, t); }); if (!still) requestAnimationFrame(loop); };
    requestAnimationFrame(loop);
  }
})();
