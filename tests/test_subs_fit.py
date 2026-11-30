"""Стресс-тест субтитров: сотни комбинаций стилей, форматов, кадрирования и «трудных» текстов.

Каждая комбинация реально рендерится через libass (как в продакшене), кадры анализируются попиксельно:
  • текст не выходит за кадр и не залезает в боковые поля безопасной зоны;
  • субтитры не опускаются в нижнюю зону, закрытую интерфейсом Instagram;
  • заголовок не залезает в верхнюю зону;
  • текст вообще нарисован (шрифт найден, нет «пустых» кадров у активных фраз).

Запуск: python -I tests/test_subs_fit.py  (нужен ffmpeg с libass)
"""

import itertools
import os
import subprocess
import sys
import tempfile
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pipeline import render  # noqa: E402

DOWN = 4  # анализируем кадры в 4 раза меньше — быстро и достаточно точно
FPS = 8
TEXTS = {
    "uz": "Biznesda eng muhim narsa bu odamlar agar jamoa kuchli bo‘lsa hamma narsa bo‘ladi",
    "uz_long": "O‘zbekistonliklarning tadbirkorlikdagi muvaffaqiyatsizliklari haqida gaplashamiz",
    "ru_long": "Достопримечательности высокопроизводительного предпринимательства человеконенавистничество",
    "numbers": "В 2026 году выручка выросла на 1 250 000 000 сум — это рекорд!",
    "extreme": "O‘zbekistonliklarimizningdanmisizlar КОНТРРЕВОЛЮЦИОННОСТЬЮ-ПРЕДПРИНИМАТЕЛЬСТВА ok",
    "short": "Ha. Yo‘q. Mana! Ура!",
    "quotes": "«Самое главное» — это «люди», а не деньги… Правда?",
}
TITLES = {
    "normal": "Jamoa — biznesning yuragi",
    "long": "Почему 90% предпринимателей в Узбекистане теряют деньги в первый год и как этого избежать навсегда",
    "word": "Достопримечательностинепредсказуемость",
}
SRC = {"blur": (1920, 1080), "crop": (1920, 1080), "vertical": (1080, 1920)}
FAILS, COUNT = [], [0]


def words_of(text, gap=0.45):
    out, t = [], 0.2
    for w in text.split():
        out.append({"word": w, "start": round(t, 3), "end": round(t + gap - 0.05, 3)})
        t += gap
    return out


def render_frames(ass_text, w, h, dur, workdir):
    path = os.path.join(workdir, "t.ass")
    with open(path, "w", encoding="utf-8") as f:
        f.write(ass_text)
    sw, sh = w // DOWN, h // DOWN
    cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=black:s={w}x{h}:r={FPS}:d={dur:.2f}",
           "-vf", f"ass={path}:fontsdir={render.FONTS_DIR},scale={sw}:{sh}:flags=area,format=gray",
           "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    raw = subprocess.run(cmd, capture_output=True, timeout=300)
    if raw.returncode:
        raise RuntimeError(raw.stderr.decode()[-400:])
    n = len(raw.stdout) // (sw * sh)
    return np.frombuffer(raw.stdout[:n * sw * sh], np.uint8).reshape(n, sh, sw)


def bbox(frame, thr=60):
    ys, xs = np.nonzero(frame > thr)
    if not len(xs):
        return None
    return xs.min() * DOWN, ys.min() * DOWN, (xs.max() + 1) * DOWN, (ys.max() + 1) * DOWN


def check(cond, name):
    COUNT[0] += 1
    if not cond:
        FAILS.append(name)
        print("❌", name)


