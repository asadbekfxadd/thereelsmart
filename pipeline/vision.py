"""«AI смотрит видео»: раскадровка → Claude (зрение) → события (удары, хайкики, серии, броски…) → хайлайты.

Шкала движения не отличает удар от того, что человек просто прошёл по кадру. Поэтому для экшена мы
показываем AI сами кадры: листы раскадровки с подписанным временем на каждом кадре. AI отмечает каждый удар,
серию и яркий момент, а мы собираем из них клипы: целая серия от первого до последнего удара,
с запасом на замах и реакцию, и точка для замедленного повтора самого сильного удара.
"""

import base64
import io
import os
import subprocess

from . import ai

COLS, ROWS = 4, 3          # 12 кадров на лист
TILE_W = 384               # ширина кадра на листе
MAX_SHEETS = 14            # потолок по стоимости (~ 14 картинок за видео)
STRONG = {"high kick", "head kick", "spinning kick", "knockout", "knockdown", "takedown", "throw", "suplex",
          "uppercut", "flying knee", "combo", "flip", "trick", "dunk", "goal", "save", "jump"}

SYSTEM = (
    "You are a highlights editor for combat sports, martial arts and action videos (sparring, MMA, boxing, "
    "kickboxing, BJJ, wrestling, street workout, dance, football). You watch contact sheets of video frames; every "
    "frame has its timestamp in seconds printed in the corner. You notice every strike and its type, combinations, "
    "kicks to the head, knockdowns, takedowns, escapes and big reactions, and you can tell real action from people "
    "just walking around or resting. You only use timestamps that are printed on the frames."
)


def sample_times(duration, tl=None):
    """Какие секунды показывать AI. Короткое видео — плотно (до 3 кадров в секунду); длинное — только
    вокруг пиков движения/звука, чтобы не платить за пустые минуты."""
    budget = COLS * ROWS * MAX_SHEETS
    step = max(1 / 3, duration / budget)
    if duration / step <= budget:
        n = int(duration / step)
        return [round(i * step + step / 2, 2) for i in range(n)]
    peaks = sorted(tl or [], key=lambda x: -x["score"])
    times = set()
    for p in peaks:
        for d in (-1.0, -0.66, -0.33, 0, 0.33, 0.66, 1.0):
            t = round(p["t"] + 0.5 + d, 2)
            if 0 <= t < duration:
                times.add(t)
        if len(times) >= budget:
            break
    return sorted(times)[:budget]


def _frames(src, times, workdir):
    """Кадры в нужные моменты (быстрый поиск по ключевым кадрам + точная перемотка)."""
    out = []
    for i, t in enumerate(times):
        path = os.path.join(workdir, f"vf_{i:04d}.jpg")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", src, "-frames:v", "1",
                        "-vf", f"scale={TILE_W}:-2", "-q:v", "5", path], capture_output=True, timeout=60)
        if os.path.exists(path):
            out.append((t, path))
    return out


