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

# Свой шрифт в репозитории (Montserrat под именем ReelSans, лицензия OFL) — одинаковый рендер и замеры везде
FONTS_DIR = os.getenv("SUB_FONTS_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                       "fonts")
FONT = os.getenv("SUB_FONT", "ReelSans")
FONT_BLACK = FONT + " Black"
FONT_FILES = {False: "ReelSans-Bold.ttf", True: "ReelSans-Black.ttf"}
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
    "karaoke": dict(size=88, upper=False, words=3, color="FFFFFF", active="FFE500", outline="000000",
                    bord=7, shadow=2, effect="color", kw="3DDC84", pos=0.66),
    "hormozi": dict(size=112, upper=True, words=2, color="FFFFFF", active="FFE500", outline="000000",
                    bord=9, shadow=4, effect="pop", kw="3DDC84", pos=0.64, popin=True, black=True),
    "beast": dict(size=140, upper=True, words=1, color="FFFFFF", active="FFFFFF", outline="000000",
                  bord=11, shadow=7, effect="none", kw="FFE500", pos=0.60, popin=True, rotate=True, black=True),
    "box": dict(size=84, upper=False, words=3, color="FFFFFF", active="FFFFFF", outline="111111",
                bord=4, shadow=0, effect="box", box="7C3AED", kw="FFE500", pos=0.66),
    "neon": dict(size=90, upper=True, words=3, color="FFFFFF", active="00F0FF", outline="0A0A1F",
                 bord=6, shadow=0, effect="glow", glow="0E7C8C", kw="FF4FD8", pos=0.66),
    "pop": dict(size=128, upper=True, words=1, color="FFFFFF", active="FFFFFF", outline="000000",
                bord=9, shadow=5, effect="none", kw="FFE500", pos=0.62, popin=True, black=True),
    "minimal": dict(size=64, upper=False, words=6, color="FFFFFF", active="FFFFFF", outline="000000",
                    bord=0, shadow=3, effect="none", kw="FFFFFF", pos=0.68, back="78000000"),
    "bar": dict(size=60, upper=False, words=6, color="FFFFFF", active="FFE500", outline="000000",
                bord=14, shadow=0, effect="color", kw="FFE500", pos=0.68, boxed=True),
}
# Насколько активное слово больше обычного (для расчёта ширины строки)
ACTIVE_SCALE = {"pop": 1.15, "color": 1.08}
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

    def snap(t, arr, tol=0.8):  # к границе слова прилипаем, только если она рядом (у «экшена» слов может не быть)
        if not arr:
            return t
        best = min(arr, key=lambda x: abs(x - t))
        return best if abs(best - t) <= tol else t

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
        if e - s < lo * 0.6 and duration - s >= lo:  # AI дал слишком коротко — добираем до минимума
            e = min(duration, s + lo)
        if e - s < max(4.0, lo * 0.6):
            continue
        det = {}
        for k in ("hook", "flow", "value", "trend"):
            try:
                det[k] = int(max(0, min(100, int(c.get(k) or c.get(f"{k}_score") or 0))))
            except (TypeError, ValueError):
                det[k] = 0
        det["reason"] = str(c.get("reason") or "")[:400]
        if c.get("teaser_start") is not None and c.get("teaser_end") is not None:
            det["teaser"] = [c.get("teaser_start"), c.get("teaser_end")]
        em = [e for e in (c.get("emojis") or []) if isinstance(e, dict) and e.get("word") and e.get("emoji")]
        if em:
            det["emojis"] = [{"word": str(e["word"])[:40], "emoji": str(e["emoji"])[:8]} for e in em[:6]]
        out.append({**c, "start": round(s, 2), "end": round(min(e, duration), 2),
                    "score": int(max(0, min(100, int(c.get("score") or 50)))),
                    "title": str(c.get("title") or "")[:120], "caption": str(c.get("caption") or "")[:1500],
                    "hashtags": [str(h).lstrip("#").replace(" ", "")[:40] for h in (c.get("hashtags") or [])][:10],
                    "keywords": [_norm(k) for k in (c.get("keywords") or []) if _norm(k)][:12],
                    "details": det if any(det.get(k) for k in ("hook", "flow", "value", "trend", "reason", "teaser",
                                                                "emojis")) else {}})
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
                max_gap=0.55, pad=0.12, emphasis=(), teaser=None, rhythm=4.0, zoom_level=0.12):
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

    # Ритм как у монтажёров: что-то меняется в кадре каждые ~3–5 секунд (punch-in зум на склейке),
    # а на ключевом слове — резкий наезд. Без джамп-катов режем по фразам и по словам.
    emph_t = []
    if zoom:
        starts = [w["start"] for _, w in keep_words]
        emph_t = sorted(w["start"] for i, w in keep_words if i in set(emphasis))
        bounds = sorted({s["start"] for s in (segments or []) if start + 2 < s["start"] < end - 2})
        split = []
        for a, b in intervals:
            cuts = sorted(set([t for t in bounds if a + 2.5 < t < b - 2.5] +
                              [t for t in emph_t if a + 1.2 < t < b - 1.2]))
            last, pts = a, []
            for t in cuts:
                if t - last >= 1.2:
                    pts.append(t)
                    last = t
            # длинные куски без смены картинки — делим по ближайшему слову каждые ~rhythm секунд
            seg_bounds = [a] + pts + [b]
            final = []
            for x, y in zip(seg_bounds, seg_bounds[1:]):
                cur = x
                while y - cur > rhythm + 1.5:
                    target = cur + rhythm
                    cand = [t for t in starts if cur + rhythm - 1 <= t <= cur + rhythm + 1 and t < y - 1.5]
                    t = min(cand, key=lambda v: abs(v - target)) if cand else target
                    final.append((cur, t))
                    cur = t
                final.append((cur, y))
            split.extend(final)
        intervals = split

    pieces, o, prev_b, k = [], 0.0, None, 0
    if teaser:  # «холодное открытие»: самая сильная фраза клипа — в самом начале, потом клип с начала
        ta, tb = _q(teaser[0]), _q(teaser[1])
        if tb - ta >= 1.0:
            pieces.append({"a": ta, "b": tb, "o": 0.0, "zoom": round(1 + zoom_level * 1.25, 3) if zoom else 1.0,
                           "gap_before": False,
                           "teaser": True})
            o = tb - ta
    for a, b in intervals:
        a, b = _q(a), _q(b)
        if b - a < 1 / FPS * 3:
            continue
        z = 1.0
        if zoom:
            z = (round(1 + zoom_level * 1.65, 3) if any(abs(a - t) < 0.15 for t in emph_t)
                 else (round(1 + zoom_level, 3) if k % 2 else 1.0))
        pieces.append({"a": a, "b": b, "o": round(o, 4), "zoom": z,
                       "gap_before": bool(pieces) and (prev_b is None or a - prev_b > 0.02)})
        o += b - a
        prev_b = b
        k += 1
    main = [p for p in pieces if not p.get("teaser")]
    kept = []
    for tp in (p for p in pieces if p.get("teaser")):
        for i, w in keep_words:
            if w["end"] > tp["a"] and w["start"] < tp["b"]:
                s_out, e_out = map_time([tp], w["start"]), map_time([tp], w["end"], end_side=True)
                if e_out - s_out > 0.02:
                    kept.append({"word": w["word"], "start": s_out, "end": e_out, "idx": i, "teaser": True})
    for i, w in keep_words:
        s_out, e_out = map_time(main, w["start"]), map_time(main, w["end"], end_side=True)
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
    """Время исходника → время готового клипа (с учётом вырезанных кусков; повтор-замедление пропускаем)."""
    pieces = [p for p in pieces if not p.get("replay")]
    for p in pieces:
        if p["a"] <= t <= p["b"]:
            return round(p["o"] + t - p["a"], 3)
        if t < p["a"]:
            return round(p["o"], 3)
    if pieces:
        last = pieces[-1]
        return round(last["o"] + last["b"] - last["a"], 3)
    return 0.0


