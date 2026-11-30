"""«AI-режиссёр»: приёмы, которыми топовые SMM-монтажёры удерживают зрителя.

  • сильное начало: клип не начинается со «ну», «вот», «короче», заканчивается на точке;
  • тизер (cold open): самая сильная фраза — в первые секунды, потом клип с начала;
  • звуковой дизайн: «вжух» на смене плана, «поп» на заголовке и эмодзи (звуки синтезируем сами — без чужих лицензий);
  • эмодзи над субтитрами на ключевых словах;
  • лёгкая цветокоррекция: контраст, насыщенность, резкость.
"""

import os
import re
import wave

WEAK_START = {
    # ru
    "ну", "вот", "и", "а", "но", "так", "значит", "короче", "типа", "это", "вообще", "кстати", "просто", "ладно",
    "да", "ээ", "эм", "блин", "слушай", "смотри", "слушайте", "смотрите", "так-то", "итак", "сейчас", "щас",
    # uz
    "va", "endi", "xullas", "mana", "ha", "ham", "lekin", "yani", "ya'ni", "bilasizmi", "qisqasi", "demak", "shunaqa",
    # en
    "so", "and", "but", "um", "uh", "like", "well", "okay", "ok",
}
SENT_END = re.compile(r"[.!?…]$")


def _n(w):
    return re.sub(r"[^\w'-]+", "", (w or "").lower())


