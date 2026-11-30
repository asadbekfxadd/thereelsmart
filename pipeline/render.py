"""Монтаж клипа: план нарезки (джамп-каты, слова-паразиты, punch-in зум), AI-кадрирование по лицу,
стили субтитров (ASS), прогресс-бар, логотип, улучшение звука и фоновая музыка.

Монтаж в два прохода, чтобы не держать кадры в памяти:
  1) каждый кусок режется отдельно, кадрируется под формат и (если нужно) приближается → piece_N.mkv
  2) куски склеиваются concat'ом, сверху субтитры/прогресс/логотип, звук нормализуется → готовый mp4
"""

import json
import os
import re
import subprocess

FONT = os.getenv("SUB_FONT", "Montserrat")
FPS = 30
ASPECTS = {"9:16": (1080, 1920), "4:5": (1080, 1350), "1:1": (1080, 1080), "16:9": (1920, 1080)}
W, H = ASPECTS["9:16"]  # совместимость: размер по умолчанию


class RenderError(Exception):
    pass


def frame_size(aspect):
    return ASPECTS.get(aspect or "9:16", ASPECTS["9:16"])


# ===================== стили субтитров =====================
# effect: color — активное слово другим цветом; pop — цвет + увеличение; box — «плашка» под словом;
#         glow — неоновое свечение; none — без подсветки.  pos — где строка субтитров (доля высоты кадра).
STYLES = {
    "karaoke": dict(size=88, upper=False, words=3, chars=22, color="FFFFFF", active="FFE500", outline="000000",
                    bord=7, shadow=2, effect="color", kw="3DDC84", pos=0.72),
    "hormozi": dict(size=116, upper=True, words=2, chars=16, color="FFFFFF", active="FFE500", outline="000000",
                    bord=9, shadow=4, effect="pop", kw="3DDC84", pos=0.68, popin=True),
    "beast": dict(size=150, upper=True, words=1, chars=14, color="FFFFFF", active="FFFFFF", outline="000000",
                  bord=11, shadow=7, effect="none", kw="FFE500", pos=0.62, popin=True, rotate=True),
    "box": dict(size=86, upper=False, words=3, chars=22, color="FFFFFF", active="FFFFFF", outline="111111",
                bord=4, shadow=0, effect="box", box="7C3AED", kw="FFE500", pos=0.72),
    "neon": dict(size=94, upper=True, words=3, chars=20, color="FFFFFF", active="00F0FF", outline="0A0A1F",
                 bord=6, shadow=0, effect="glow", glow="0E7C8C", kw="FF4FD8", pos=0.72),
    "pop": dict(size=136, upper=True, words=1, chars=14, color="FFFFFF", active="FFFFFF", outline="000000",
                bord=9, shadow=5, effect="none", kw="FFE500", pos=0.66, popin=True),
    "minimal": dict(size=66, upper=False, words=6, chars=34, color="FFFFFF", active="FFFFFF", outline="000000",
                    bord=0, shadow=3, effect="none", kw="FFFFFF", pos=0.80, back="78000000"),
    "bar": dict(size=62, upper=False, words=6, chars=34, color="FFFFFF", active="FFE500", outline="000000",
                bord=14, shadow=0, effect="color", kw="FFE500", pos=0.80, boxed=True),
}
STYLE_ORDER = ["karaoke", "hormozi", "beast", "box", "neon", "pop", "minimal", "bar"]

FILLER_RE = re.compile(r"^(э+|ээ+м*|эм+|м{2,}|мм+|а{2,}|ы{2,}|хм+|e{2,}|ee+m*|m{2,}|hm+|um+|uh+|uhm+|erm+|a{3,})$",
                       re.I)


def ass_color(hex_rgb, alpha="00"):
    """#RRGGBB → &HAABBGGRR (формат ASS)."""
    h = (hex_rgb or "FFFFFF").lstrip("#").upper()
    if len(h) != 6 or not re.fullmatch(r"[0-9A-F]{6}", h):
        h = "FFFFFF"
    return f"&H{alpha}{h[4:6]}{h[2:4]}{h[0:2]}"


