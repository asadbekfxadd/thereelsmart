"""Claude: выбирает лучшие моменты, пишет заголовки/подписи/хэштеги, переводит субтитры."""

import json
import re
import time

import requests

from config import AI_MODEL, ANTHROPIC_API_KEY

LENGTHS = {"auto": (20, 60), "short": (15, 30), "medium": (30, 60), "long": (60, 90)}
LANG_NAMES = {"uz": "Uzbek (Latin script)", "ru": "Russian", "en": "English"}


UZ_HINTS = ("oʻ", "o'", "o‘", "gʻ", "g'", "g‘", " va ", "uchun", "qil", "bilan", "kerak", "yaxshi", "lar", "ning",
            "chi ", "moqda", "ldi", "qanday", "nima", "men ", "siz", "bu ")


def detect_lang(text):
    """Язык короткого текста (запроса клиента): ru | uz | None."""
    t = f" {(text or '').lower()} "
    cyr = sum("а" <= ch <= "я" or ch in "ёўқғҳ" for ch in t)
    lat = sum("a" <= ch <= "z" for ch in t)
    if cyr + lat < 3:
        return None
    if cyr > lat:
        return "uz" if any(ch in t for ch in "ўқғҳ") else "ru"
    return "uz" if sum(h in t for h in UZ_HINTS) >= 1 else None


def meta_language(sub_lang, prompt, transcript_lang, ui_lang, speech_share=1.0):
    """На каком языке писать заголовки и подписи. Явный выбор → язык запроса → язык речи (если речи
    достаточно и это uz/ru) → язык интерфейса. Так короткое «Abla» в спарринге не превратит всё в турецкий."""
    if sub_lang in ("uz", "ru"):
        return sub_lang
    by_prompt = detect_lang(prompt)
    if by_prompt:
        return by_prompt
    if transcript_lang in ("uz", "ru") and speech_share >= 0.2:
        return transcript_lang
    return ui_lang if ui_lang in ("uz", "ru") else "ru"


class AIError(Exception):
    pass


def claude(prompt, system="", max_tokens=4000, timeout=180):
    if not ANTHROPIC_API_KEY:
        raise AIError("Не задан ANTHROPIC_API_KEY")
    body = {"model": AI_MODEL, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]}
    if system:
        body["system"] = system
    last = None
    for attempt in range(4):
        try:
            r = requests.post("https://api.anthropic.com/v1/messages", json=body, timeout=timeout,
                              headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                                       "content-type": "application/json"})
        except requests.RequestException as e:
            last = str(e)
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code == 200:
            return "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
        last = f"{r.status_code}: {r.text[:300]}"
        if r.status_code in (429, 500, 502, 503, 529):
            time.sleep(10 * (attempt + 1))
            continue
        break
    raise AIError(f"Ошибка AI ({last})")


def _repair(s):
    """Типичные огрехи JSON от модели: запятая перед скобкой, ```json-обёртка, «умные» кавычки вокруг ключей,
    пропущенная запятая между объектами/строками, обрыв ответа на середине."""
    s = s.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    s = re.sub(r",\s*([}\]])", r"\1", s)
    s = re.sub(r"}\s*{", "},{", s)
    s = re.sub(r'"\s*\n\s*"', '",\n"', s)
    s = re.sub(r"([}\]\d])\s*\n\s*\"", r'\1,\n"', s)
    return s


def _quotes(s):
    """Кавычка внутри текста («Удар "в голову"») ломает JSON: экранируем те, после которых не идёт , : } ]."""
    out, in_str, esc = [], False, False
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                j = i + 1
                while j < len(s) and s[j] in " \t\r\n":
                    j += 1
                if j >= len(s) or s[j] in ",:}]":
                    in_str = False
                else:
                    out.append("\\")
        elif ch == '"':
            in_str = True
        out.append(ch)
    return "".join(out)


