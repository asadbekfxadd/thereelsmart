import os, sys, tempfile, json
sys.path.insert(0, os.getcwd())
from pipeline import render, vision, director, source
ok = err = 0
def chk(c, m):
    global ok, err
    if c: ok += 1
    else: err += 1; print("FAIL", m)
# 1. серии
ev = [{"t": t, "type": k, "intensity": i} for t, k, i in [(5, "jab", 4), (5.6, "cross", 6), (6.3, "hook", 7), (7.1, "high kick", 9),
      (20, "low kick", 3), (40, "takedown", 8), (41.5, "jab", 4)]]
s = vision.series_from_events(ev, 3, 6, 15, 60)
chk(len(s) == 3, s); chk(s[0]["replay"] == 7.1 and s[0]["count"] == 4, s[0])
chk(s[0]["start"] <= 3.8 and s[0]["end"] >= 8.6, s[0])
cl = vision.to_clips([], ev, 3, 6, 15, 60, "ru")
chk(cl[0]["title"] == "Хайкик в голову", cl[0]["title"]); chk(cl[0]["details"]["replay"] == 7.1, cl[0])
hl = [{"start": 4, "end": 9, "score": 95, "replay": 7.1, "title": "Серия и хайкик", "caption": "c", "hashtags": ["#mma"]}]
cl = vision.to_clips(hl, ev, 3, 6, 15, 60)
chk(cl[0]["title"] == "Серия и хайкик" and cl[0]["hashtags"] == ["mma"], cl[0])
chk(len(cl) == 3 and all(a["end"] <= b["start"] + .3 or a["start"] >= b["end"] - .3 for a in cl for b in cl if a is not b), cl)
chk(vision.default_title(["jab", "cross", "hook"]) == "Серия из 3 ударов", "combo")
# 2. replay
pieces, kept = render.plan_pieces([], 2.0, 12.0)
kept = [{"word": "a", "start": 1.0, "end": 1.3}, {"word": "b", "start": 7.0, "end": 7.4}]
p2, k2, at = render.add_replay(pieces, kept, 6.0)
chk(at is not None and any(p.get("replay") for p in p2), p2)
rp = next(p for p in p2 if p.get("replay"))
chk(abs(render.piece_len(rp) - 3.0) < 0.01, rp)
chk(abs(render.total_duration(p2) - 13.0) < 0.02, render.total_duration(p2))
chk(k2[0]["start"] == 1.0 and abs(k2[1]["start"] - 10.0) < 0.01, k2)
os_ = 0
for p in p2:
    chk(abs(p["o"] - os_) < 0.01, ("o", p)); os_ += render.piece_len(p)
chk(abs(render.map_time(p2, 8.0) - 9.0) < 0.01, render.map_time(p2, 8.0))
ev2 = director.sfx_events(p2, True, [])
chk(any(k == "boom" and abs(t - (at + 1.8)) < 0.05 for t, k in ev2), ev2)
# 3. реальный рендер
w = tempfile.mkdtemp()
src = os.path.join(w, "s.mp4")
os.system(f"ffmpeg -v error -y -f lavfi -i testsrc2=s=640x360:r=30:d=14 -f lavfi -i sine=f=440:d=14 -shortest -c:v libx264 -c:a aac {src}")
ass = render.build_ass([], 1080, 1920) if False else None
try:
    import inspect
    sig = inspect.signature(render.build_ass)
except Exception: pass
fa, fr = os.path.join(w, "f.wav"), None
director.sfx_track(ev2, render.total_duration(p2), fa)
for p in p2: p["cx"] = 0.5
out = os.path.join(w, "o.mp4")
empty_ass = "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\nStyle: Default,Arial,40,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
render.render_clip(src, out, 2.0, 12.0, empty_ass, "crop", w, pieces=p2, src_w=640, src_h=360, sfx_path=fa)
d = source.probe(out)["duration"]
chk(abs(d - 13.0) < 0.35, ("dur", d))
# 4. vision с подменённым AI: раскадровка уходит картинками, ответ разбирается
from pipeline import ai
seen = {}
def fake(content, system="", max_tokens=0, timeout=0):
    seen["imgs"] = sum(1 for b in content if b.get("type") == "image")
    seen["labels"] = [b["text"] for b in content if b.get("type") == "text"][:2]
    return json.dumps({"events": [{"t": 3.1, "type": "Cross", "intensity": 6}, {"t": 4.0, "type": "high kick", "intensity": 9},
                                  {"t": 99, "type": "jab", "intensity": 5}],
                       "highlights": [{"start": 2, "end": 7, "score": 90, "replay": 4.0, "title": "Хайкик", "caption": "x",
                                       "hashtags": ["mma"]}]})
ai.claude = fake
evs, hls = vision.find_events(src, 14, w, "удары", None, "ru")
chk(seen["imgs"] == 4 and "0.2s" in seen["labels"][0], seen)
chk(len(evs) == 2 and evs[0]["type"] == "cross", evs)
cl = vision.to_clips(hls, evs, 2, 6, 12, 14)
chk(cl[0]["details"]["replay"] == 4.0 and cl[0]["end"] - cl[0]["start"] >= 6, cl)
ai.claude = lambda *a, **k: "no json here"
chk(vision.find_events(src, 14, w) == ([], []), "bad json")
chk(len(vision.sample_times(600, [{"t": i, "score": (i % 37) / 37} for i in range(600)])) <= 168, "budget")
print("checks", ok, "errors", err)
sys.exit(1 if err else 0)