def style_def(name, brand_color=None):
    st = dict(STYLES.get(name) or STYLES["karaoke"])
    if brand_color and re.fullmatch(r"#?[0-9A-Fa-f]{6}", brand_color):
        if st["effect"] in ("color", "pop", "glow"):
            st["active"] = brand_color.lstrip("#")
            if st["effect"] == "glow":  # свечение — тот же цвет, только темнее
                c = st["active"]
                st["glow"] = "".join(f"{int(c[i:i + 2], 16) // 2:02X}" for i in (0, 2, 4))
        elif st["effect"] == "box":
            st["box"] = brand_color.lstrip("#")
        else:
            st["kw"] = brand_color.lstrip("#")
    return st


def _norm(word):
    return re.sub(r"[^\w']+", "", (word or "").lower())


def is_filler(word):
    return bool(FILLER_RE.match(_norm(word)))


# ===================== подготовка клипов от AI =====================
def normalize_clips(raw, words, segments, duration, lo, hi, n):
    """Проверяем таймкоды AI, «прилипаем» к границам слов, убираем пересечения и мусор."""
    starts = sorted({round(w["start"], 3) for w in words}) or sorted({s["start"] for s in segments})
    ends = sorted({round(w["end"], 3) for w in words}) or sorted({s["end"] for s in segments})

    def snap(t, arr):
        return min(arr, key=lambda x: abs(x - t)) if arr else t

    out = []
    for c in raw:
        try:
            s, e = float(c.get("start", 0)), float(c.get("end", 0))
        except (TypeError, ValueError):
            continue
        s, e = max(0.0, s), min(duration, e)
        s, e = snap(s, starts), snap(e, ends)
        if e - s > hi * 1.25:  # слишком длинный — обрезаем по ближайшему концу слова
            e = max((x for x in ends if s + lo <= x <= s + hi), default=s + hi)
        if e - s < max(5.0, lo * 0.6):
            continue
        det = {}
        for k in ("hook", "flow", "value", "trend"):
            try:
                det[k] = int(max(0, min(100, int(c.get(k) or c.get(f"{k}_score") or 0))))
            except (TypeError, ValueError):
                det[k] = 0
        det["reason"] = str(c.get("reason") or "")[:400]
        out.append({**c, "start": round(s, 2), "end": round(min(e, duration), 2),
                    "score": int(max(0, min(100, int(c.get("score") or 50)))),
                    "title": str(c.get("title") or "")[:120], "caption": str(c.get("caption") or "")[:1500],
                    "hashtags": [str(h).lstrip("#").replace(" ", "")[:40] for h in (c.get("hashtags") or [])][:10],
                    "keywords": [_norm(k) for k in (c.get("keywords") or []) if _norm(k)][:12],
                    "details": det if any(det[k] for k in ("hook", "flow", "value", "trend")) or det["reason"] else {}})
    out.sort(key=lambda c: -c["score"])
    picked = []
    for c in out:
        if all(c["end"] <= p["start"] + 0.5 or c["start"] >= p["end"] - 0.5 for p in picked):
            picked.append(c)
        if len(picked) >= n:
            break
    return picked


# ===================== план нарезки =====================
def _q(t):
    """Округление до кадра — чтобы куски склеивались без рассинхрона."""
    return round(round(t * FPS) / FPS, 4)