def _close(s):
    """Ответ оборвался (кончились токены): отрезаем недописанный хвост и закрываем скобки."""
    stack, in_str, esc, last_ok = [], False, False, 0
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if stack:
                stack.pop()
            last_ok = i + 1
            if not stack:
                return s[:last_ok]
    if not stack:
        return s
    cut = s[:last_ok]
    depth = []
    in_str = esc = False
    for ch in cut:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            depth.append("}" if ch == "{" else "]")
        elif ch in "}]" and depth:
            depth.pop()
    return re.sub(r",\s*$", "", cut) + "".join(reversed(depth))


def _json(text):
    """JSON из ответа модели. Чиним мелкие огрехи; если не вышло — AIError (вызывающий повторит или откатится)."""
    text = text or ""
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
    if start < 0:
        raise AIError("AI вернул не JSON")
    body = text[start:]
    end = max(body.rfind("}"), body.rfind("]"))
    candidates = [body[:end + 1] if end >= 0 else body]
    candidates += [_repair(candidates[0]), _quotes(_repair(candidates[0])), _close(_quotes(_repair(body)))]
    for c in candidates:
        try:
            return json.loads(c)
        except (ValueError, TypeError):
            continue
    raise AIError("AI вернул повреждённый JSON")


def claude_json(prompt, system="", max_tokens=4000, timeout=180, tries=2):
    """claude() + разбор JSON; при битом ответе спрашиваем ещё раз."""
    last = None
    rule = ("Reply with valid JSON only, no text around it. Inside string values never use the \" character: "
            "use «» or ' for quotes.")
    system = f"{system}\n\n{rule}" if system else rule
    for _ in range(tries):
        try:
            return _json(claude(prompt, system=system, max_tokens=max_tokens, timeout=timeout))
        except AIError as e:
            last = e
            if "ANTHROPIC_API_KEY" in str(e):
                break
    raise last


def transcript_lines(segments, max_chars=300_000):
    lines = [f"[{s['start']:.1f}-{s['end']:.1f}] {s['text']}" for s in segments]
    text = "\n".join(lines)
    return text[:max_chars]


SELECT_SYSTEM = (
    "You are the head editor of a top SMM agency that cuts long videos into viral Instagram Reels for creators in "
    "Uzbekistan. You think like a viewer scrolling at speed: a clip must grab in the first 1-3 seconds (a bold "
    "claim, a question, a number, a conflict, a surprising fact or strong emotion), keep a promise in seconds 3-5, "
    "deliver a clear payoff, and end on a strong line that makes people rewatch, save or share. Every clip must "
    "leave an impression: emotion, insight or laughter, never a flat lecture. Clips are self-contained: no "
    "dangling 'as I said', no missing context, never cut mid-sentence, never start on warm-up words like "
    "'well', 'so', 'ну', 'вот', 'xullas', 'endi'. You only use timestamps that exist in the transcript."
)


# Жанры монтажа: как топовые клипперы режут разный контент
GENRES = {
    "podcast": ("Podcast / interview. Find self-contained exchanges: a sharp question and the guest's strongest "
                "answer, hot takes, disagreements, personal confessions, surprising numbers. Keep the question if it "
                "gives context. Prefer moments with emotion or a laugh between speakers."),
    "motivation": ("Motivation. Pick lines with strong emotional charge and a universal message: discipline, "
                   "failure and comeback, money and success mindset. The clip must build to a quotable punchline "
                   "that people want to save and send to a friend."),
    "expert": ("Expert / education. Each clip teaches exactly one concrete thing: a tip, a mistake to avoid, a "
               "step-by-step, a myth busted. Open with the problem or the result, then the how. Avoid vague talk."),
    "funny": ("Humor. Pick moments with a setup and a punchline, awkward or absurd situations, reactions and "
              "laughter. Short clips; end right after the laugh, never explain the joke."),
    "business": ("Business / sales. Pick moments about money, numbers, cases and results, objections and how to "
                 "handle them. Clips should build trust in the speaker and lead to a DM or purchase."),
    "story": ("Storytelling. Pick moments that are stories: a situation, tension, a turn and an ending. Keep enough "
              "setup that a new viewer understands who and what; end on the twist or the lesson."),
}


