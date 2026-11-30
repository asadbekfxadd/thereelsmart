"""«Оператор» для экшена: камера ведёт бойцов, чтобы удары не уходили за кадр.

Вертикальный кадр из горизонтального видео — это лишь ~32% ширины. Если рамка стоит на месте, бойцы,
которые двигаются по рингу, уходят из кадра. Поэтому:
1. Раз в 1/5 секунды находим, где действие: люди (HOG-детектор OpenCV) + движение (разница кадров).
2. Сглаживаем путь как живой оператор: мёртвая зона (не дёргаемся от каждого шага), ограничение скорости
   панорамы, мгновенный переход на смене плана (склейка в самом видео).
3. Если бойцы разошлись шире вертикального кадра — берём кадр шире и кладём его на размытый фон,
   чтобы были видны оба и их руки и ноги целиком. Сверху и снизу ничего не обрезаем (без зума).
"""

import subprocess

FPS_T = 5          # анализируем 5 кадров в секунду
SW = 416           # ширина кадра для анализа


def _frames(src, start, end, src_w, src_h):
    import numpy as np
    sh = max(2, int(round(SW * src_h / src_w / 2)) * 2)
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-i", src, "-t", f"{end - start:.3f}",
           "-vf", f"fps={FPS_T},scale={SW}:{sh},format=gray", "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=900).stdout
    except subprocess.TimeoutExpired:
        return None, sh
    n = len(raw) // (SW * sh)
    if not n:
        return None, sh
    return np.frombuffer(raw[:n * SW * sh], dtype=np.uint8).reshape(n, sh, SW), sh


def track_action(src, start, end, src_w, src_h):
    """→ [(t, cx, left, right, cut)] в долях ширины исходника (t — секунды исходника). Пусто без OpenCV."""
    if src_w <= 0 or src_h <= 0 or end - start < 0.5:
        return []
    try:
        import cv2
        import numpy as np
    except Exception:  # noqa: BLE001
        return []
    frames, sh = _frames(src, start, end, src_w, src_h)
    if frames is None:
        return []
    hog = cv2.HOGDescriptor()
    hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
    out, prev = [], None
    for k, f in enumerate(frames):
        t = start + k / FPS_T
        g = cv2.GaussianBlur(f, (5, 5), 0)
        cut = False
        mask = None
        if prev is not None:
            d = cv2.absdiff(g, prev)
            if float(d.mean()) > 38:  # смена плана в самом видео — не плавно, а сразу
                cut = True
            else:
                mask = d > 22
                if mask.mean() > 0.55:  # камера сама дёрнулась — движение по всему кадру ничего не говорит
                    mask = None
        prev = g
        boxes = []
        try:
            rects, weights = hog.detectMultiScale(f, winStride=(8, 8), padding=(8, 8), scale=1.06)
            for (x, y, w, h), wt in zip(rects, np.ravel(weights) if len(rects) else []):
                if wt < 0.3 or h < sh * 0.22:
                    continue
                mv = float(mask[y:y + h, x:x + w].mean()) if mask is not None else 0.05
                boxes.append((float(wt) + 4 * mv, x, x + w))
        except cv2.error:
            boxes = []
        boxes.sort(key=lambda b: -b[0])
        if boxes:
            top = boxes[:2]
            left, right = min(b[1] for b in top) / SW, max(b[2] for b in top) / SW
            out.append((t, (left + right) / 2, left, right, cut))
            continue
        if mask is not None and mask.mean() > 0.002:
            cols = mask.sum(axis=0).astype(float)
            c = np.cumsum(cols)
            tot = c[-1]
            lo = int(np.searchsorted(c, tot * 0.12)) / SW
            hi = int(np.searchsorted(c, tot * 0.88)) / SW
            out.append((t, (lo + hi) / 2, lo, hi, cut))
            continue
        out.append((t, None, None, None, cut))
    return out


def smooth_path(track, share, dead=0.035, max_speed=0.55):
    """Сырые точки → плавный путь камеры [(t, cx, cut)].
    share — доля ширины исходника, которую занимает вертикальный кадр (~0.32 для 16:9 → 9:16).
    max_speed — сколько ширины кадра камера может пройти за секунду."""
    if not track:
        return []
    import numpy as np
    ts = [p[0] for p in track]
    raw = [p[1] for p in track]
    known = [i for i, v in enumerate(raw) if v is not None]
    if not known:
        return [(t, 0.5, False) for t in ts]
    # дыры (никого не нашли) — держим ближайшую известную точку
    filled, last = [], raw[known[0]]
    for v in raw:
        last = v if v is not None else last
        filled.append(last)
    arr = np.array(filled)
    # медиана по 5 точкам убирает одиночные ложные срабатывания
    med = np.array([np.median(arr[max(0, i - 2):i + 3]) for i in range(len(arr))])
    half = share / 2
    path, x = [], float(np.clip(med[0], half, 1 - half))
    step = max_speed / FPS_T
    for i, t in enumerate(ts):
        target = float(np.clip(med[i], half, 1 - half))
        cut = track[i][4]
        if cut:
            # после склейки ждём 2 кадра, чтобы новая цель устоялась, и встаём на неё сразу
            j = min(len(med) - 1, i + 2)
            x = float(np.clip(med[j], half, 1 - half))
        else:
            diff = target - x
            if abs(diff) > dead:
                # мягкий старт и разгон: чем дальше цель, тем быстрее, но не быстрее max_speed
                move = diff * 0.35
                x += max(-step, min(step, move))
        path.append((t, round(x, 4), bool(cut)))
    return path