def piece_len(p):
    """Длина куска в готовом клипе (замедленный повтор длиннее исходника)."""
    return (p["b"] - p["a"]) / max(0.1, p.get("speed", 1.0))


def total_duration(pieces):
    return round(sum(piece_len(p) for p in pieces), 3)


def add_replay(pieces, kept, t, *, speed=0.5, before=0.9, after=0.6, zoom=1.25):
    """Профи-приём хайлайтов: самый сильный удар сразу повторяется замедленно и крупнее.
    Кусок с ударом режем в точке t+after, вставляем повтор [t-before, t+after] на скорости speed.
    Слова после вставки сдвигаются, во время повтора субтитров нет. → (pieces, kept, replay_out_time)."""
    main = [p for p in pieces if not p.get("teaser")]
    if not main:
        return pieces, kept, None
    lo, hi = main[0]["a"], main[-1]["b"]
    ra, rb = max(lo, t - before), min(hi, t + after)
    if rb - ra < 0.6:
        return pieces, kept, None
    out, ins = [], None
    for p in pieces:
        if ins is None and not p.get("teaser") and p["a"] <= rb <= p["b"]:
            if rb - p["a"] > 0.02:
                out.append(dict(p, b=_q(rb)))
            ins = len(out)
            out.append({"a": _q(ra), "b": _q(rb), "o": 0.0, "zoom": round(max(zoom, p.get("zoom", 1.0)), 3),
                        "gap_before": True, "replay": True, "speed": speed, "hit": _q(t)})
            if p["b"] - rb > 0.05:
                out.append(dict(p, a=_q(rb), gap_before=True))
        else:
            out.append(p)
    if ins is None:
        return pieces, kept, None
    o = 0.0
    for p in out:
        p["o"] = round(o, 4)
        o += piece_len(p)
    r_out = out[ins]["o"]
    shift = piece_len(out[ins])
    new_kept = []
    for w in kept:
        if not w.get("teaser") and w["start"] >= r_out - 0.01:
            w = dict(w, start=round(w["start"] + shift, 3), end=round(w["end"] + shift, 3))
        new_kept.append(w)
    return out, new_kept, r_out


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
        if p.get("speed", 1.0) != 1.0:  # повтор не дробим — один план
            vals = sorted(c for _, c in inner)
            out.append(dict(p, cx=vals[len(vals) // 2] if vals else None))
            continue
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
# Безопасные зоны Reels (1080×1920): сверху ~14% и снизу ~30–35% кадр закрывает интерфейс Instagram,
# справа — колонка кнопок. Субтитры, заголовок и логотип держим внутри безопасной зоны,
# а ширину каждой строки меряем по настоящему шрифту — ни одна строка не выходит за кадр.
SAFE = {
    "9:16": dict(side=0.11, top=0.14, sub_bottom=0.68),
    "4:5": dict(side=0.07, top=0.07, sub_bottom=0.86),
    "1:1": dict(side=0.07, top=0.07, sub_bottom=0.86),
    "16:9": dict(side=0.07, top=0.08, sub_bottom=0.88),
}
_FONT_CACHE = {}
NL = "\\N"  # перенос строки в ASS


def _pil_font(black=False):
    """Шрифт для замеров (PIL). → (font, высота строки в единицах PIL) или None."""
    if black not in _FONT_CACHE:
        try:
            from PIL import ImageFont
            path = os.path.join(FONTS_DIR, FONT_FILES[black])
            f = ImageFont.truetype(path, 200)
            # libass (как VSFilter) считает размер шрифта = winAscent + winDescent, а не em
            _FONT_CACHE[black] = (f, 200 * _win_height(path))
        except Exception:  # noqa: BLE001 — без PIL меряем приблизительно
            _FONT_CACHE[black] = None
    return _FONT_CACHE[black]


def _win_height(path):
    """(usWinAscent + usWinDescent) / unitsPerEm из таблиц шрифта (без лишних зависимостей)."""
    import struct
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        num = struct.unpack(">H", data[4:6])[0]
        tables = {}
        for i in range(num):
            tag, _, off, _ = struct.unpack(">4sIII", data[12 + 16 * i:28 + 16 * i])
            tables[tag] = off
        upm = struct.unpack(">H", data[tables[b"head"] + 18:tables[b"head"] + 20])[0]
        o = tables[b"OS/2"]
        win_asc, win_desc = struct.unpack(">HH", data[o + 74:o + 78])
        return (win_asc + win_desc) / upm
    except Exception:  # noqa: BLE001
        return 1.562  # Montserrat


def text_width(text, size, black=False):
    """Ширина текста в пикселях кадра при размере шрифта ASS `size` (как считает libass)."""
    f = _pil_font(black)
    if f:
        font, line_h = f
        return font.getlength(text) * size / line_h
    return sum(0.72 if ch.isupper() else 0.6 for ch in text) * size


def safe_area(aspect, layout, src_w, src_h, size, lines=1):
    """→ dict(max_w, margin_lr, sub_bottom_px, top_px) для формата."""
    out_w, out_h = frame_size(aspect)
    z = SAFE.get(aspect, SAFE["9:16"])
    margin = int(out_w * z["side"])
    bottom = out_h * z["sub_bottom"]
    fg = fg_box(aspect, src_w, src_h) if layout == "blur" else None
    if fg:  # «кадр целиком»: субтитры сразу под картинкой, но не ниже безопасной зоны
        bottom = min(bottom, fg[1] + out_h * 0.02 + size * 1.25 * lines)
    return {"max_w": out_w - 2 * margin, "margin": margin, "bottom": int(bottom), "top": int(out_h * z["top"])}


FG_Y = {"9:16": 0.40}  # в 9:16 картинку поднимаем повыше — под ней место для субтитров


def fg_box(aspect, src_w, src_h):
    """Где окажется картинка в режиме «кадр целиком»: (top, bottom) в пикселях или None, если она во весь кадр."""
    out_w, out_h = frame_size(aspect)
    if not (src_w and src_h) or src_w / src_h <= out_w / out_h + 0.02:
        return None
    fg_h = out_w * src_h / src_w
    if fg_h > out_h * 0.8:
        return None
    top = (out_h - fg_h) * FG_Y.get(aspect, 0.5)
    return top, top + fg_h


def chunk_words(words, max_words=3, max_chars=None, max_gap=0.6, fits=None):
    """Группируем слова в короткие фразы для экрана (2–3 слова — так читают Reels).
    fits(list_of_words) → помещается ли фраза в одну строку (по настоящей ширине шрифта)."""
    chunks, cur = [], []
    for w in words:
        if cur:
            gap = w["start"] - cur[-1]["end"]
            too_long = (fits and not fits(cur + [w])) or (
                max_chars and sum(len(x["word"]) + 1 for x in cur) + len(w["word"]) > max_chars)
            if len(cur) >= max_words or too_long or gap > max_gap or re.search(r"[.!?…]$", cur[-1]["word"]):
                chunks.append(cur)
                cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return chunks


def wrap_text(text, size, max_w, black=False, max_lines=2, min_scale=0.6):
    """Перенос строки по ширине. → (строки, масштаб). Сначала переносим, потом при необходимости уменьшаем."""
    words = text.split()
    scale = 1.0
    while True:
        lines, cur = [], ""
        for w in words:
            cand = (cur + " " + w).strip()
            if cur and text_width(cand, size * scale, black) > max_w:
                lines.append(cur)
                cur = w
            else:
                cur = cand
        if cur:
            lines.append(cur)
        widest = max((text_width(x, size * scale, black) for x in lines), default=0)
        if (len(lines) <= max_lines and widest <= max_w) or scale <= min_scale:
            if widest > max_w:  # одно огромное слово — уменьшаем дальше, пока не влезет
                scale *= max_w / widest
            return lines, scale
        scale = max(min_scale, scale * 0.92)


def _ts(t):
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _esc(text):
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def _split_long(word, size, max_w, black):
    """Очень длинное слово (узбекские суффиксы!) — делим переносом на две строки."""
    if len(word) < 10 or text_width(word, size, black) <= max_w * 1.6:
        return [word]
    mid = len(word) // 2
    hy = [i for i, ch in enumerate(word) if ch in "-–—" and 2 < i < len(word) - 3]
    if hy:  # уже есть дефис — переносим по нему, второй дефис не добавляем
        i = min(hy, key=lambda i: abs(i - mid))
        return [word[:i + 1], word[i + 1:]]
    vowels = set("aeiouаеёиоуыэюя")
    best = min(range(3, len(word) - 3),
               key=lambda i: abs(i - mid) + (0 if word[i - 1].lower() in vowels else 2))
    return [word[:best] + "-", word[best:]]


def build_ass(words, clip_start, clip_end, title, layout, src_w, src_h, translated_chunks=None, *,
              style="karaoke", brand_color=None, keywords=(), aspect="9:16", hook="full", handle="",
              words_in_clip_time=False, duration=None, logo=False, extra_texts=()):
    """Субтитры клипа. words — слова с временем исходника (или уже клипа, если words_in_clip_time=True).
    translated_chunks — [(start, end, text)] для перевода: показываем фразами без подсветки слов."""
    out_w, out_h = frame_size(aspect)
    st = style_def(style, brand_color)
    black = bool(st.get("black"))
    font = FONT_BLACK if black else FONT
    k = out_w / 1080 if out_w < out_h else out_h / 1920 * 1.25  # масштаб шрифтов для разных форматов
    dur = duration if duration is not None else clip_end - clip_start
    offset = 0.0 if words_in_clip_time else clip_start
    size = int(st["size"] * k)
    bord = int(st["bord"] * k)
    lines_hint = 2 if translated_chunks else 1
    area = safe_area(aspect, layout, src_w, src_h, size, lines_hint)
    max_w = area["max_w"]
    margin_v = out_h - area["bottom"]
    border_style = 3 if st.get("boxed") else 1
    back = ass_color("000000", "64") if not st.get("back") else f"&H{st['back']}"
    outline_c = ass_color(st["outline"])
    if st.get("boxed"):
        back, outline_c = ass_color(st["outline"], "50"), ass_color("000000", "50")
    title_size = int(64 * k)
    hsize = int(36 * k)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {out_w}
PlayResY: {out_h}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Sub,{font},{size},{ass_color(st['color'])},{ass_color(st['color'])},{outline_c},{back},{0 if black else -1},0,0,0,100,100,0,0,{border_style},{bord},{int(st['shadow'] * k)},2,{area['margin']},{area['margin']},{margin_v},1
Style: Title,{FONT},{title_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H8C000000,-1,0,0,0,100,100,0,0,3,{int(16 * k)},0,8,{area['margin']},{area['margin']},{area['top']},1
Style: Overlay,{FONT},{int(72 * k)},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,{int(5 * k)},{int(2 * k)},5,{area['margin']},{area['margin']},0,1
Style: Handle,{FONT},{hsize},&H30FFFFFF,&H30FFFFFF,&H80000000,&H00000000,-1,0,0,0,100,100,0,0,1,{max(1, int(2 * k))},0,7,{int(out_w * 0.06)},{int(out_w * 0.06)},{int(out_h * 0.075)},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
    up = (lambda s: s.upper()) if st["upper"] else (lambda s: s)
    if title and hook != "off":
        t_end = min(dur, 4.5) if hook == "intro" else dur
        text = title.upper() if st["upper"] and hook == "intro" else title
        t_lines, t_scale = wrap_text(_esc(text), title_size, max_w - 2 * int(16 * k), False, max_lines=3)
        fs = f"\\fs{int(title_size * t_scale)}" if t_scale < 0.999 else ""
        anim = (r"{\fad(120,250)\fscx70\fscy70\t(0,180,\fscx100\fscy100)" + fs + "}") if hook == "intro" \
            else (r"{\fad(150,0)" + fs + "}")
        events.append(f"Dialogue: 1,{_ts(0)},{_ts(t_end)},Title,,0,0,0,,{anim}{NL.join(t_lines)}")
    if handle:
        h = _esc(handle)[:32]
        hw = text_width(h, hsize, False)
        room = out_w * (0.55 if logo else 0.88)
        fs = f"{{\\fs{int(hsize * room / hw)}}}" if hw > room else ""
        events.append(f"Dialogue: 2,{_ts(0)},{_ts(dur)},Handle,,0,0,0,,{fs}{h}")

    for tx in extra_texts or ():  # надписи, которые клиент добавил сам в редакторе
        tsz = int(tx["size"] * k)
        lines, sc = wrap_text(_esc(tx["text"]), tsz, max_w, False, max_lines=4)
        an = {"top": 8, "middle": 5, "bottom": 2}[tx["pos"]]
        mv = {"top": area["top"] + int(out_h * 0.1), "middle": 0, "bottom": out_h - area["bottom"]}[tx["pos"]]
        col = ass_color(tx["color"])
        box = (f"\\bord{int(16 * k)}\\3c{ass_color('111111')}&" if tx["box"]
               else f"\\bord{int(5 * k)}\\3c&H000000&")
        bs = f"\\an{an}"
        events.append(f"Dialogue: 3,{_ts(tx['start'])},{_ts(tx['end'])},Overlay,,{area['margin']},{area['margin']},{mv},,"
                      f"{{{bs}\\fs{int(tsz * sc)}\\c{col}&{box}\\fad(120,120)}}{NL.join(lines)}")
    if translated_chunks:
        for s, e, text in translated_chunks:
            a, b = max(0.0, s - offset), min(dur, e - offset)
            if b <= a:
                continue
            lines, scale = wrap_text(_esc(up(text)), size, max_w - 2 * bord, black, max_lines=2)
            fs = f"{{\\fs{int(size * scale)}}}" if scale < 0.999 else ""
            events.append(f"Dialogue: 0,{_ts(a)},{_ts(b)},Sub,,0,0,0,,{fs}{NL.join(lines)}")
        return header + "\n".join(events) + "\n"

    act_scale = ACTIVE_SCALE.get(st["effect"], 1.0)
    extra = 2 * bord + (2 * int(16 * k) - 2 * bord if st["effect"] == "box" else 0) + (8 * k if st.get("rotate") else 0)

    def line_w(ws, scale=1.0):
        texts = [up(x["word"]) for x in ws]
        full = text_width(" ".join(texts), size * scale, black)
        biggest = max(text_width(x, size * scale, black) for x in texts)
        return full + biggest * (act_scale - 1) + extra * scale

    inside = [w for w in words if w["end"] - offset > 0 and w["start"] - offset < dur]
    chunks = chunk_words(inside, max_words=st["words"], fits=lambda ws: line_w(ws) <= max_w)
    act, kwc, base = ass_color(st["active"]), ass_color(st["kw"]), ass_color(st["color"])
    kw = {_norm(x) for x in (keywords or ()) if _norm(x)}
    for ci, chunk in enumerate(chunks):
        c_start = chunk[0]["start"]
        c_end = chunk[-1]["end"] + 0.15
        if ci + 1 < len(chunks):  # фраза не должна наезжать на следующую
            c_end = min(c_end, chunks[ci + 1][0]["start"])
        # одно слово шире экрана: делим переносом или уменьшаем шрифт фразы
        pieces = [_split_long(up(x["word"]), size, max_w, black) for x in chunk]
        width = line_w(chunk) if all(len(p) == 1 for p in pieces) else max(
            text_width(part, size, black) * act_scale + extra for p in pieces for part in p)
        f = min(1.0, max_w / width) if width > 0 else 1.0
        B = max(20, int(100 * f))  # базовый масштаб фразы, %
        rot = (r"\frz" + ("-2" if ci % 2 else "2")) if st.get("rotate") else ""
        for i, w in enumerate(chunk):
            a = (w["start"] if i else c_start) - offset
            b = (chunk[i + 1]["start"] if i + 1 < len(chunk) else c_end) - offset
            a, b = max(0.0, a), min(dur, b)
            if b <= a:
                continue
            parts = []
            for j, x in enumerate(chunk):
                word = "\\N".join(_esc(p) for p in pieces[j])
                is_kw = _norm(x["word"]) in kw
                color = kwc if is_kw else base
                reset = f"\\fscx{B}\\fscy{B}"
                if j == i and st["effect"] != "none":
                    if st["effect"] in ("pop", "color"):
                        sc = int(B * act_scale)
                        parts.append(f"{{\\c{act}&\\fscx{sc}\\fscy{sc}}}{word}{{\\c{base}&{reset}}}")
                    elif st["effect"] == "box":
                        bc = ass_color(st["box"])
                        parts.append(f"{{\\3c{bc}&\\bord{int(16 * k)}}}{word}{{\\3c{outline_c}&\\bord{bord}}}")
                    elif st["effect"] == "glow":
                        parts.append(f"{{\\c{act}&\\3c{ass_color(st['glow'])}&\\bord{int(5 * k)}\\blur5}}{word}"
                                     f"{{\\c{base}&\\3c{outline_c}&\\bord{bord}\\blur0}}")
                elif is_kw:
                    parts.append(f"{{\\c{color}&}}{word}{{\\c{base}&}}")
                else:
                    parts.append(word)
            if st.get("popin") and i == 0:
                lo = int(B * 0.7)
                lead = f"{{\\fscx{lo}\\fscy{lo}\\t(0,90,\\fscx{B}\\fscy{B}){rot}}}"
            else:
                lead = f"{{\\fscx{B}\\fscy{B}{rot}}}" if (B != 100 or rot) else ""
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


COLOR_PRESETS = {
    "vivid": "eq=contrast=1.06:saturation=1.12:brightness=0.005,unsharp=5:5:0.35:5:5:0",
    "warm": "colorbalance=rs=0.05:gs=0.01:bs=-0.05:rm=0.04:bm=-0.03,eq=saturation=1.08,unsharp=5:5:0.25:5:5:0",
    "cool": "colorbalance=rs=-0.04:bs=0.06:bm=0.03,eq=saturation=1.04:contrast=1.04",
    "bw": "hue=s=0,eq=contrast=1.12:brightness=0.01,unsharp=5:5:0.3:5:5:0",
    "cinema": "colorbalance=rs=-0.04:bs=0.05:rh=0.06:bh=-0.05,eq=contrast=1.1:saturation=0.92,unsharp=5:5:0.25:5:5:0",
}


SC = "flags=lanczos+accurate_rnd+full_chroma_int"   # самое чёткое масштабирование в ffmpeg
SHARP = "unsharp=5:5:0.55:3:3:0"                    # лёгкая резкость после увеличения (без ореолов)
HDR_TONEMAP = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
               "zscale=t=bt709:m=bt709:r=tv,format=yuv420p")


def _has_zscale():
    if "z" not in _has_zscale.__dict__:
        try:
            out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, timeout=20).stdout
            _has_zscale.z = " zscale " in out
        except Exception:  # noqa: BLE001
            _has_zscale.z = False
    return _has_zscale.z


def _region(rw, rh, out_h):
    """Вырезали кусок rw×rh исходника → масштабируем в кадр; резкость, если сильно увеличиваем."""
    up = out_h / max(1, rh)
    return SHARP if up > 1.2 else ""


def _frame_filter(layout, src_w, src_h, out_w, out_h, cx=0.5, zoom=1.0, color=False, path=None, cw=None,
                  speed=1.0, hdr=False, fps=FPS):
    """Фильтр кадрирования одного куска под формат out_w×out_h.
    Качество: сначала вырезаем нужный кусок в родном разрешении, потом ОДИН раз масштабируем (lanczos);
    зум — это просто кусок поменьше, а не второе увеличение. HDR с iPhone переводим в обычный цвет (иначе серо).
    layout="track": камера едет по path (см. tracking.py); cw — ширина кадра в долях исходника."""
    aspect = next((a for a, wh in ASPECTS.items() if wh == (out_w, out_h)), "9:16")
    fy = FG_Y.get(aspect, 0.5)
    src_w, src_h = src_w or out_w, src_h or out_h
    src_ar = src_w / src_h
    out_ar = out_w / out_h
    z = max(1.0, zoom or 1.0)
    pre = (HDR_TONEMAP + ",") if hdr and _has_zscale() else ""

    def blur_bg():
        return (f"scale={out_w}:{out_h}:force_original_aspect_ratio=increase,crop={out_w}:{out_h},"
                f"boxblur=luma_radius=28:luma_power=2,eq=brightness=-0.08")

    def fill(rw, rh, x, y):
        rw, rh = _even(rw), _even(rh)
        sh = _region(rw, rh, out_h)
        return f"crop={rw}:{rh}:{x}:{y},scale={out_w}:{out_h}:{SC}" + (f",{sh}" if sh else "")

    if layout == "track" and src_ar > out_ar + 0.03 and path:
        from . import tracking
        share = out_ar / src_ar
        cw = max(share, min(1.0, cw or share))
        rw = _even(src_w * cw)
        x = tracking.x_expr(path, src_w, rw, speed)
        if cw <= share * 1.001:
            f = fill(rw, src_h, x, 0)
        else:  # бойцы разошлись — кадр шире, на размытом фоне, чтобы оба целиком
            sh = _region(rw, src_h, out_w * src_h / rw)
            f = (f"split=2[ba][bb];[ba]{blur_bg()}[bg];[bb]crop={rw}:{src_h}:{x}:0,scale={out_w}:-2:{SC}"
                 + (f",{sh}" if sh else "") + f"[fg];[bg][fg]overlay=(W-w)/2:(H-h)*{fy}")
    elif abs(src_ar - out_ar) < 0.03:
        rw, rh = src_w / z, src_h / z
        f = fill(rw, rh, f"{(src_w - _even(rw)) / 2:.0f}", f"{(src_h - _even(rh)) * 0.42:.0f}")
    elif layout in ("crop", "face", "track") and src_ar > out_ar:
        rh = src_h / z
        rw = rh * out_ar
        x = int(min(max(cx * src_w - rw / 2, 0), src_w - _even(rw)))
        f = fill(rw, rh, x, f"{(src_h - _even(rh)) * 0.42:.0f}")
    elif layout in ("crop", "face", "track"):
        rw = src_w / z
        rh = rw / out_ar
        f = fill(rw, rh, f"{(src_w - _even(rw)) / 2:.0f}", f"{max(0, src_h - _even(rh)) * 0.4:.0f}")
    else:
        fg_h = out_w / src_ar if src_ar > out_ar else out_h
        sh = _region(src_w, src_h, fg_h)
        f = (f"split=2[ba][bb];[ba]{blur_bg()}[bg];[bb]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:{SC}"
             + (f",{sh}" if sh else "") + f"[fg];[bg][fg]overlay=(W-w)/2:(H-h)*{fy}")
        if z > 1.0:
            f += (f",scale={_even(out_w * z)}:{_even(out_h * z)}:{SC},"
                  f"crop={out_w}:{out_h}:(iw-{out_w})/2:(ih-{out_h})*0.42")
    preset = "vivid" if color is True else (color or "none")
    if preset in COLOR_PRESETS:  # цветокоррекция: сочнее/теплее/кино — без «инстаграм-фильтра»
        f += "," + COLOR_PRESETS[preset]
    return pre + f + f",setsar=1,fps={fps},format=yuv420p"


def _run(cmd, cwd=None, timeout=1800):
    res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RenderError(f"ffmpeg: {res.stderr[-600:]}")
    return res


def render_clip(src, out_path, start, end, ass_text, layout, workdir, fonts_dir=None, *, pieces=None,
                aspect="9:16", src_w=0, src_h=0, progress=False, progress_color="FFE500", audio=False,
                music_path=None, logo_path=None, color=False, sfx_path=None, emojis=(), logo_pos="tr",
                logo_size=0.16, logo_opacity=0.88, voice_vol=1.0, music_vol=0.22, sfx_vol=0.45, hdr=False, fps=None, promo=None):
    """Собирает готовый клип. pieces — план из plan_pieces (без него — один кусок start..end).
    emojis — [(t_start, t_end, png, x, y)]; sfx_path — дорожка звуковых эффектов (wav).
    promo — {lang, site}: плашка TheReelSmart на весь клип + рекламная концовка (бесплатный тариф)."""
    os.makedirs(workdir, exist_ok=True)
    out_w, out_h = frame_size(aspect)
    fps = int(fps or FPS)  # 60 к/с для спорта, если исходник снят в 60 — движение плавнее
    if not pieces:
        pieces = [{"a": start, "b": end, "o": 0.0, "zoom": 1.0, "gap_before": False, "cx": 0.5}]
    tag = f"{os.getpid()}_{int(start * 1000)}"
    # --- проход 1: куски ---
    listing = []
    for n, p in enumerate(pieces):
        piece = os.path.join(workdir, f"piece_{tag}_{n}.mkv")
        d = p["b"] - p["a"]
        sp = max(0.25, min(1.0, p.get("speed", 1.0)))
        vf = _frame_filter(layout, src_w, src_h, out_w, out_h, p.get("cx", 0.5), p.get("zoom", 1.0), color=color,
                           path=p.get("path"), cw=p.get("cw"), speed=sp, hdr=hdr, fps=fps)
        af = "aresample=44100,aformat=sample_fmts=s16:channel_layouts=stereo"
        if sp < 0.999:  # замедленный повтор: кадры растягиваем, звук тише и медленнее (под «бум»)
            vf = f"setpts=PTS/{sp:.3f},fps={fps}," + vf
            af += f",atempo={max(0.5, sp):.3f},volume=0.45"
            d = d / sp
        if p.get("gap_before") or (n + 1 < len(pieces) and pieces[n + 1].get("gap_before")):
            af += f",afade=t=in:d=0.012,afade=t=out:st={max(0.0, d - 0.015):.3f}:d=0.015"
        _run(["ffmpeg", "-y", "-v", "error", "-ss", f"{p['a']:.3f}", "-i", os.path.abspath(src), "-t", f"{d:.3f}",
              "-filter_complex", f"[0:v]{vf}[vout];[0:a]{af}[aout]", "-map", "[vout]", "-map", "[aout]",
              "-c:v", "libx264", "-preset", "ultrafast", "-crf", "10", "-g", str(fps),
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
    fonts_dir = fonts_dir or (FONTS_DIR if os.path.isdir(FONTS_DIR) else None)
    fonts = f":fontsdir={fonts_dir}" if fonts_dir else ""
    inputs = ["-f", "concat", "-safe", "0", "-i", list_path]
    graph = ["[0:v]null[v0]"]
    vlast = "v0"
    idx = 1
    if progress:
        ph = max(8, int(out_h * 0.007))
        graph.append(f"color=c=0x{progress_color.lstrip('#')}:s={out_w}x{ph}:r={fps}:d={total + 0.5:.3f}[pb]")
        # в 9:16 низ закрыт интерфейсом Instagram (у него своя полоска) — наш прогресс-бар сверху
        py = "0" if out_h > out_w else "H-h"
        graph.append(f"[{vlast}][pb]overlay=x='-W+W*t/{max(total, 0.1):.3f}':y={py}:eval=frame:shortest=0[v1]")
        vlast = "v1"
    if logo_path and os.path.exists(logo_path):
        inputs += ["-i", logo_path]
        # логотип: по умолчанию справа сверху, ниже шапки Instagram и выше заголовка
        lw, lh = int(out_w * logo_size), int(out_h * (0.055 if out_h > out_w else 0.09) * logo_size / 0.16)
        mx = int(out_w * 0.06)
        top = int(out_h * (0.078 if out_h > out_w else 0.04))
        bottom = int(out_h * (0.70 if out_h > out_w else 0.9))  # снизу — выше зоны подписи Instagram
        xy = {"tr": (f"W-w-{mx}", str(top)), "tl": (str(mx), str(top)), "tc": ("(W-w)/2", str(top)),
              "br": (f"W-w-{mx}", f"{bottom}-h"), "bl": (str(mx), f"{bottom}-h")}[logo_pos if logo_pos in
                                                                                ("tr", "tl", "tc", "br", "bl") else "tr"]
        graph.append(f"[{idx}:v]scale=w={lw}:h={lh}:force_original_aspect_ratio=decrease,format=rgba,"
                     f"colorchannelmixer=aa={logo_opacity:.2f}[lg]")
        graph.append(f"[{vlast}][lg]overlay={xy[0]}:{xy[1]}[v2]")
        vlast = "v2"
        idx += 1
    for n, (ea, eb, png, ex, ey) in enumerate(e for e in emojis if os.path.exists(e[2])):
        inputs += ["-loop", "1", "-t", f"{total:.3f}", "-i", png]
        fo = max(ea + 0.05, eb - 0.18)
        graph.append(f"[{idx}:v]format=rgba,fade=t=in:st={ea:.2f}:d=0.12:alpha=1,"
                     f"fade=t=out:st={fo:.2f}:d=0.18:alpha=1[em{n}]")
        graph.append(f"[{vlast}][em{n}]overlay={ex}:{ey}:enable='between(t,{ea:.2f},{eb:.2f})'[ve{n}]")
        vlast = f"ve{n}"
        idx += 1
    outro = PROMO_OUTRO if promo else 0.0
    promo_name = f"promo_{tag}.ass"
    if promo:
        with open(os.path.join(workdir, promo_name), "w", encoding="utf-8") as f:
            f.write(promo_ass(promo, total, aspect))
        # концовка: застывший последний кадр плавно размывается, поверх — затемнение и призыв (promo_ass)
        graph.append(f"[{vlast}]tpad=stop_mode=clone:stop_duration={outro:.3f},"
                     f"boxblur=luma_radius=24:luma_power=2:enable='gte(t,{total:.3f})'[vpad]")
        vlast = "vpad"
        graph.append(f"[{vlast}]ass={ass_name}{fonts}[vs]")
        graph.append(f"[vs]ass={promo_name}{fonts}[v]")
    else:
        graph.append(f"[{vlast}]ass={ass_name}{fonts}[v]")
    alast = "0:a"
    if abs(voice_vol - 1.0) > 0.01:  # громкость голоса из редактора
        graph.append(f"[0:a]volume={voice_vol:.2f}[vv]")
        alast = "vv"
    if music_path and os.path.exists(music_path):
        inputs += ["-stream_loop", "-1", "-i", music_path]
        graph.append(f"[{idx}:a]aresample=44100,aformat=channel_layouts=stereo,volume={music_vol:.2f},"
                     f"atrim=0:{total:.3f}[m]")
        graph.append(f"[{alast}]asplit=2[vo][sc]")
        graph.append("[m][sc]sidechaincompress=threshold=0.02:ratio=9:attack=15:release=400[md]")
        graph.append("[vo][md]amix=inputs=2:duration=first:normalize=0[am]")
        alast = "am"
        idx += 1
    achain = "highpass=f=70,afftdn=nf=-25,loudnorm=I=-14:TP=-1.5:LRA=11," if audio else ""
    fade = f"afade=t=out:st={max(0.0, total - 0.25):.3f}:d=0.25,"  # без щелчка в конце
    if sfx_path and os.path.exists(sfx_path):
        inputs += ["-i", sfx_path]
        graph.append(f"[{alast}]{achain}aresample=44100,aformat=channel_layouts=stereo[vx]")
        graph.append(f"[{idx}:a]aresample=44100,aformat=channel_layouts=stereo,volume={sfx_vol:.2f}[fx]")
        graph.append(f"[vx][fx]amix=inputs=2:duration=first:normalize=0,{fade}alimiter=limit=0.95[a0]")
        idx += 1
    else:
        graph.append(f"[{alast}]{achain}{fade}aresample=44100[a0]")
    graph.append(f"[a0]apad=pad_dur={outro + 0.1:.3f}[a]" if outro else "[a0]anull[a]")
    cmd = ["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(graph),
           "-map", "[v]", "-map", "[a]", "-t", f"{total + outro:.3f}",
           # качество под Instagram: он всё равно пережимает, поэтому отдаём ему максимально чистую картинку
           "-c:v", "libx264", "-preset", os.getenv("X264_PRESET", "faster"), "-crf", os.getenv("X264_CRF", "17"),
           "-profile:v", "high", "-level", "4.2", "-maxrate", "16M", "-bufsize", "32M", "-pix_fmt", "yuv420p",
           "-r", str(fps), "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-movflags", "+faststart",
           os.path.abspath(out_path)]
    try:
        _run(cmd, cwd=workdir)
    finally:
        for n in range(len(pieces)):
            try:
                os.remove(os.path.join(workdir, f"piece_{tag}_{n}.mkv"))
            except FileNotFoundError:
                pass
        for pth in (list_path, os.path.join(workdir, ass_name), os.path.join(workdir, promo_name)):
            try:
                os.remove(pth)
            except FileNotFoundError:
                pass
    if not os.path.exists(out_path):
        raise RenderError("ffmpeg: нет файла")
    return out_path


PROMO_OUTRO = 2.5  # секунд рекламной концовки
PROMO_TEXT = {
    "ru": {"badge": "Сделано в {site}", "q": "Хочешь такие видосы?",
           "cta": "Залетай и не парься —\\Nмы всё сделаем за тебя"},
    "uz": {"badge": "Tayyorlandi: {site}", "q": "Shunday videolar kerakmi?",
           "cta": "Kel, bosh qotirma —\\Nhammasini biz qilib beramiz"},
}


def promo_ass(promo, total, aspect="9:16"):
    """Плашка на весь клип и концовка с призывом (после total, на застывшем последнем кадре)."""
    out_w, out_h = frame_size(aspect)
    k = out_w / 1080 if out_w < out_h else out_h / 1920 * 1.25
    tx = PROMO_TEXT.get(promo.get("lang"), PROMO_TEXT["uz"])
    site = _esc(promo.get("site") or "thereelsmart")
    end = total + PROMO_OUTRO
    vertical = out_h > out_w
    # плашка: снизу по центру, выше подписи Instagram и ниже субтитров
    badge_y = int(out_h * (0.24 if vertical else 0.06))
    box = f"m 0 0 l {out_w} 0 l {out_w} {out_h} l 0 {out_h}"
    ev = [
        f"Dialogue: 5,{_ts(0)},{_ts(total)},Badge,,0,0,{badge_y},,{{\\fad(300,0)}}"
        + tx["badge"].replace("{site}", site),
        f"Dialogue: 6,{_ts(total)},{_ts(end)},Shade,,0,0,0,,{{\\an7\\pos(0,0)\\p1\\fad(250,0)}}{box}{{\\p0}}",
        f"Dialogue: 7,{_ts(total + 0.1)},{_ts(end)},Q,,0,0,0,,"
        f"{{\\an5\\pos({out_w // 2},{int(out_h * 0.40)})\\fad(200,0)\\fscx80\\fscy80\\t(0,200,\\fscx100\\fscy100)}}{tx['q']}",
        f"Dialogue: 7,{_ts(total + 0.45)},{_ts(end)},Cta,,0,0,0,,"
        f"{{\\an5\\pos({out_w // 2},{int(out_h * 0.51)})\\fad(200,0)}}{tx['cta']}",
        f"Dialogue: 7,{_ts(total + 0.8)},{_ts(end)},Site,,0,0,0,,"
        f"{{\\an5\\pos({out_w // 2},{int(out_h * 0.62)})\\fad(200,0)\\fscx85\\fscy85\\t(0,250,\\fscx100\\fscy100)}}{site}",
    ]
    m = int(out_w * 0.08)
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {out_w}
PlayResY: {out_h}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Badge,{FONT},{int(30 * k)},&H20FFFFFF,&H20FFFFFF,&H70000000,&H00000000,-1,0,0,0,100,100,0,0,3,{int(10 * k)},0,2,{m},{m},0,1
Style: Shade,{FONT},10,&H30000000,&H30000000,&HFF000000,&HFF000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1
Style: Q,{FONT_BLACK},{int(84 * k)},&H0000E5FF,&H0000E5FF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,{int(5 * k)},0,5,{m},{m},0,1
Style: Cta,{FONT},{int(58 * k)},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,{int(4 * k)},0,5,{m},{m},0,1
Style: Site,{FONT_BLACK},{int(70 * k)},&H00000000,&H00000000,&H0000E5FF,&H00000000,-1,0,0,0,100,100,0,0,3,{int(22 * k)},0,5,{m},{m},0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
""" + "\n".join(ev) + "\n"


def emoji_pos(aspect, layout, src_w, src_h, style, size):
    """Где ставить эмодзи: по центру, сразу над строкой субтитров. → (x, y) левого верхнего угла."""
    out_w, out_h = frame_size(aspect)
    st = STYLES.get(style) or STYLES["karaoke"]
    k = out_w / 1080 if out_w < out_h else out_h / 1920 * 1.25
    fs = int(st["size"] * k)
    area = safe_area(aspect, layout, src_w, src_h, fs, 1)
    y = area["bottom"] - fs * 1.25 - size - int(out_h * 0.012)
    return (out_w - size) // 2, int(max(area["top"] + out_h * 0.1, y))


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