def select_clips(segments, user_prompt, n, length, duration, out_lang, lohi=None, timeline="", genre=None,
                 series=False, learnings=""):
    lo, hi = lohi or LENGTHS.get(length, LENGTHS["auto"])
    lang = LANG_NAMES.get(out_lang, "the same language as the transcript")
    action = ""
    if timeline:
        action = f"""
Action timeline of the video (one digit per second, 0 = calm, 9 = maximum). "motion" is how much moves in the
frame, "sound" is loudness (hits, shouts, laughter, music). Use it to find visual moments the transcript cannot
show: punches, falls, tricks, dance moves, reactions, the climax of a scene. If the request is about visual
action (fights, sport, dance, stunts, "яркие моменты", "удары") or there is little speech, choose clips mainly by
peaks in this timeline; such clips may start and end at any second, a short calm second before the peak builds
tension, and the peak should come in the first half of the clip.
<timeline>
{timeline}
</timeline>
"""
    extra = []
    if genre in GENRES:
        extra.append(f"Editing genre — {GENRES[genre]}")
    if learnings:
        extra.append("What already worked for THIS creator's audience (real stats of their published clips) — lean "
                     "towards topics and hook styles like the winners, avoid what flopped:\n" + learnings)
    if series:
        extra.append("SERIES MODE: the clips are consecutive parts (part 1, 2, 3…) of one continuous story or topic, "
                     "in the order they happen in the video. Part 1 hooks hard; every part except the last ends on an "
                     "open question or cliffhanger so viewers go to the next part; titles must not contain part "
                     "numbers (they are added later).")
    extra = "\n\n".join(extra)
    prompt = f"""Video length: {duration:.0f} seconds. Transcript, one line per segment: [start-end seconds] text.

<transcript>
{transcript_lines(segments) or "(almost no speech in this video)"}
</transcript>
{action}
The creator's request (follow it; it may be in Uzbek or Russian):
<request>
{user_prompt.strip() or "Pick the most engaging, viral-worthy moments."}
</request>

{extra}
Pick exactly {n} clips if the video allows it (fewer only if it is truly too short). Each clip must be {lo}-{hi}
seconds long, be understandable on its own, and not overlap other clips. Speech clips start at the start of a
segment and end at the end of a segment; prefer clips whose first sentence works as a hook.

Score each clip 0-100 on four axes and give an overall "score" (how likely it is to go viral):
- "hook": how strongly the first 3 seconds stop the scroll
- "flow": does it have a clear beginning, middle and payoff without missing context
- "value": how useful, emotional or entertaining it is for the viewer
- "trend": how well the topic fits what performs on Reels now

For each clip write, in {lang}:
- "title": a punchy on-screen hook, max 7 words, no emoji, no hashtags
- "caption": an Instagram caption of 1-3 short sentences that makes people watch and follow, ending with a call to action
- "hashtags": 5-8 relevant hashtags without the # sign (mix broad and niche, Uzbek/Russian audience)
- "reason": one sentence on why this moment will work (for the creator)
- "keywords": 2-6 single words copied exactly as spoken in the clip that deserve highlighting in captions and a punch-in zoom (numbers, names, strong emotional words)
- "teaser_start", "teaser_end": if the strongest, most gripping line of the clip is NOT at its very beginning, the start and end (seconds, from the transcript, 1-4 seconds long, at least 3 seconds after the clip start) of that line, to be shown first as a cold-open teaser; use null for both if the clip already opens with its best line
- "emojis": 2-4 objects {{"word": a single word copied exactly as spoken in the clip, "emoji": one fitting emoji}} for the most emotional or concrete moments (money 💰, fire 🔥, idea 💡, warning ⚠️, laugh 😂, heart ❤️, goal 🎯)

Start each clip exactly at the first word of its hook sentence, and end it right after the payoff sentence.

Reply with JSON only:
{{"clips": [{{"start": 12.3, "end": 48.9, "score": 87, "hook": 90, "flow": 80, "value": 85, "trend": 70, "title": "...", "caption": "...", "hashtags": ["..."], "reason": "...", "keywords": ["..."], "teaser_start": 30.1, "teaser_end": 33.0, "emojis": [{{"word": "...", "emoji": "🔥"}}]}}]}}"""
    data = claude_json(prompt, system=SELECT_SYSTEM, max_tokens=8000)
    clips = data.get("clips", data) if isinstance(data, dict) else data
    return [c for c in clips if isinstance(c, dict)]


