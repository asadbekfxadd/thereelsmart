"""Проверки «AI-режиссёра»: сильное начало, тизер, ритм, звуки, эмодзи. Запуск: python -I tests/test_director.py"""
import os
import sys
import tempfile
import wave

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pipeline import director, render  # noqa: E402

FAILS = []


def check(cond, name):
    print(("✅ " if cond else "❌ ") + name)
    if not cond:
        FAILS.append(name)


def words_of(text, t=0.5):
    out = []
    for w in text.split():
        out.append({"word": w, "start": round(t, 2), "end": round(t + 0.38, 2)})
        t += 0.45
    return out


W = words_of("Ну вот смотрите. Biznesda eng muhim narsa bu odamlar. Agar jamoa kuchli bo'lsa pul ham keladi. "
             "Bu juda katta sir emas lekin hamma bilmaydi")
s, e = director.tidy_bounds(W, 0.5, W[13]["end"])  # клип обрывается на «...bo'lsa pul»
check(abs(s - W[3]["start"]) < 0.01, f"«Ну вот смотрите.» в начале убрано ({s})")
check(abs(e - (W[15]["end"] + 0.1)) < 0.01, f"конец дотянут до «keladi.» ({e})")
check(director.tidy_bounds(words_of("Biznes bu odamlar. Va hammasi."), 0.5, 3) == (0.5, 3), "сильное начало не трогаем")
ss, ee = director.tidy_bounds(words_of("ну ну ну ну"), 0.5, 2.2)
check(ee - ss >= 1.0, "из одних пустых слов клип не обнуляем")

check(director.pick_teaser(W, 0.5, 20, [W[13]["start"], W[18]["end"]]) is not None, "тизер из середины принят")
check(director.pick_teaser(W, 0.5, 20, [0.6, 2.0]) is None, "тизер в самом начале не нужен")
check(director.pick_teaser(W, 0.5, 20, [W[10]["start"], W[23]["end"]])[1] - W[10]["start"] <= 4.6,
      "слишком длинный тизер обрезан до 4.5 с")
check(director.pick_teaser(W, 0.5, 20, ["x", None]) is None, "мусор от AI не ломает монтаж")

p, k = render.plan_pieces(W, 0.5, W[-1]["end"], zoom=True, emphasis={13}, teaser=(W[13]["start"], W[18]["end"]))
check(p[0].get("teaser") and p[0]["o"] == 0, "тизер — первый кусок")
check(any(x.get("zoom", 1) > 1.15 for x in p), "наезд на ключевом слове")
check(abs(render.total_duration(p) - (W[-1]["end"] - 0.5 + W[18]["end"] - W[13]["start"])) < 0.1,
      "длина = тизер + клип")
check(all(x["b"] - x["a"] <= 6.0 for x in p), "смена плана не реже чем раз в ~5.5 с")
check(sum(1 for w in k if w.get("teaser")) == 6, "слова тизера есть в субтитрах")
main = [w for w in k if not w.get("teaser")]
check(all(b["start"] >= a["start"] for a, b in zip(main, main[1:])), "субтитры клипа идут по порядку")

ev = director.sfx_events(p, True, [3.0])
check(ev[0] == (0.05, "pop"), "«поп» на заголовке")
wh = [t for t, kind in ev if kind == "whoosh"]
check(all(b - a >= 2.7 for a, b in zip(wh, wh[1:])), f"«вжух» не чаще раза в ~3 с {wh}")
check(any(kind == "riser" for _, kind in ev), "нарастание в конце тизера")
with tempfile.TemporaryDirectory() as d:
    path = director.sfx_track(ev, 12, os.path.join(d, "fx.wav"))
    with wave.open(path) as w:
        check(abs(w.getnframes() / w.getframerate() - 12.5) < 0.05, "дорожка эффектов нужной длины")
    png = director.emoji_png("🔥", 140, os.path.join(d, "e.png"))
    check(png is None or os.path.getsize(png) > 1000, "эмодзи рисуется (или тихо пропускается без шрифта)")
mo = director.emoji_moments(k, [{"word": "pul", "emoji": "💰"}, {"word": "odamlar.", "emoji": "🔥"},
                                {"word": "нет_такого", "emoji": "x"}])
check(len(mo) == 2 and all(b - a <= 1.3 for a, b, _ in mo), f"эмодзи на нужных словах {mo}")
print("\nFAILED:", FAILS or "нет")
sys.exit(1 if FAILS else 0)
