"""Анализ «экшена» в видео: движение в кадре и громкость по секундам.

Нужен для видео, где главное не речь: спорт, удары, танцы, трюки, реакции. Речь даёт расшифровка,
а этот модуль показывает, где в кадре что-то происходит — AI и запасной алгоритм выбирают моменты по нему.
"""

import subprocess


def energy_timeline(src, duration, step=1.0):
    """→ [{"t", "motion", "loud", "score"}] на каждую секунду, значения 0..1. Пусто, если не вышло."""
    try:
        import numpy as np
    except Exception:  # noqa: BLE001
        return []
    n = max(1, int(duration // step))
    motion = np.zeros(n)
    loud = np.zeros(n)
    # движение: разница соседних кадров на маленькой картинке (4 кадра в секунду)
    w, h, fps = 64, 36, 4
    try:
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", src, "-vf", f"fps={fps},scale={w}:{h},format=gray",
                              "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True, timeout=900).stdout
        frames = np.frombuffer(raw[:len(raw) // (w * h) * w * h], np.uint8).reshape(-1, h, w).astype(np.float32)
        if len(frames) > 1:
            diff = np.abs(np.diff(frames, axis=0)).mean(axis=(1, 2))
            for i, d in enumerate(diff):
                k = min(n - 1, int((i + 1) / fps / step))
                motion[k] = max(motion[k], d)
    except Exception:  # noqa: BLE001
        pass
    # громкость: RMS по 0.25 с, в секунду берём пик (удары, крики, смех)
    rate = 8000
    try:
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", src, "-vn", "-ac", "1", "-ar", str(rate), "-f", "s16le",
                              "-"], capture_output=True, timeout=900).stdout
        a = np.frombuffer(raw[:len(raw) // 2 * 2], np.int16).astype(np.float32) / 32768
        win = rate // 4
        for i in range(0, len(a) - win, win):
            k = min(n - 1, int(i / rate / step))
            loud[k] = max(loud[k], float(np.sqrt(np.mean(a[i:i + win] ** 2))))
    except Exception:  # noqa: BLE001
        pass

    def norm(x):
        hi = np.percentile(x, 95) if x.any() else 0
        return np.clip(x / hi, 0, 1) if hi > 0 else x

    motion, loud = norm(motion), norm(loud)
    score = 0.6 * motion + 0.4 * loud
    return [{"t": round(i * step, 2), "motion": round(float(m), 3), "loud": round(float(v), 3),
             "score": round(float(s), 3)} for i, (m, v, s) in enumerate(zip(motion, loud, score))]


def timeline_text(tl):
    """Компактно для AI: по строке цифр 0–9 на секунду, с отметками каждые 10 секунд."""
    if not tl:
        return ""
    m = "".join(str(min(9, int(x["motion"] * 9.99))) for x in tl)
    v = "".join(str(min(9, int(x["loud"] * 9.99))) for x in tl)
    rows = []
    for i in range(0, len(tl), 60):
        rows.append(f"{i:>5}s motion {m[i:i + 60]}\n{'':>6} sound  {v[i:i + 60]}")
    return "\n".join(rows)


def speech_coverage(words, start, end):
    """Какая доля отрезка занята речью (0..1)."""
    if end <= start:
        return 0.0
    spoken = sum(max(0.0, min(w["end"], end) - max(w["start"], start)) for w in words)
    return min(1.0, spoken / (end - start))


def action_clips(tl, n, lo, hi, duration, words=()):
    """Запасной выбор моментов по экшену: окна с максимальной «энергией», без пересечений."""
    if not tl:
        return []
    import numpy as np
    s = np.array([x["score"] for x in tl])
    length = int(round(min(hi, max(lo, (lo + hi) / 2))))
    length = max(3, min(length, len(s)))
    sums = np.convolve(s, np.ones(length), "valid")
    order = np.argsort(-sums)
    picked = []
    for i in order:
        a, b = float(i), float(i + length)
        if all(b <= p[0] or a >= p[1] for p in picked):
            picked.append((a, b, float(sums[i] / length)))
        if len(picked) >= n:
            break
    out = []
    for a, b, sc in sorted(picked):
        out.append({"start": max(0.0, a - 0.3), "end": min(duration, b + 0.3), "score": int(40 + 55 * sc),
                    "title": "", "caption": "", "hashtags": [], "action": True})
    return out


def fill_clips(tl, existing, need, lo, hi, duration, gap=0.3):
    """Добираем `need` клипов в свободных местах видео (между уже выбранными), каждый раз — самый «живой» отрезок."""
    if not tl or need <= 0:
        return []
    import numpy as np
    s = np.array([x["score"] for x in tl])
    taken = sorted((c["start"], c["end"]) for c in existing)
    out = []
    target = (lo + hi) / 2
    for _ in range(need):
        free, cur = [], 0.0
        for a, b in sorted(taken):
            if a - gap - cur >= lo:
                free.append((cur, a - gap))
            cur = max(cur, b + gap)
        if duration - cur >= lo:
            free.append((cur, duration))
        best = None
        for a, b in free:
            length = min(target, b - a)
            L = max(1, int(length))
            i0, i1 = int(np.ceil(a)), int(b - L)
            for i in range(i0, max(i0, i1) + 1):
                e = float(s[i:i + L].mean()) if i + L <= len(s) else 0.0
                if best is None or e > best[0]:
                    best = (e, float(i), min(duration, float(i) + length))
        if not best:
            break
        e, a, b = best
        clip = {"start": round(a, 2), "end": round(b, 2), "score": int(40 + 55 * e), "title": "", "caption": "",
                "hashtags": [], "action": True}
        out.append(clip)
        taken.append((a, b))
    return out