def width_needed(track, a, b, share):
    """Какая ширина кадра нужна, чтобы бойцы на отрезке [a, b] целиком помещались (доля ширины исходника)."""
    spans = sorted(p[3] - p[2] for p in track if a <= p[0] <= b and p[2] is not None)
    if not spans:
        return share
    need = spans[int(len(spans) * 0.75)] * 1.25 + 0.04
    if need <= share * 1.08:
        return share
    return round(min(1.0, need), 3)


def assign(pieces, track, share):
    """Каждому куску — путь камеры (локальное время куска → cx) и ширина кадра."""
    path = smooth_path(track, share)
    if not path:
        return pieces, False
    out = []
    for parent in pieces:
        prev_cw = None
        for p in _split([parent]):
            # ширина меняется только на стыке частей (~4 с) и только заметно — как монтажный переход общий/крупный
            cw = width_needed(track, p["a"], p["b"], share)
            if prev_cw is not None and abs(cw - prev_cw) < 0.12:
                cw = prev_cw
            prev_cw = cw
            half = cw / 2
            pts = [(t, x, c) for t, x, c in path if p["a"] - 0.21 <= t <= p["b"] + 0.21]
            if not pts:
                pts = [min(path, key=lambda q: abs(q[0] - p["a"]))]
            loc = []
            for t, x, c in pts:
                lt = round(max(0.0, t - p["a"]), 3)
                xx = round(min(max(x, half), 1 - half), 4)
                if c and loc:
                    loc.append((max(0.0, lt - 0.01), loc[-1][1]))  # склейка: до неё старое место, потом сразу новое
                loc.append((lt, xx))
            out.append(dict(p, cx=loc[0][1], path=thin(loc), cw=cw))
    return out, True


def _split(pieces, chunk=4.0):
    """Длинные куски режем на части по ~4 с (одна склейка без шва): у ffmpeg предел вложенности выражения."""
    out = []
    for p in pieces:
        n = int((p["b"] - p["a"]) // chunk) if p.get("speed", 1.0) == 1.0 else 0
        if n < 1 or p["b"] - p["a"] - n * chunk < 1.0 and n == 1:
            out.append(p)
            continue
        bounds = [p["a"] + k * chunk for k in range(n + 1)]
        if p["b"] - bounds[-1] < 1.0:
            bounds[-1] = p["b"]
        else:
            bounds.append(p["b"])
        for k, (a, b) in enumerate(zip(bounds, bounds[1:])):
            out.append(dict(p, a=round(a, 3), b=round(b, 3), o=round(p["o"] + a - p["a"], 4),
                            gap_before=p.get("gap_before") if k == 0 else False, seam=k > 0))
    return out


def thin(loc, tol=0.006):
    """Убираем точки, которые лежат на прямой между соседями (короче выражение для ffmpeg)."""
    if len(loc) <= 2:
        return loc
    res = [loc[0]]
    for i in range(1, len(loc) - 1):
        (t0, x0), (t1, x1), (t2, x2) = res[-1], loc[i], loc[i + 1]
        if t2 - t0 <= 0:
            continue
        pred = x0 + (x2 - x0) * (t1 - t0) / (t2 - t0)
        if abs(pred - x1) > tol:
            res.append(loc[i])
    res.append(loc[-1])
    return res


def x_expr(path, scale_w, crop_w, speed=1.0):
    """Путь камеры → выражение ffmpeg для x кадрирования (кусочно-линейное по t)."""
    pts = [(t / speed, x * scale_w - crop_w / 2) for t, x in path]
    pts = [(t, max(0.0, min(scale_w - crop_w, x))) for t, x in pts]
    if len(pts) == 1:
        return f"{pts[0][1]:.1f}"
    expr = f"{pts[-1][1]:.1f}"
    for (t0, x0), (t1, x1) in reversed(list(zip(pts, pts[1:]))):
        if t1 - t0 <= 0.0005:
            seg = f"{x1:.1f}"
        else:
            seg = f"{x0:.1f}+({x1 - x0:.1f})*(t-{t0:.3f})/{t1 - t0:.3f}"
        expr = f"if(lt(t\\,{t1:.3f})\\,{seg}\\,{expr})"
    return f"if(lt(t\\,{pts[0][0]:.3f})\\,{pts[0][1]:.1f}\\,{expr})"