def tidy_bounds(words, start, end, max_trim=2.5, max_extend=2.5):
    """Убираем слабые слова в начале и дотягиваем конец до конца фразы. → (start, end)."""
    inside = [w for w in words if w["end"] > start and w["start"] < end]
    if not inside:
        return start, end
    k = 0
    while k < len(inside) - 3 and _n(inside[k]["word"]) in WEAK_START and inside[k]["end"] - start <= max_trim:
        k += 1
    # короткая «разгонная» фраза целиком из пустых слов («Ну вот смотрите.») — тоже убираем
    first_end = next((j for j, w in enumerate(inside[:5]) if SENT_END.search(w["word"])), None)
    if first_end is not None and first_end < len(inside) - 4 and inside[first_end]["end"] - start <= max_trim + 1 \
            and sum(_n(w["word"]) in WEAK_START for w in inside[:first_end + 1]) >= max(1, (first_end + 1) // 2):
        k = max(k, first_end + 1)
    new_start = inside[k]["start"] if k else start
    new_end = end
    last = inside[-1]
    if not SENT_END.search(last["word"]):
        after = [w for w in words if w["start"] >= last["end"] - 0.01 and w["start"] < end + max_extend]
        for w in after:
            if SENT_END.search(w["word"]):
                new_end = w["end"] + 0.1
                break
    return round(new_start, 2), round(new_end, 2)


def pick_teaser(words, start, end, teaser):
    """Проверяем тизер от AI: 1–4.5 с, внутри клипа, не в самом начале. Прилипаем к границам слов."""
    if not teaser:
        return None
    try:
        a, b = float(teaser[0]), float(teaser[1])
    except (TypeError, ValueError, IndexError):
        return None
    inside = [w for w in words if w["start"] >= a - 0.3 and w["end"] <= b + 0.3 and start <= w["start"] < end]
    if not inside:
        return None
    a, b = inside[0]["start"], inside[-1]["end"] + 0.08
    if b - a > 4.6:  # слишком длинный — обрезаем по словам
        cut = [w for w in inside if w["end"] - a <= 4.5]
        if not cut:
            return None
        b = cut[-1]["end"] + 0.08
    if b - a < 1.0 or a < start + 3.0 or b > end:
        return None
    return round(a, 2), round(b, 2)


# ===================== звуковые эффекты =====================
RATE = 44100


def _whoosh(np, dur=0.38):
    n = int(RATE * dur)
    t = np.linspace(0, 1, n)
    noise = np.random.default_rng(7).standard_normal(n)
    # «полосовой» шум, у которого центр частоты едет вверх — звук пролетающего воздуха
    spec = np.fft.rfft(noise)
    freqs = np.fft.rfftfreq(n, 1 / RATE)
    out = np.zeros(n)
    for lo, hi, w in ((300, 1200, 0.6), (1200, 4000, 0.4)):
        band = spec * ((freqs > lo) & (freqs < hi))
        out += np.fft.irfft(band, n) * w
    env = np.sin(np.pi * t) ** 1.6
    out *= env * (0.4 + 0.6 * t)
    return out / (np.abs(out).max() + 1e-9) * 0.55


def _pop(np, dur=0.12):
    n = int(RATE * dur)
    t = np.arange(n) / RATE
    f = 950 - 3500 * t
    out = np.sin(2 * np.pi * np.cumsum(f) / RATE) * np.exp(-34 * t)
    return out * 0.6


def _riser(np, dur=0.5):
    n = int(RATE * dur)
    t = np.arange(n) / RATE
    f = 300 + 900 * (t / dur) ** 2
    out = np.sin(2 * np.pi * np.cumsum(f) / RATE) * (t / dur) ** 1.5 * 0.35
    return out


def _boom(np, dur=0.9):
    """Удар-«бум» на повтор: низкий спад частоты + щелчок атаки."""
    n = int(RATE * dur)
    t = np.arange(n) / RATE
    f = 40 + 110 * np.exp(-t * 9)
    body = np.sin(2 * np.pi * np.cumsum(f) / RATE) * np.exp(-t * 4.5) * 0.8
    rng = np.random.default_rng(7)
    click = rng.standard_normal(n) * np.exp(-t * 60) * 0.35
    return body + click


def sfx_track(events, duration, path):
    """events: [(t, kind)] kind ∈ whoosh|pop|riser|boom → wav-файл той же длины, что клип. None без numpy."""
    try:
        import numpy as np
    except Exception:  # noqa: BLE001
        return None
    n = int(RATE * (duration + 0.5))
    buf = np.zeros(n)
    sounds = {"whoosh": _whoosh(np), "pop": _pop(np), "riser": _riser(np), "boom": _boom(np)}
    for t, kind in events:
        s = sounds.get(kind)
        if s is None:
            continue
        i = int(max(0.0, t) * RATE)
        j = min(n, i + len(s))
        if j > i:
            buf[i:j] += s[:j - i]
    buf = np.clip(buf, -0.95, 0.95)
    data = (buf * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(data.tobytes())
    return path


def sfx_events(pieces, title_on, emoji_times, min_gap=2.8):
    """Где звучат эффекты: «вжух» на смене плана (не чаще раза в ~3 с), «поп» на заголовке и эмодзи."""
    ev = []
    if title_on:
        ev.append((0.05, "pop"))
    last = -10.0
    for p in pieces:
        if p.get("replay"):  # повтор удара: «вжух» перед ним и «бум» в момент удара
            ev.append((max(0.0, p["o"] - 0.15), "whoosh"))
            hit = p.get("hit")
            ev.append((p["o"] + ((hit - p["a"]) / p.get("speed", 1.0) if hit else 0.3), "boom"))
            last = p["o"]
            continue
        if p["o"] < 0.5:
            continue
        changed = p.get("gap_before") or p.get("zoom", 1.0) != 1.0
        if changed and p["o"] - last >= min_gap:
            ev.append((max(0.0, p["o"] - 0.12), "whoosh"))
            last = p["o"]
    if pieces and pieces[0].get("teaser"):
        end = pieces[0]["b"] - pieces[0]["a"]
        ev.append((max(0.0, end - 0.45), "riser"))
    for t in emoji_times:
        ev.append((t, "pop"))
    return sorted(ev)


# ===================== эмодзи =====================
EMOJI_FONT = os.getenv("EMOJI_FONT", "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf")


def emoji_png(emoji, size, path):
    """Цветной эмодзи в PNG (Noto Color Emoji). None, если шрифта нет."""
    try:
        from PIL import Image, ImageDraw, ImageFont
        font = ImageFont.truetype(EMOJI_FONT, 109)  # растровый шрифт: только этот размер
    except Exception:  # noqa: BLE001
        return None
    img = Image.new("RGBA", (160, 160), (0, 0, 0, 0))
    ImageDraw.Draw(img).text((80, 80), emoji, font=font, embedded_color=True, anchor="mm")
    box = img.getbbox()
    if not box:
        return None
    img = img.crop(box)
    k = size / max(img.size)
    img = img.resize((max(1, int(img.width * k)), max(1, int(img.height * k))), Image.LANCZOS)
    img.save(path)
    return path


def emoji_moments(kept, emojis, limit=4, min_gap=2.0):
    """[(t_start, t_end, emoji)] по словам клипа: эмодзи появляется вместе со словом и держится ~0.8–1 с."""
    want = {}
    for e in emojis or []:
        w, em = _n(e.get("word")), (e.get("emoji") or "").strip()
        if w and em and len(em) <= 8:
            want.setdefault(w, em)
    out, last = [], -10.0
    for w in kept:
        if w.get("teaser"):
            continue
        em = want.get(_n(w["word"]))
        if em and w["start"] - last >= min_gap:
            out.append((w["start"], w["start"] + max(0.8, w["end"] - w["start"] + 0.45), em))
            last = w["start"]
            want.pop(_n(w["word"]), None)
        if len(out) >= limit:
            break
    return out


COLOR_FILTER = "eq=contrast=1.06:saturation=1.12:brightness=0.005,unsharp=5:5:0.35:5:5:0"
