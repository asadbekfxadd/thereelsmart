"""Расшифровка речи с таймкодами слов через OpenAI-совместимый Whisper API (Groq / OpenAI).

Аудио режется на куски по 20 минут (лимит API — 25 МБ на файл), таймкоды склеиваются.
"""

import os
import subprocess
import time

import requests

from config import TRANSCRIBE_API_KEY, TRANSCRIBE_BASE_URL, TRANSCRIBE_MODEL

CHUNK_SEC = 20 * 60


class TranscribeError(Exception):
    pass


def extract_audio(src, out_path, start=0.0, duration=None):
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", src]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", out_path]
    subprocess.run(cmd, check=True, timeout=1800)
    return out_path


# Подсказка Whisper: узбекский латиницей с правильными oʻ/gʻ и пунктуацией — меньше кириллицы и «турецкого»
UZ_PROMPT = "Assalomu alaykum! Bugun sizlarga o'zbek tilida gapirib beraman: g'oya, o'g'il, ta'lim, ma'lumot."


def _call_api(audio_path, language=None, prompt=None):
    if language == "uz":
        prompt = f"{UZ_PROMPT} {prompt}" if prompt else UZ_PROMPT
    if not TRANSCRIBE_API_KEY:
        raise TranscribeError("Не задан TRANSCRIBE_API_KEY (Groq или OpenAI)")
    data = [("model", TRANSCRIBE_MODEL), ("response_format", "verbose_json"),
            ("timestamp_granularities[]", "word"), ("timestamp_granularities[]", "segment"),
            ("temperature", "0")]
    if language:
        data.append(("language", language))
    if prompt:  # словарь: имена, бренды, термины — Whisper пишет их правильно
        data.append(("prompt", prompt[:800]))
    last = None
    for attempt in range(4):
        with open(audio_path, "rb") as f:
            try:
                r = requests.post(f"{TRANSCRIBE_BASE_URL}/audio/transcriptions",
                                  headers={"Authorization": f"Bearer {TRANSCRIBE_API_KEY}"},
                                  data=data, files={"file": (os.path.basename(audio_path), f, "audio/mpeg")},
                                  timeout=600)
            except requests.RequestException as e:
                last = str(e)
                time.sleep(5 * (attempt + 1))
                continue
        if r.status_code == 200:
            return r.json()
        last = f"{r.status_code}: {r.text[:300]}"
        if r.status_code in (429, 500, 502, 503, 504):
            time.sleep(min(60, int(r.headers.get("retry-after", 0) or 0) or 10 * (attempt + 1)))
            continue
        break
    raise TranscribeError(f"Ошибка распознавания речи ({last})")


def _words_from_segments(segments):
    """Если API не вернул слова — равномерно раскладываем слова внутри сегмента."""
    words = []
    for s in segments:
        parts = s["text"].split()
        if not parts:
            continue
        step = (s["end"] - s["start"]) / len(parts)
        for i, w in enumerate(parts):
            words.append({"word": w, "start": s["start"] + i * step, "end": s["start"] + (i + 1) * step})
    return words


def transcribe(src, duration, workdir, language=None, on_progress=None, prompt=None):
    """→ {"language", "segments": [{start,end,text}], "words": [{start,end,word}]}"""
    segments, words, detected = [], [], language
    offset, n = 0.0, 0
    total_chunks = max(1, int((duration + CHUNK_SEC - 1) // CHUNK_SEC))
    while offset < duration - 0.5:
        length = min(CHUNK_SEC, duration - offset)
        part = os.path.join(workdir, f"audio_{n}.mp3")
        extract_audio(src, part, offset, length)
        res = _call_api(part, language, prompt)
        if not language:
            got = _norm_lang(res.get("language"))
            if got in MISDETECTED_AS_UZ:
                # Whisper часто принимает узбекскую речь за турецкую/азербайджанскую — переслушиваем как узбекскую
                res = _call_api(part, "uz", prompt)
                got = "uz"
            if got in ("uz", "ru", "en"):
                language = got  # остальные куски — на том же языке, без повторного угадывания
        detected = detected or language or res.get("language")
        for s in res.get("segments", []) or []:
            text = (s.get("text") or "").strip()
            if text:
                segments.append({"start": offset + float(s["start"]), "end": offset + float(s["end"]), "text": text})
        chunk_words = [{"word": (w.get("word") or "").strip(), "start": offset + float(w["start"]),
                        "end": offset + float(w["end"])} for w in (res.get("words") or []) if (w.get("word") or "").strip()]
        if not chunk_words:
            chunk_words = _words_from_segments([s for s in segments if s["start"] >= offset])
        words.extend(chunk_words)
        os.remove(part)
        offset += length
        n += 1
        if on_progress:
            on_progress(n / total_chunks)
    return {"language": _norm_lang(detected), "segments": segments, "words": words}


# Рынок — Узбекистан: тюркские языки, с которыми Whisper путает узбекский, считаем узбекским
MISDETECTED_AS_UZ = {x.strip() for x in os.getenv("MISDETECTED_AS_UZ", "tr,az,tk,kk,ky,ug,tt,ba").split(",") if x.strip()}

_LANG = {"uzbek": "uz", "russian": "ru", "english": "en", "kazakh": "kk", "tajik": "tg", "turkish": "tr",
         "azerbaijani": "az", "turkmen": "tk", "kyrgyz": "ky", "uyghur": "ug", "tatar": "tt", "bashkir": "ba"}


def _norm_lang(lang):
    if not lang:
        return ""
    lang = lang.lower()
    return _LANG.get(lang, lang[:2])