def plan_pieces(words, start, end, *, jumpcuts=False, fillers=False, deleted=(), zoom=False, segments=None,
                max_gap=0.55, pad=0.12):
    """→ (pieces, kept_words). pieces: [{a, b, o, zoom, gap_before}] — a/b в секундах исходника, o — начало
    куска в готовом клипе. kept_words — слова клипа с временем готового клипа и индексом в расшифровке."""
    deleted = set(deleted or ())
    inside = [(i, w) for i, w in enumerate(words) if w["end"] > start and w["start"] < end]
    drop = {i for i, w in inside if i in deleted or (fillers and is_filler(w["word"]))}
    keep_words = [(i, w) for i, w in inside if i not in drop]

    if not (jumpcuts or drop):
        intervals = [(start, end)]
    else:
        intervals, cur, prev_end, drop_end = [], None, None, None
        for i, w in inside:
            ws, we = max(w["start"], start), min(w["end"], end)
            if i in drop:  # слово вырезаем: закрываем текущий кусок перед ним
                if cur is not None:
                    intervals.append((cur, min(prev_end + pad / 2, ws)))
                cur, drop_end = None, we
                continue
            if cur is None:
                if not intervals and drop_end is None:
                    cur = start
                else:
                    cur = max(drop_end or start, ws - pad / 2)
            elif jumpcuts and ws - prev_end > max_gap:
                intervals.append((cur, prev_end + pad))
                cur = ws - pad
            prev_end = we
        if cur is not None:
            tail = end if not jumpcuts or end - prev_end < max_gap else prev_end + pad
            intervals.append((cur, tail))
        intervals = _merge([(max(start, a), min(end, b)) for a, b in intervals if b - a > 0.2])
        if not intervals:
            intervals = [(start, end)]

    # punch-in зум: чередуем 100% / 112% на каждой склейке; без джамп-катов — режем по фразам
    if zoom:
        split = []
        bounds = sorted({s["start"] for s in (segments or []) if start + 2 < s["start"] < end - 2})
        for a, b in intervals:
            cuts = [t for t in bounds if a + 2.5 < t < b - 2.5]
            last = a
            for t in cuts:
                if t - last >= 2.5:
                    split.append((last, t))
                    last = t
            split.append((last, b))
        intervals = split

    pieces, o, prev_b = [], 0.0, None
    for k, (a, b) in enumerate(intervals):
        a, b = _q(a), _q(b)
        if b - a < 1 / FPS * 3:
            continue
        pieces.append({"a": a, "b": b, "o": round(o, 4), "zoom": 1.12 if zoom and k % 2 else 1.0,
                       "gap_before": prev_b is not None and a - prev_b > 0.02})
        o += b - a
        prev_b = b
    kept = []
    for i, w in keep_words:
        s_out, e_out = map_time(pieces, w["start"]), map_time(pieces, w["end"], end_side=True)
        if e_out - s_out > 0.02:
            kept.append({"word": w["word"], "start": s_out, "end": e_out, "idx": i})
    return pieces, kept


def _merge(iv):
    iv = sorted(iv)
    out = []
    for a, b in iv:
        if out and a <= out[-1][1] + 0.05:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def map_time(pieces, t, end_side=False):
    """Время исходника → время готового клипа (с учётом вырезанных кусков)."""
    for p in pieces:
        if p["a"] <= t <= p["b"]:
            return round(p["o"] + t - p["a"], 3)
        if t < p["a"]:
            return round(p["o"], 3)
    if pieces:
        last = pieces[-1]
        return round(last["o"] + last["b"] - last["a"], 3)
    return 0.0


def total_duration(pieces):
    return round(sum(p["b"] - p["a"] for p in pieces), 3)


# ===================== AI-кадрирование по лицу =====================
def _cascade_path():
    p = os.getenv("FACE_CASCADE")
    if p and os.path.exists(p):
        return p
    try:
        import cv2
        p = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
        return p if os.path.exists(p) else None
    except Exception:  # noqa: BLE001
        return None


