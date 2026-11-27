"""Сборка вертикального клипа 9:16: ffmpeg + субтитры ASS с подсветкой текущего слова и заголовком сверху."""

import os
import re
import subprocess

W, H = 1080, 1920
FONT = os.getenv("SUB_FONT", "Montserrat")
HIGHLIGHT = "&H0000E5FF&"   # жёлтый (ASS: &HBBGGRR)
WHITE = "&H00FFFFFF&"


class RenderError(Exception):
    pass


# ===== Подготовка клипов от AI =====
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
        out.append({**c, "start": round(s, 2), "end": round(min(e, duration), 2),
                    "score": int(max(0, min(100, int(c.get("score") or 50)))),
                    "title": str(c.get("title") or "")[:120], "caption": str(c.get("caption") or "")[:1500],
                    "hashtags": [str(h).lstrip("#").replace(" ", "")[:40] for h in (c.get("hashtags") or [])][:10]})
    out.sort(key=lambda c: -c["score"])
    picked = []
    for c in out:
        if all(c["end"] <= p["start"] + 0.5 or c["start"] >= p["end"] - 0.5 for p in picked):
            picked.append(c)
        if len(picked) >= n:
            break
    return picked


# ===== Субтитры =====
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


def build_ass(words, clip_start, clip_end, title, layout, src_w, src_h, translated_chunks=None):
    """words — слова исходника с абсолютным временем. translated_chunks — [(start, end, text)] для перевода
    (там нет таймкодов слов, поэтому показываем фразами без подсветки)."""
    dur = clip_end - clip_start
    if layout == "blur":
        fg_h = min(H, W * src_h / max(src_w, 1)) if src_w >= src_h else H
        sub_y = int((H + fg_h) / 2 + 150) if fg_h < H * 0.75 else int(H * 0.72)
    else:
        sub_y = int(H * 0.72)
    margin_v = max(220, H - sub_y)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Sub,{FONT},82,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,7,2,2,70,70,{margin_v},1
Style: Title,{FONT},64,&H00FFFFFF,&H00FFFFFF,&H00000000,&H8C000000,-1,0,0,0,100,100,0,0,3,18,0,8,90,90,190,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
    if title:
        events.append(f"Dialogue: 1,{_ts(0)},{_ts(dur)},Title,,0,0,0,,{_esc(title)}")

    if translated_chunks:
        for s, e, text in translated_chunks:
            a, b = max(s, clip_start) - clip_start, min(e, clip_end) - clip_start
            if b > a:
                events.append(f"Dialogue: 0,{_ts(a)},{_ts(b)},Sub,,0,0,0,,{_esc(text)}")
    else:
        inside = [w for w in words if w["end"] > clip_start and w["start"] < clip_end]
        chunks = chunk_words(inside)
        for ci, chunk in enumerate(chunks):
            c_start = chunk[0]["start"]
            c_end = chunk[-1]["end"] + 0.15
            if ci + 1 < len(chunks):  # фраза не должна наезжать на следующую
                c_end = min(c_end, chunks[ci + 1][0]["start"])
            for i, w in enumerate(chunk):
                a = (w["start"] if i else c_start) - clip_start
                b = (chunk[i + 1]["start"] if i + 1 < len(chunk) else c_end) - clip_start
                a, b = max(0.0, a), min(dur, b)
                if b <= a:
                    continue
                parts = []
                for j, x in enumerate(chunk):
                    word = _esc(x["word"])
                    parts.append(f"{{\\c{HIGHLIGHT}\\fscx108\\fscy108}}{word}{{\\c{WHITE}\\fscx100\\fscy100}}"
                                 if j == i else word)
                events.append(f"Dialogue: 0,{_ts(a)},{_ts(b)},Sub,,0,0,0,,{' '.join(parts)}")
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


# ===== ffmpeg =====
def render_clip(src, out_path, start, end, ass_text, layout, workdir, fonts_dir=None):
    os.makedirs(workdir, exist_ok=True)
    ass_name = f"subs_{os.getpid()}_{int(start * 1000)}.ass"
    with open(os.path.join(workdir, ass_name), "w", encoding="utf-8") as f:
        f.write(ass_text)
    fonts = f":fontsdir={fonts_dir}" if fonts_dir else ""
    if layout == "crop":
        graph = (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,"
                 f"ass={ass_name}{fonts}[v]")
    else:
        graph = (f"[0:v]split=2[a][b];"
                 f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=luma_radius=28:luma_power=2,"
                 f"eq=brightness=-0.08[bg];"
                 f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];"
                 f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,ass={ass_name}{fonts}[v]")
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", os.path.abspath(src), "-t", f"{end - start:.3f}",
           "-filter_complex", graph, "-map", "[v]", "-map", "0:a?",
           "-c:v", "libx264", "-preset", os.getenv("X264_PRESET", "veryfast"), "-crf", "21", "-pix_fmt", "yuv420p",
           "-r", "30", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-movflags", "+faststart",
           os.path.abspath(out_path)]
    res = subprocess.run(cmd, cwd=workdir, capture_output=True, text=True, timeout=1800)
    if res.returncode != 0 or not os.path.exists(out_path):
        raise RenderError(f"ffmpeg: {res.stderr[-500:]}")
    os.remove(os.path.join(workdir, ass_name))
    return out_path


def thumbnail(video, out_path, at=1.0):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", video, "-frames:v", "1",
                    "-vf", "scale=360:-2", "-q:v", "4", out_path], check=True, timeout=120)
    return out_path
