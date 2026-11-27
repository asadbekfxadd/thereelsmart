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

    const upload = (f) => new Promise(async (resolve, reject) => {
      const sign = await (await post("/upload/sign", { name: f.name, type: f.type || "video/mp4" })).json();
      if (sign.error) return reject(sign.error);
      const xhr = new XMLHttpRequest();
      xhr.open("PUT", sign.url);
      xhr.setRequestHeader("Content-Type", sign.type);
      if (!sign.direct) xhr.setRequestHeader("X-CSRF", window.CSRF);
      bar.hidden = false;
      xhr.upload.onprogress = e => { if (e.lengthComputable) bar.firstElementChild.style.width = (e.loaded / e.total * 100) + "%"; };
      xhr.onload = () => (xhr.status >= 200 && xhr.status < 300) ? resolve(sign.key) : reject(`upload ${xhr.status}`);
      xhr.onerror = () => reject("network");
      xhr.send(f);
    });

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
})();