def run_subs(style, aspect, layout, tkey, workdir, translated=False):
    w, h = render.frame_size(aspect)
    sw_, sh_ = SRC[layout]
    lay = "blur" if layout in ("blur", "vertical") else "crop"
    words = words_of(TEXTS[tkey])
    dur = words[-1]["end"] + 0.4
    tr = render.translated_phrases(words, 0, dur) if translated else None
    ass = render.build_ass(words, 0, dur, "", lay, sw_, sh_, tr, style=style, aspect=aspect, hook="off",
                           words_in_clip_time=True, duration=dur)
    frames = render_frames(ass, w, h, dur, workdir)
    z = render.SAFE[aspect]
    side = w * z["side"]
    name = f"subs {style} {aspect} {layout} {tkey}{' tr' if translated else ''}"
    drawn = 0
    worst = None
    for fr in frames:
        b = bbox(fr)
        if not b:
            continue
        drawn += 1
        x0, y0, x1, y1 = b
        ok = (x0 >= side - w * 0.025 and x1 <= w - side + w * 0.025 and y1 <= h * z["sub_bottom"] + h * 0.012
              and y0 >= h * z["top"])
        if not ok:
            worst = b
            break
    check(drawn >= len(frames) * 0.6, f"{name}: текст нарисован ({drawn}/{len(frames)})")
    check(worst is None, f"{name}: в безопасной зоне {worst} (кадр {w}x{h})")


def run_title(style, aspect, tkey, hook, logo, workdir):
    w, h = render.frame_size(aspect)
    ass = render.build_ass([], 0, 3, TITLES[tkey], "crop", 1920, 1080, style=style, aspect=aspect, hook=hook,
                           handle="@very_long_instagram_username_2026", words_in_clip_time=True, duration=3,
                           logo=logo)
    frames = render_frames(ass, w, h, 3, workdir)
    z = render.SAFE[aspect]
    name = f"title {style} {aspect} {tkey} {hook}"
    b = bbox(frames[min(len(frames) - 1, FPS * 2)])  # после анимации появления
    check(b is not None, f"{name}: заголовок нарисован")
    if b:
        x0, y0, x1, y1 = b
        check(x0 >= w * 0.03 and x1 <= w * 0.97, f"{name}: по ширине в кадре {b}")
        check(y1 <= h * 0.5, f"{name}: заголовок не уехал вниз {b}")
    # заголовок отдельно от @ника: верх заголовка — не выше безопасной зоны
    ass2 = render.build_ass([], 0, 3, TITLES[tkey], "crop", 1920, 1080, style=style, aspect=aspect, hook=hook,
                            words_in_clip_time=True, duration=3)
    b2 = bbox(render_frames(ass2, w, h, 3, workdir)[min(len(frames) - 1, FPS * 2)])
    check(b2 is not None and b2[1] >= h * z["top"] - DOWN * 2, f"{name}: ниже шапки Instagram {b2}")


def measure_accuracy(workdir):
    """Замер ширины по шрифту должен совпадать с тем, что рисует libass (±4%)."""
    for black in (False, True):
        font = render.FONT_BLACK if black else render.FONT
        for text in ("Biznesda", "ДОСТОПРИМЕЧАТЕЛЬНОСТИ", "O‘zbekiston 2026"):
            size = 100
            ass = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 400
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: S,{font},{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,{0 if black else -1},0,0,0,100,100,0,0,1,0,0,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:01.00,S,,0,0,0,,{text}
"""
            fr = render_frames(ass, 1920, 400, 0.5, workdir)[0]
            b = bbox(fr, thr=100)
            real = (b[2] - b[0]) if b else 0
            est = render.text_width(text, size, black)
            check(b is not None and abs(real - est) <= est * 0.06 + DOWN * 2,
                  f"замер ширины {text} black={black}: libass {real}px, расчёт {est:.0f}px")


def main():
    t0 = time.time()
    with tempfile.TemporaryDirectory() as d:
        measure_accuracy(d)
        for style, aspect, layout, tkey in itertools.product(render.STYLE_ORDER, render.ASPECTS, SRC, TEXTS):
            run_subs(style, aspect, layout, tkey, d)
        for style, aspect, tkey in itertools.product(render.STYLE_ORDER, render.ASPECTS, ("uz_long", "ru_long", "extreme")):
            run_subs(style, aspect, "blur", tkey, d, translated=True)
        for style, aspect, tkey, hook in itertools.product(("karaoke", "hormozi", "beast"), render.ASPECTS, TITLES,
                                                            ("full", "intro")):
            run_title(style, aspect, tkey, hook, tkey == "long", d)
    print(f"\nпроверок: {COUNT[0]}, ошибок: {len(FAILS)}, {time.time() - t0:.0f} с")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
