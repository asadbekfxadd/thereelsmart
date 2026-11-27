"""Claude: выбирает лучшие моменты, пишет заголовки/подписи/хэштеги, переводит субтитры."""

import json
import re
import time

import requests

from config import AI_MODEL, ANTHROPIC_API_KEY

LENGTHS = {"auto": (20, 60), "short": (15, 30), "medium": (30, 60), "long": (60, 90)}
LANG_NAMES = {"uz": "Uzbek (Latin script)", "ru": "Russian", "en": "English"}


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


def _json(text):
    m = re.search(r"\{.*\}|\[.*\]", text, re.S)
    if not m:
        raise AIError("AI вернул не JSON")
    return json.loads(m.group(0))


def transcript_lines(segments, max_chars=300_000):
    lines = [f"[{s['start']:.1f}-{s['end']:.1f}] {s['text']}" for s in segments]
    text = "\n".join(lines)
    return text[:max_chars]


SELECT_SYSTEM = (
    "You are a senior short-form video editor who cuts long videos into viral Instagram Reels. "
    "You pick self-contained moments with a strong hook in the first 3 seconds, a clear payoff, and no dangling "
    "context. Never cut mid-sentence. You only use timestamps that exist in the transcript."
)


def select_clips(segments, user_prompt, n, length, duration, out_lang):
    lo, hi = LENGTHS.get(length, LENGTHS["auto"])
    lang = LANG_NAMES.get(out_lang, "the same language as the transcript")
    prompt = f"""Transcript of a {duration / 60:.0f}-minute video, one line per segment: [start-end seconds] text.

<transcript>
{transcript_lines(segments)}
</transcript>

The creator's request (follow it; it may be in Uzbek or Russian):
<request>
{user_prompt.strip() or "Pick the most engaging, viral-worthy moments."}
</request>

Pick up to {n} clips. Each clip must be {lo}-{hi} seconds long, start at the start of a segment and end at the end of a segment,
be understandable on its own, and not overlap other clips. Rank by how likely it is to go viral (score 0-100).

For each clip write, in {lang}:
- "title": a punchy on-screen hook, max 7 words, no emoji, no hashtags
- "caption": an Instagram caption of 1-3 short sentences that makes people watch and follow
- "hashtags": 5-8 relevant hashtags without the # sign

Reply with JSON only:
{{"clips": [{{"start": 12.3, "end": 48.9, "score": 87, "title": "...", "caption": "...", "hashtags": ["..."]}}]}}"""
    data = _json(claude(prompt, system=SELECT_SYSTEM, max_tokens=4000))
    clips = data.get("clips", data) if isinstance(data, dict) else data
    return [c for c in clips if isinstance(c, dict)]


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
        data = _json(claude(prompt, max_tokens=4000))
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
