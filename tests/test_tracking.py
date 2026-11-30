"""Оператор для экшена: бойцы не уходят за кадр (синтетическое видео: «боец» бегает по рингу, потом двое расходятся)."""
import os, subprocess, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np
from pipeline import render, tracking

ok = err = 0
def chk(c, m):
    global ok, err
    if c: ok += 1
    else: err += 1; print("FAIL", m)

W, H, FPS, D = 1280, 720, 30, 14
w = tempfile.mkdtemp()
src = os.path.join(w, "fight.mp4")
def xs(t):
    if t < 8:  # бежит влево-вправо
        return [int(100 + 1000 * (0.5 - 0.5 * np.cos(t / 8 * 2 * np.pi * 1)))]
    return [150, 1050]  # двое разошлись по краям
p = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H}", "-r", str(FPS),
                      "-i", "-", "-f", "lavfi", "-i", f"sine=d={D}", "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                      "-c:a", "aac", src], stdin=subprocess.PIPE)
rng = np.random.default_rng(1)
for i in range(D * FPS):
    t = i / FPS
    f = np.full((H, W), 40, np.uint8)
    for x in xs(t):
        wob = int(25 * np.sin(t * 9 + x))  # «удары» — тело шевелится
        f[160:620, x + wob:x + wob + 90] = 235
        f[200:260, x + 90 + wob:x + 170 + wob] = 235  # рука
    p.stdin.write(f.tobytes())
p.stdin.close(); p.wait()

tr = tracking.track_action(src, 0, D, W, H)
chk(len(tr) >= D * 4, len(tr))
share = (1080 / 1920) / (W / H)
pieces, _ = render.plan_pieces([], 0.0, float(D))
pieces = [dict(q, cx=0.5) for q in pieces]
pc, found = tracking.assign(pieces, tr, share)
chk(found and all(q.get("path") for q in pc), pc[:1])
chk(any(q["cw"] > share * 1.2 for q in pc if q["a"] >= 8), [(q["a"], q["cw"]) for q in pc])
chk(all(q["cw"] == share for q in pc if q["b"] <= 8), [(q["a"], q["cw"]) for q in pc])
for q in pc:
    chk(q["path"] and max(len(q["path"]), 0) < 60, len(q["path"]))
out = os.path.join(w, "out.mp4")
ass = "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\nStyle: Default,Arial,40,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
render.render_clip(src, out, 0, D, ass, "track", w, pieces=pc, src_w=W, src_h=H)
raw = subprocess.run(["ffmpeg", "-v", "error", "-i", out, "-vf", "fps=4,scale=270:480,format=gray", "-f", "rawvideo",
                      "-pix_fmt", "gray", "-"], capture_output=True).stdout
fr = np.frombuffer(raw, np.uint8).reshape(-1, 480, 270)
lost = []
for k, f in enumerate(fr):
    t = k / 4
    body = (f > 180)
    cols = body.sum(axis=0)
    seen = cols[cols > 40].size  # столбцы, где видно тело
    need = 15 if t < 8 else 8
    if t > 0.6 and seen < need:
        lost.append(round(t, 2))
    if t < 8 and t > 0.6 and seen:  # боец не прилип к краю кадра
        xs_ = np.nonzero(cols > 40)[0]
        if xs_.min() <= 0 and xs_.max() >= 269:
            lost.append(("edge", t))
chk(len(lost) <= 2, ("потерян из кадра", lost))
# без оператора (рамка по центру) боец теряется — проверяем, что тест вообще что-то ловит
static = os.path.join(w, "static.mp4")
render.render_clip(src, static, 0, D, ass, "crop", w, pieces=[dict(q, cx=0.5) for q in pieces], src_w=W, src_h=H)
raw = subprocess.run(["ffmpeg", "-v", "error", "-i", static, "-vf", "fps=4,scale=270:480,format=gray", "-f", "rawvideo",
                      "-pix_fmt", "gray", "-"], capture_output=True).stdout
fs = np.frombuffer(raw, np.uint8).reshape(-1, 480, 270)
lost_static = sum(1 for k, f in enumerate(fs[:32]) if ((f > 180).sum(axis=0) > 40).sum() < 15)
chk(lost_static >= 8, lost_static)
print("оператор: потерь", len(lost), "| статичная рамка: потерь", lost_static)
# x_expr: края и склейка
e = tracking.x_expr([(0, 0.5), (1, 0.9), (1.0, 0.1)], 1000, 300)
chk(e.count("if(") == 3 and "-" not in e.split("\\,")[1][:2], e)
print("checks", ok, "errors", err)
sys.exit(1 if err else 0)