def detect_faces(src, start, end, src_w, src_h, step=0.5):
    """Ищем самое крупное лицо раз в step секунд. → [(t, cx 0..1 или None)]. Без OpenCV — пустой список."""
    path = _cascade_path()
    if not path or src_w <= 0 or src_h <= 0:
        return []
    try:
        import cv2
        import numpy as np
    except Exception:  # noqa: BLE001
        return []
    sw = 480
    sh = max(2, int(round(sw * src_h / src_w / 2)) * 2)
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-i", src, "-t", f"{end - start:.3f}",
           "-vf", f"fps={1 / step:.4f},scale={sw}:{sh},format=gray", "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=600).stdout
    except subprocess.TimeoutExpired:
        return []
    n = len(raw) // (sw * sh)
    if not n:
        return []
    frames = np.frombuffer(raw[:n * sw * sh], dtype=np.uint8).reshape(n, sh, sw)
    cascade = cv2.CascadeClassifier(path)
    out = []
    for k, f in enumerate(frames):
        faces = cascade.detectMultiScale(f, scaleFactor=1.1, minNeighbors=5, minSize=(max(18, sh // 16),) * 2)
        if len(faces):
            x, y, w, h = max(faces, key=lambda r: r[2] * r[3])
            out.append((start + k * step, float((x + w / 2) / sw)))
        else:
            out.append((start + k * step, None))
    return out


def assign_framing(pieces, faces, jump=0.18):
    """Каждому куску — горизонтальный центр кадра. Если лицо резко «прыгает» (смена плана) — режем кусок.
    → (pieces, found) found=False, если лиц в клипе нет совсем."""
    pts = [(t, c) for t, c in faces if c is not None]
    if not pts:
        for p in pieces:
            p["cx"] = 0.5
        return pieces, False
    out = []
    for p in pieces:
        inner = [(t, c) for t, c in pts if p["a"] <= t < p["b"]]
        cuts = []
        for (t1, c1), (t2, c2) in zip(inner, inner[1:]):
            if abs(c2 - c1) > jump:
                cuts.append(_q((t1 + t2) / 2))
        bounds = [p["a"]] + [c for c in cuts if p["a"] + 1.0 < c < p["b"] - 1.0] + [p["b"]]
        for k, (a, b) in enumerate(zip(bounds, bounds[1:])):
            q = dict(p, a=a, b=b, o=round(p["o"] + a - p["a"], 4), gap_before=p["gap_before"] if k == 0 else False)
            vals = sorted(c for t, c in inner if a <= t < b)
            q["cx"] = vals[len(vals) // 2] if vals else None
            out.append(q)
    last = next((q["cx"] for q in out if q["cx"] is not None), 0.5)
    for q in out:  # куски без лица берут центр соседнего
        if q["cx"] is None:
            q["cx"] = last
        last = q["cx"]
    return out, True


# ===================== субтитры (ASS) =====================
def chunk_words(words, max_words=3, max_chars=22, max_gap=0.6):
    """Группируем слова в короткие фразы для экрана (2–3 слова — так читают Reels)."""
    chunks, cur = [], []
    for w in words:
        text = w["word"]
        if cur:
            gap = w["start"] - cur[-1]["end"]
            length = sum(len(x["word"]) + 1 for x in cur) + len(text)
            if len(cur) >= max_words or length > max_chars or gap > max_gap or re.search(r"[.!?…]$", cur[-1]["word"]):
                chunks.append(cur)
                cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return chunks


def _ts(t):
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _esc(text):
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def _sub_y(layout, src_w, src_h, out_w, out_h, pos):
    """Где ставить субтитры: при «кадре целиком» — под картинкой, иначе по стилю."""
    if layout == "blur" and src_w and src_h and src_w / src_h > out_w / out_h + 0.02:
        fg_h = out_w * src_h / src_w
        if fg_h < out_h * 0.75:
            return int((out_h + fg_h) / 2 + out_h * 0.075)
    return int(out_h * pos)


def build_ass(words, clip_start, clip_end, title, layout, src_w, src_h, translated_chunks=None, *,
              style="karaoke", brand_color=None, keywords=(), aspect="9:16", hook="full", handle="",
              words_in_clip_time=False, duration=None):
    """Субтитры клипа. words — слова с временем исходника (или уже клипа, если words_in_clip_time=True).
    translated_chunks — [(start, end, text)] для перевода: показываем фразами без подсветки слов."""
    out_w, out_h = frame_size(aspect)
    st = style_def(style, brand_color)
    k = out_w / 1080 if out_w < out_h else out_h / 1920 * 1.25  # масштаб шрифтов для разных форматов
    dur = duration if duration is not None else clip_end - clip_start
    offset = 0.0 if words_in_clip_time else clip_start
    sub_y = _sub_y(layout, src_w, src_h, out_w, out_h, st["pos"])
    margin_v = max(int(out_h * 0.1), out_h - sub_y)
    size = int(st["size"] * k)
    border_style = 3 if st.get("boxed") else 1
    back = ass_color("000000", "64") if not st.get("back") else f"&H{st['back']}"
    if st.get("boxed"):
        back = ass_color(st["outline"], "50")
    title_size = int(64 * k)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {out_w}
PlayResY: {out_h}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Sub,{FONT},{size},{ass_color(st['color'])},{ass_color(st['color'])},{ass_color(st['outline'] if not st.get('boxed') else '000000', '00' if not st.get('boxed') else '50')},{back},-1,0,0,0,100,100,0,0,{border_style},{int(st['bord'] * k)},{int(st['shadow'] * k)},2,{int(70 * k)},{int(70 * k)},{margin_v},1
Style: Title,{FONT},{title_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H8C000000,-1,0,0,0,100,100,0,0,3,{int(18 * k)},0,8,{int(90 * k)},{int(90 * k)},{int(out_h * 0.1)},1
Style: Handle,{FONT},{int(38 * k)},&H40FFFFFF,&H40FFFFFF,&H80000000,&H00000000,-1,0,0,0,100,100,0,0,1,{max(1, int(2 * k))},0,7,{int(40 * k)},{int(40 * k)},{int(50 * k)},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
    if title and hook != "off":
        t_end = min(dur, 4.5) if hook == "intro" else dur
        anim = r"{\fad(120,250)\fscx70\fscy70\t(0,180,\fscx100\fscy100)}" if hook == "intro" else r"{\fad(150,0)}"
        events.append(f"Dialogue: 1,{_ts(0)},{_ts(t_end)},Title,,0,0,0,,{anim}{_esc(title.upper() if st['upper'] and hook == 'intro' else title)}")
    if handle:
        events.append(f"Dialogue: 2,{_ts(0)},{_ts(dur)},Handle,,0,0,0,,{_esc(handle)}")

    up = (lambda s: s.upper()) if st["upper"] else (lambda s: s)
    kw = {_norm(x) for x in (keywords or ()) if _norm(x)}
    if translated_chunks:
        for s, e, text in translated_chunks:
            a, b = max(0.0, s - offset), min(dur, e - offset)
            if b > a:
                events.append(f"Dialogue: 0,{_ts(a)},{_ts(b)},Sub,,0,0,0,,{_esc(up(text))}")
        return header + "\n".join(events) + "\n"

    inside = [w for w in words if w["end"] - offset > 0 and w["start"] - offset < dur]
    chunks = chunk_words(inside, max_words=st["words"], max_chars=st["chars"])
    act, kwc, base = ass_color(st["active"]), ass_color(st["kw"]), ass_color(st["color"])
    for ci, chunk in enumerate(chunks):
        c_start = chunk[0]["start"]
        c_end = chunk[-1]["end"] + 0.15
        if ci + 1 < len(chunks):  # фраза не должна наезжать на следующую
            c_end = min(c_end, chunks[ci + 1][0]["start"])
        rot = ""
        if st.get("rotate"):
            rot = r"\frz" + ("-2" if ci % 2 else "2")
        for i, w in enumerate(chunk):
            a = (w["start"] if i else c_start) - offset
            b = (chunk[i + 1]["start"] if i + 1 < len(chunk) else c_end) - offset
            a, b = max(0.0, a), min(dur, b)
            if b <= a:
                continue
            parts = []
            for j, x in enumerate(chunk):
                word = _esc(up(x["word"]))
                is_kw = _norm(x["word"]) in kw
                color = kwc if is_kw else base
                if j == i and st["effect"] != "none":
                    if st["effect"] == "pop":
                        parts.append(f"{{\\c{act}&\\fscx115\\fscy115}}{word}{{\\c{base}&\\fscx100\\fscy100}}")
                    elif st["effect"] == "box":
                        bc = ass_color(st["box"])
                        parts.append(f"{{\\3c{bc}&\\bord{int(16 * k)}}}{word}{{\\3c{ass_color(st['outline'])}&\\bord{int(st['bord'] * k)}}}")
                    elif st["effect"] == "glow":
                        parts.append(f"{{\\c{act}&\\3c{ass_color(st['glow'])}&\\bord{int(5 * k)}\\blur5}}{word}{{\\c{base}&\\3c{ass_color(st['outline'])}&\\bord{int(st['bord'] * k)}\\blur0}}")
                    else:
                        parts.append(f"{{\\c{act}&\\fscx108\\fscy108}}{word}{{\\c{base}&\\fscx100\\fscy100}}")
                elif is_kw:
                    parts.append(f"{{\\c{color}&}}{word}{{\\c{base}&}}")
                else:
                    parts.append(word)
            lead = ""
            if st.get("popin") and i == 0:
                lead = r"{\fscx70\fscy70\t(0,90,\fscx100\fscy100)" + rot + "}"
            elif rot:
                lead = "{" + rot + "}"
            events.append(f"Dialogue: 0,{_ts(a)},{_ts(b)},Sub,,0,0,0,,{lead}{' '.join(parts)}")
    return header + "\n".join(events) + "\n"


def translated_phrases(words, clip_start, clip_end):
    """Фразы для перевода: границы берём те же, что у обычных субтитров, но крупнее (до 7 слов)."""
    inside = [w for w in words if w["end"] > clip_start and w["start"] < clip_end]
    chunks = chunk_words(inside, max_words=7, max_chars=42, max_gap=0.8)
    out = []
    for i, c in enumerate(chunks):
        end = c[-1]["end"] + 0.15
        if i + 1 < len(chunks):
            end = min(end, chunks[i + 1][0]["start"])
        out.append((c[0]["start"], end, " ".join(x["word"] for x in c)))
    return out


# ===================== ffmpeg =====================
def _even(x):
    return max(2, int(round(x / 2)) * 2)


def _frame_filter(layout, src_w, src_h, out_w, out_h, cx=0.5, zoom=1.0):
    """Фильтр кадрирования одного куска под формат out_w×out_h."""
    src_ar = src_w / src_h if src_w and src_h else 16 / 9
    out_ar = out_w / out_h
    if abs(src_ar - out_ar) < 0.03:
        f = f"scale={out_w}:{out_h}"
    elif layout in ("crop", "face") and src_ar > out_ar:
        sw, sh = _even(out_h * src_ar), out_h
        x = int(min(max(cx * sw - out_w / 2, 0), sw - out_w))
        f = f"scale={sw}:{sh},crop={out_w}:{out_h}:{x}:0"
    elif layout in ("crop", "face"):
        f = f"scale={out_w}:-2,crop={out_w}:{out_h}:0:(ih-{out_h})*0.4"
    else:
        f = (f"split=2[ba][bb];[ba]scale={out_w}:{out_h}:force_original_aspect_ratio=increase,crop={out_w}:{out_h},"
             f"boxblur=luma_radius=28:luma_power=2,eq=brightness=-0.08[bg];"
             f"[bb]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2")
    if zoom and zoom > 1.0:
        f += f",scale={_even(out_w * zoom)}:{_even(out_h * zoom)},crop={out_w}:{out_h}:(iw-{out_w})/2:(ih-{out_h})*0.42"
    return f + f",setsar=1,fps={FPS},format=yuv420p"


def _run(cmd, cwd=None, timeout=1800):
    res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RenderError(f"ffmpeg: {res.stderr[-600:]}")
    return res


def render_clip(src, out_path, start, end, ass_text, layout, workdir, fonts_dir=None, *, pieces=None,
                aspect="9:16", src_w=0, src_h=0, progress=False, progress_color="FFE500", audio=False,
                music_path=None, logo_path=None):
    """Собирает готовый клип. pieces — план из plan_pieces (без него — один кусок start..end)."""
    os.makedirs(workdir, exist_ok=True)
    out_w, out_h = frame_size(aspect)
    if not pieces:
        pieces = [{"a": start, "b": end, "o": 0.0, "zoom": 1.0, "gap_before": False, "cx": 0.5}]
    tag = f"{os.getpid()}_{int(start * 1000)}"
    # --- проход 1: куски ---
    listing = []
    for n, p in enumerate(pieces):
        piece = os.path.join(workdir, f"piece_{tag}_{n}.mkv")
        d = p["b"] - p["a"]
        vf = _frame_filter(layout, src_w, src_h, out_w, out_h, p.get("cx", 0.5), p.get("zoom", 1.0))
        af = "aresample=44100,aformat=sample_fmts=s16:channel_layouts=stereo"
        if p.get("gap_before") or (n + 1 < len(pieces) and pieces[n + 1].get("gap_before")):
            af += f",afade=t=in:d=0.012,afade=t=out:st={max(0.0, d - 0.015):.3f}:d=0.015"
        _run(["ffmpeg", "-y", "-v", "error", "-ss", f"{p['a']:.3f}", "-i", os.path.abspath(src), "-t", f"{d:.3f}",
              "-filter_complex", f"[0:v]{vf}[vout];[0:a]{af}[aout]", "-map", "[vout]", "-map", "[aout]",
              "-c:v", "libx264", "-preset", "ultrafast", "-crf", "15", "-g", str(FPS),
              "-c:a", "pcm_s16le", piece])
        listing.append(f"file '{piece}'")
    list_path = os.path.join(workdir, f"list_{tag}.txt")
    with open(list_path, "w") as f:
        f.write("\n".join(listing) + "\n")
    total = total_duration(pieces)

    # --- проход 2: склейка, субтитры, прогресс, логотип, звук ---
    ass_name = f"subs_{tag}.ass"
    with open(os.path.join(workdir, ass_name), "w", encoding="utf-8") as f:
        f.write(ass_text)
    fonts = f":fontsdir={fonts_dir}" if fonts_dir else ""
    inputs = ["-f", "concat", "-safe", "0", "-i", list_path]
    graph = ["[0:v]null[v0]"]
    vlast = "v0"
    idx = 1
    if progress:
        ph = max(8, int(out_h * 0.007))
        graph.append(f"color=c=0x{progress_color.lstrip('#')}:s={out_w}x{ph}:r={FPS}:d={total + 0.5:.3f}[pb]")
        graph.append(f"[{vlast}][pb]overlay=x='-W+W*t/{max(total, 0.1):.3f}':y=H-h:eval=frame:shortest=0[v1]")
        vlast = "v1"
    if logo_path and os.path.exists(logo_path):
        inputs += ["-i", logo_path]
        lw = int(out_w * 0.16)
        graph.append(f"[{idx}:v]scale={lw}:-1,format=rgba,colorchannelmixer=aa=0.88[lg]")
        graph.append(f"[{vlast}][lg]overlay=W-w-{int(out_w * 0.04)}:{int(out_h * 0.03)}[v2]")
        vlast = "v2"
        idx += 1
    graph.append(f"[{vlast}]ass={ass_name}{fonts}[v]")
    alast = "0:a"
    if music_path and os.path.exists(music_path):
        inputs += ["-stream_loop", "-1", "-i", music_path]
        graph.append(f"[{idx}:a]aresample=44100,aformat=channel_layouts=stereo,volume=0.22,"
                     f"atrim=0:{total:.3f}[m]")
        graph.append(f"[{alast}]asplit=2[vo][sc]")
        graph.append("[m][sc]sidechaincompress=threshold=0.02:ratio=9:attack=15:release=400[md]")
        graph.append("[vo][md]amix=inputs=2:duration=first:normalize=0[am]")
        alast = "am"
        idx += 1
    achain = "highpass=f=70,afftdn=nf=-25,loudnorm=I=-14:TP=-1.5:LRA=11," if audio else ""
    graph.append(f"[{alast}]{achain}aresample=44100[a]")
    cmd = ["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(graph),
           "-map", "[v]", "-map", "[a]", "-t", f"{total:.3f}",
           "-c:v", "libx264", "-preset", os.getenv("X264_PRESET", "veryfast"), "-crf", "20", "-pix_fmt", "yuv420p",
           "-r", str(FPS), "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-movflags", "+faststart",
           os.path.abspath(out_path)]
    try:
        _run(cmd, cwd=workdir)
    finally:
        for n in range(len(pieces)):
            try:
                os.remove(os.path.join(workdir, f"piece_{tag}_{n}.mkv"))
            except FileNotFoundError:
                pass
        for pth in (list_path, os.path.join(workdir, ass_name)):
            try:
                os.remove(pth)
            except FileNotFoundError:
                pass
    if not os.path.exists(out_path):
        raise RenderError("ffmpeg: нет файла")
    return out_path


def thumbnail(video, out_path, at=1.0):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", video, "-frames:v", "1",
                    "-vf", "scale=360:-2", "-q:v", "4", out_path], check=True, timeout=120)
    return out_path


def cover(video, out_path, at=1.0):
    """Обложка Reels в полном размере (кадр с заголовком) — для Instagram cover_url."""
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", video, "-frames:v", "1",
                    "-q:v", "3", out_path], check=True, timeout=120)
    return out_path


def plan_json(pieces):
    return json.dumps(pieces, ensure_ascii=False)