TONES = {
    "viral": "energetic and curiosity-driven, like a top Reels creator",
    "expert": "calm, expert and trustworthy",
    "funny": "light and funny, with a playful twist",
    "sales": "persuasive, leading to a purchase or a DM, with a clear offer-style call to action",
}


def rewrite_meta(text, title, caption, out_lang, tone="viral"):
    """Новый заголовок/подпись/хэштеги для клипа по его тексту (кнопка «AI: переписать»)."""
    lang = LANG_NAMES.get(out_lang, "the same language as the clip text")
    prompt = f"""This is what is said in a short vertical video:
<clip>
{text[:6000]}
</clip>
Current on-screen title: {title or "-"}
Current caption: {caption or "-"}

Write a better version in {lang}. Tone: {TONES.get(tone, TONES["viral"])}.
Reply with JSON only: {{"title": "max 7 words, no emoji", "caption": "1-3 short sentences ending with a call to action",
"hashtags": ["5-8 hashtags without #"]}}"""
    data = claude_json(prompt, max_tokens=1200, timeout=60)
    if not isinstance(data, dict):
        raise AIError("AI вернул не то")
    return {"title": str(data.get("title") or title or "")[:120], "caption": str(data.get("caption") or "")[:1500],
            "hashtags": [str(h).lstrip("#").replace(" ", "")[:40] for h in (data.get("hashtags") or [])][:10]}


def translate_lines(lines, target_lang):
    """Перевод строк субтитров с сохранением количества и порядка."""
    if not lines:
        return []
    lang = LANG_NAMES.get(target_lang, target_lang)
    out = []
    for i in range(0, len(lines), 120):
        batch = lines[i:i + 120]
        prompt = (f"Translate each subtitle line into {lang}. Keep it short and natural for on-screen captions. "
                  f"Return JSON: {{\"lines\": [..]}} with exactly {len(batch)} strings in the same order.\n\n"
                  + json.dumps(batch, ensure_ascii=False))
        data = claude_json(prompt, max_tokens=4000)
        res = data.get("lines", []) if isinstance(data, dict) else data
        if len(res) != len(batch):
            res = (res + batch)[:len(batch)]  # не потеряем строки, если AI ошибся в количестве
        out.extend(str(x) for x in res)
    return out


def fallback_clips(segments, n, length, duration):
    """Если AI недоступен: равномерно по видео, по границам сегментов."""
    lo, hi = LENGTHS.get(length, LENGTHS["auto"])
    target = (lo + hi) / 2
    if not segments:
        return []
    out, step = [], max(duration / max(n, 1), target)
    t = 0.0
    while len(out) < n and t < duration:
        start_seg = next((s for s in segments if s["start"] >= t), None)
        if not start_seg:
            break
        end_seg = start_seg
        for s in segments:
            if s["start"] >= start_seg["start"] and s["end"] - start_seg["start"] <= hi:
                end_seg = s
        if end_seg["end"] - start_seg["start"] >= lo * 0.8:
            out.append({"start": start_seg["start"], "end": end_seg["end"], "score": 50,
                        "title": "", "caption": "", "hashtags": []})
        t = start_seg["start"] + step
    return out