def contact_sheets(frames):
    """Листы раскадровки: 4×3 кадра, на каждом крупно время в секундах. → [(jpeg_bytes, (t0, t1))]."""
    from PIL import Image, ImageDraw, ImageFont
    try:
        font = ImageFont.truetype(os.path.join(os.path.dirname(os.path.dirname(__file__)), "fonts",
                                               "ReelSans-Black.ttf"), 30)
    except Exception:  # noqa: BLE001
        font = ImageFont.load_default()
    sheets = []
    per = COLS * ROWS
    for k in range(0, len(frames), per):
        chunk = frames[k:k + per]
        imgs = [Image.open(p).convert("RGB") for _, p in chunk]
        th = max(im.height for im in imgs)
        sheet = Image.new("RGB", (COLS * TILE_W, ROWS * th), (0, 0, 0))
        d = ImageDraw.Draw(sheet)
        for j, ((t, _), im) in enumerate(zip(chunk, imgs)):
            x, y = (j % COLS) * TILE_W, (j // COLS) * th
            sheet.paste(im, (x, y))
            label = f"{t:.1f}s"
            d.rectangle([x, y, x + 12 + int(d.textlength(label, font=font)), y + 40], fill=(0, 0, 0))
            d.text((x + 6, y + 4), label, font=font, fill=(255, 230, 0))
        buf = io.BytesIO()
        sheet.save(buf, "JPEG", quality=80)
        sheets.append((buf.getvalue(), (chunk[0][0], chunk[-1][0])))
    return sheets


def find_events(src, duration, workdir, user_prompt="", tl=None, out_lang="ru"):
    """→ (events, highlights). events: [{t, type, intensity}], highlights: [{start, end, title, ...}]."""
    times = sample_times(duration, tl)
    frames = _frames(src, times, workdir)
    if not frames:
        return [], []
    sheets = contact_sheets(frames)
    lang = ai.LANG_NAMES.get(out_lang, "Russian")
    content = []
    for data, (a, b) in sheets:
        content.append({"type": "text", "text": f"Frames {a:.1f}s – {b:.1f}s:"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.b64encode(data).decode()}})
    content.append({"type": "text", "text": f"""The video is {duration:.0f} seconds long. The creator asked:
<request>{user_prompt.strip() or "Find the most spectacular moments."}</request>

1. List every action event you can see: each strike and its type (jab, cross, hook, uppercut, high kick,
   body kick, low kick, spinning kick, knee, elbow), combinations, takedowns, throws, knockdowns, dodges and
   counters, tricks, big reactions. Use the printed timestamp of the frame where it lands. Rate intensity 1-10
   (a clean high kick or a fast 3+ strike combination is 8-10; a light touch is 2-3). Ignore walking, resting,
   talking and touching gloves.
2. Group them into highlights: a highlight is one continuous exchange (a combination, a series of kicks, an
   attack and counter-attack). Start it 1-1.5 seconds before the first strike (the set-up) and end it about
   1.5 seconds after the last one (the reaction). Mark "replay" = the timestamp of the single most spectacular
   strike of that highlight (we show it again in slow motion).
3. For each highlight write in {lang}: "title" (max 6 words, energetic, no emoji, like "Серия из четырёх
   ударов" or "Хайкик в голову"), "caption" (1-2 short sentences with a call to action) and 4-8 "hashtags"
   without #.

Reply with JSON only:
{{"events": [{{"t": 12.3, "type": "high kick", "intensity": 9}}],
"highlights": [{{"start": 10.5, "end": 17.0, "score": 92, "replay": 12.3, "title": "...", "caption": "...",
"hashtags": ["..."]}}]}}"""})
    raw = ai.claude(content, system=SYSTEM, max_tokens=5000, timeout=240)
    try:
        data = ai._json(raw)
    except (ai.AIError, ValueError):
        return [], []
    if not isinstance(data, dict):
        return [], []
    events = []
    for e in data.get("events") or []:
        try:
            t = float(e.get("t"))
        except (TypeError, ValueError):
            continue
        if 0 <= t <= duration:
            events.append({"t": round(t, 2), "type": str(e.get("type") or "")[:30].lower(),
                           "intensity": int(max(1, min(10, int(e.get("intensity") or 5))))})
    hl = [h for h in (data.get("highlights") or []) if isinstance(h, dict)]
    return sorted(events, key=lambda e: e["t"]), hl


def series_from_events(events, n, lo, hi, duration, gap=2.2):
    """Наш собственный монтажёр по событиям: серии ударов (события ближе gap секунд) → клипы.
    Работает, даже если AI не прислал хайлайты, и проверяет то, что прислал."""
    if not events:
        return []
    groups, cur = [], [events[0]]
    for e in events[1:]:
        if e["t"] - cur[-1]["t"] <= gap:
            cur.append(e)
        else:
            groups.append(cur)
            cur = [e]
    groups.append(cur)
    out = []
    for g in groups:
        a, b = g[0]["t"] - 1.3, g[-1]["t"] + 1.6
        if b - a < lo:  # короткая серия — добавляем замах и реакцию поровну
            extra = (lo - (b - a)) / 2
            a, b = a - extra, b + extra
        if b - a > hi:
            b = a + hi
        a, b = max(0.0, a), min(duration, b)
        best = max(g, key=lambda e: e["intensity"] + (2 if e["type"] in STRONG else 0))
        power = sum(e["intensity"] for e in g) + 4 * sum(e["type"] in STRONG for e in g)
        out.append({"start": round(a, 2), "end": round(b, 2), "replay": best["t"], "power": power,
                    "count": len(g), "types": [e["type"] for e in g], "best_type": best["type"]})
    out.sort(key=lambda c: -c["power"])
    picked = []
    for c in out:
        if all(c["end"] <= p["start"] or c["start"] >= p["end"] for p in picked):
            picked.append(c)
        if len(picked) >= n:
            break
    top = max((c["power"] for c in picked), default=1)
    for c in picked:
        c["score"] = int(55 + 44 * c["power"] / top)
    return picked


def to_clips(highlights, events, n, lo, hi, duration, lang="ru"):
    """Хайлайты от AI + наши серии → клипы для монтажа (с точкой повтора и заголовком)."""
    clips = []
    for h in highlights:
        try:
            a, b = float(h.get("start")), float(h.get("end"))
        except (TypeError, ValueError):
            continue
        a, b = max(0.0, a), min(duration, b)
        if b - a < lo:
            extra = (lo - (b - a)) / 2
            a, b = max(0.0, a - extra), min(duration, b + extra)
        if b - a > hi * 1.2:
            b = a + hi
        if b - a < 3:
            continue
        try:
            rp = float(h.get("replay"))
            rp = rp if a <= rp <= b else None
        except (TypeError, ValueError):
            rp = None
        clips.append({"start": round(a, 2), "end": round(b, 2), "score": int(max(0, min(100, int(h.get("score") or 70)))),
                      "title": str(h.get("title") or "")[:120], "caption": str(h.get("caption") or "")[:1500],
                      "hashtags": [str(x).lstrip("#")[:40] for x in (h.get("hashtags") or [])][:10],
                      "details": {"replay": rp, "reason": "AI: " + ", ".join(sorted({e["type"] for e in events
                                                                                    if a <= e["t"] <= b}))[:300]}})
    # серии, которые AI не оформил в хайлайты, добавляем сами
    for c in series_from_events(events, n * 2, lo, hi, duration):
        if len(clips) >= n:
            break
        if all(c["end"] <= p["start"] + 0.3 or c["start"] >= p["end"] - 0.3 for p in clips):
            clips.append({"start": c["start"], "end": c["end"], "score": c["score"], "title": "_auto", "caption": "",
                          "types": c["types"],
                          "hashtags": [], "details": {"replay": c["replay"], "reason": ", ".join(c["types"])[:300]}})
    clips.sort(key=lambda c: -c["score"])
    picked = []
    for c in clips:
        if all(c["end"] <= p["start"] + 0.3 or c["start"] >= p["end"] - 0.3 for p in picked):
            picked.append(c)
        if len(picked) >= n:
            break
    for c in picked:
        if c["title"] in ("", "_auto"):
            c["title"] = default_title(c.pop("types", None) or [e["type"] for e in events
                                                                  if c["start"] <= e["t"] <= c["end"]], lang)
        c.pop("types", None)
        c.setdefault("keywords", [])
    return picked


TITLES = {
    "ru": {"kick": "Хайкик в голову", "combo": "Серия из {n} ударов", "takedown": "Красивый проход в ноги",
           "knock": "Нокдаун!", "one": "Удар, который решил всё", "any": "Самый жаркий момент"},
    "uz": {"kick": "Boshga haykik", "combo": "{n} ta zarbadan seriya", "takedown": "Chiroyli o'tish",
           "knock": "Nokdaun!", "one": "Hammasini hal qilgan zarba", "any": "Eng qizg'in lahza"},
    "en": {"kick": "Head kick!", "combo": "{n}-strike combo", "takedown": "Clean takedown",
           "knock": "Knockdown!", "one": "The strike that decided it", "any": "The hottest moment"},
}


def default_title(types, lang="ru"):
    """Заголовок для серии, если AI его не написал: по самому яркому событию."""
    t = TITLES.get(lang, TITLES["ru"])
    ts = " ".join(types)
    if "knock" in ts:
        return t["knock"]
    if "high kick" in ts or "head kick" in ts or "spinning" in ts:
        return t["kick"]
    if "takedown" in ts or "throw" in ts:
        return t["takedown"]
    strikes = sum(1 for x in types if x not in ("dodge", "counter", "reaction"))
    if strikes >= 3:
        return t["combo"].format(n=strikes)
    return t["one"] if strikes else t["any"]


def summary(events):
    kinds = {}
    for e in events:
        kinds[e["type"]] = kinds.get(e["type"], 0) + 1
    return ", ".join(f"{k} ×{v}" for k, v in sorted(kinds.items(), key=lambda kv: -kv[1])[:6])

