"""Воркер TheReelSmart: обрабатывает видео из очереди, перемонтирует клипы после правок в редакторе,
публикует запланированные посты в Instagram, собирает их статистику и шлёт уведомления в Telegram.

Запуск: python worker.py  (отдельный сервис на Railway с тем же репозиторием и переменными)
"""

import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import traceback
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, update

import notify
import storage
from config import ADMIN_EMAILS, BASE_URL, KEEP_SOURCE_HOURS, MAX_SOURCE_MINUTES, WORK_DIR
from i18n import t
from models import Clip, InstagramAccount, Job, Post, Session, SocialAccount, User, Watch, init_db, utcnow
from pipeline import ai, analysis, director, instagram, render, source, social, tracking, transcribe, vision, youtube_watch

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("worker")

PROCESSING = ("downloading", "transcribing", "selecting", "rendering")
DEFAULT_OPTIONS = {"jumpcuts": False, "fillers": False, "zoom": False, "progress": False, "audio": False,
                   "music": False, "brand": False, "hook": "full", "teaser": False, "sfx": False, "emoji": False,
                   "color": False, "replay": False}


class UserError(Exception):
    """Ошибка, понятная пользователю (текст или ключ i18n)."""


def set_status(job_id, status, progress=None, **extra):
    with Session() as s:
        values = {"status": status, **extra}
        if progress is not None:
            values["progress"] = int(progress)
        s.execute(update(Job).where(Job.id == job_id).values(**values))
        s.commit()


def job_log(job_id, lang, key, **kw):
    """Шаг работы для ленты «Как монтируется» на странице задачи."""
    with Session() as s:
        job = s.get(Job, job_id)
        if job:
            job.log = (list(job.log or []) + [{"t": utcnow().strftime("%H:%M:%S"), "m": t(key, lang, **kw)}])[-60:]
            s.commit()


def charge_minutes(job_id, user_id, minutes) -> bool:
    """Атомарно списывает минуты. False — не хватает."""
    with Session() as s:
        res = s.execute(update(User).where(User.id == user_id, User.minutes_left >= minutes)
                        .values(minutes_left=User.minutes_left - minutes))
        if res.rowcount != 1:
            s.rollback()
            return False
        s.execute(update(Job).where(Job.id == job_id).values(minutes_charged=minutes))
        s.commit()
        return True


def refund(job_id):
    with Session() as s:
        job = s.get(Job, job_id)
        if job and job.minutes_charged > 0:
            s.execute(update(User).where(User.id == job.user_id)
                      .values(minutes_left=User.minutes_left + job.minutes_charged))
            job.minutes_charged = 0
            s.commit()


def claim_job():
    with Session() as s:
        job = s.scalars(select(Job).where(Job.status == "queued").order_by(Job.id).limit(1)
                        .with_for_update(skip_locked=True)).first()
        if not job:
            return None
        job.status, job.started_at, job.progress, job.error = "downloading", utcnow(), 2, ""
        s.commit()
        return job.id


# ===================== общий монтаж одного клипа =====================
PROMO_ENABLED = os.getenv("PROMO_ENABLED", "1") not in ("0", "false", "off")
PROMO_SITE = os.getenv("PROMO_SITE") or re.sub(r"^https?://(www\.)?", "", BASE_URL).split("/")[0]


class Ctx:
    """Всё, что нужно для монтажа клипов одной задачи."""

    def __init__(self, src, info, tr, job, user, work):
        self.src, self.info, self.tr, self.work = src, info, tr, work
        self.layout, self.aspect = job.layout or "blur", job.aspect or "9:16"
        self.style, self.sub_lang = job.caption_style or "karaoke", job.sub_lang
        self.opts = {**DEFAULT_OPTIONS, **(job.options or {})}
        brand = user.brand or {}
        self.brand_color = brand.get("color") or None
        self.handle = brand.get("handle") or ""
        self.logo = self._asset(brand.get("logo_key"), "logo")
        self.music = self._asset(brand.get("music_key"), "music")
        self._faces = {}
        # реклама TheReelSmart — только в клипах бесплатного тарифа (админам не ставим)
        is_free = PROMO_ENABLED and not user.plan_active and (user.email or "").lower() not in ADMIN_EMAILS
        self.promo = {"lang": user.lang or "uz", "site": PROMO_SITE} if is_free else None

    def _asset(self, key, name):
        if not key:
            return None
        path = os.path.join(self.work, name + os.path.splitext(key)[1])
        try:
            storage.get_file(key, path)
            return path
        except Exception as e:  # noqa: BLE001 — без логотипа/музыки клип всё равно соберём
            log.warning("brand asset %s: %s", key, e)
            return None


FILTERS = ("none", "vivid", "warm", "cool", "bw", "cinema")


def _num(v, lo, hi, default):
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return default


def plan_clip(tr, duration, c, base_opts, base_style):
    """План клипа без видео (для монтажа и для таймлайна в редакторе): куски, слова, тизер, эмодзи, звуки,
    ручные надписи и стикеры. c: {start, end, title, keywords, details, edits}."""
    edits = c.get("edits") or {}
    start = float(edits.get("start", c["start"]))
    end = float(edits.get("end", c["end"]))
    start, end = max(0.0, start), min(duration, end)
    if end - start < 3:
        raise UserError("Клип слишком короткий")
    o = {**base_opts, **(edits.get("options") or {})}
    style = edits.get("style") or base_style
    title = edits["title"] if "title" in edits else c.get("title", "")
    video = edits.get("video") or {}
    audio = edits.get("audio") or {}
    overlay = edits.get("overlay") or {}

    words = [dict(w) for w in tr["words"]]
    deleted = set()
    for k, v in (edits.get("words") or {}).items():
        try:
            i = int(k)
        except ValueError:
            continue
        if 0 <= i < len(words):
            if v.get("del"):
                deleted.add(i)
            if v.get("text"):
                words[i]["word"] = str(v["text"])[:60]

    details = c.get("details") or {}
    if "start" not in edits:  # клиент не двигал границы — режиссёр убирает «ну/вот» и дотягивает до точки
        start, end = director.tidy_bounds(words, start, end)
        end = min(duration, end)
    teaser = None
    if o.get("teaser") and not edits.get("no_teaser"):
        teaser = director.pick_teaser(words, start, end, details.get("teaser"))
    kws = {render._norm(x) for x in (c.get("keywords") or [])}
    emphasis = {i for i, w in enumerate(words) if start <= w["start"] < end and render._norm(w["word"]) in kws}
    # мало речи (спорт, экшен) — паузы не режем: «тишина» там и есть самое интересное
    action = analysis.speech_coverage(words, start, end) < 0.35 or bool(details.get("replay")) \
        or bool(details.get("action"))
    if action:  # экшен: без джамп-катов и без зума (зум срезает голову и ноги — хайкик уходит за кадр)
        o["jumpcuts"] = o["fillers"] = False
        o["zoom"] = False
        teaser = None
    zl = _num(video.get("zoom"), 100, 135, 112) / 100 - 1
    plan = dict(fillers=o["fillers"], deleted=deleted, zoom=o["zoom"] and zl > 0.005, segments=tr["segments"],
                emphasis=emphasis, teaser=teaser, zoom_level=zl)
    pieces, kept = render.plan_pieces(words, start, end, jumpcuts=o["jumpcuts"], **plan)
    main_len = sum(p["b"] - p["a"] for p in pieces if not p.get("teaser"))
    if o["jumpcuts"] and main_len < (end - start) * 0.4:  # джамп-каты съели слишком много — не режем паузы
        pieces, kept = render.plan_pieces(words, start, end, jumpcuts=False, **plan)
    replay_at = None
    rp = details.get("replay")
    if o.get("replay") and isinstance(rp, (int, float)) and start + 0.5 <= rp <= end - 0.2 \
            and not edits.get("no_replay"):
        pieces, kept, replay_at = render.add_replay(pieces, kept, float(rp),
                                                    zoom=1.0 if action else min(1.35, 1 + max(zl, 0.12) * 2))
    total = render.total_duration(pieces)
    emo = director.emoji_moments(kept, details.get("emojis")) if o.get("emoji") else []
    stickers = []
    for st in (overlay.get("stickers") or [])[:12]:
        em = str(st.get("emoji") or "").strip()[:8]
        a, b = _num(st.get("start"), 0, total, 0), _num(st.get("end"), 0, total, total)
        if em and b - a >= 0.2:
            stickers.append({"emoji": em, "start": a, "end": b, "x": _num(st.get("x"), 0, 100, 50),
                             "y": _num(st.get("y"), 0, 100, 30), "size": _num(st.get("size"), 6, 45, 16)})
    texts = []
    for tx in (overlay.get("texts") or [])[:10]:
        text = str(tx.get("text") or "").strip()[:140]
        a, b = _num(tx.get("start"), 0, total, 0), _num(tx.get("end"), 0, total, total)
        if text and b - a >= 0.2:
            texts.append({"text": text, "start": a, "end": b,
                          "pos": tx.get("pos") if tx.get("pos") in ("top", "middle", "bottom") else "middle",
                          "size": _num(tx.get("size"), 30, 160, 72),
                          "color": tx.get("color") if re.fullmatch(r"#[0-9A-Fa-f]{6}", str(tx.get("color") or ""))
                          else "#FFFFFF", "box": bool(tx.get("box"))})
    sfx_on = bool(audio["sfx_on"]) if "sfx_on" in audio else bool(o.get("sfx"))
    title_on = bool(title) and (o.get("hook") or "full") != "off"
    sfx = director.sfx_events(pieces, title_on, [e[0] for e in emo] + [s_["start"] for s_ in stickers]) \
        if sfx_on else []
    lg = overlay.get("logo") or {}
    return {"start": start, "end": end, "o": o, "style": style, "title": title, "pieces": pieces, "kept": kept,
            "total": total, "emoji": emo, "stickers": stickers, "texts": texts, "sfx": sfx, "teaser": teaser,
            "replay_at": replay_at, "action": action, "filter": video.get("filter") if video.get("filter") in FILTERS else ("vivid" if o.get("color") else "none"),
            "voice": _num(audio.get("voice"), 0, 200, 100) / 100,
            "music_on": bool(audio["music_on"]) if "music_on" in audio else bool(o.get("music")),
            "music_vol": _num(audio.get("music"), 0, 100, 22) / 100, "sfx_vol": _num(audio.get("sfx"), 0, 100, 45) / 100,
            "music_key": audio.get("music_key") or "",
            "logo_on": bool(lg["on"]) if "on" in lg else bool(o.get("brand")),
            "logo_pos": lg.get("pos") if lg.get("pos") in ("tl", "tr", "tc", "bl", "br") else "tr",
            "logo_size": _num(lg.get("size"), 6, 40, 16) / 100, "logo_opacity": _num(lg.get("opacity"), 20, 100, 88) / 100,
            "logo_key": lg.get("key") or "", "deleted": sorted(deleted)}


def _describe(ctx, c):
    """Короткое описание того, что режиссёр сделал с клипом (для ленты «Как монтируется»)."""
    try:
        pl = plan_clip(ctx.tr, ctx.info["duration"], c, ctx.opts, ctx.style)
    except Exception:  # noqa: BLE001
        return ""
    main = [p for p in pl["pieces"] if not p.get("teaser")]
    cuts = sum(1 for p in main if p.get("gap_before"))
    zooms = sum(1 for p in pl["pieces"] if p.get("zoom", 1) > 1)
    parts = []
    if pl["teaser"]:
        parts.append("🎬")
    if pl.get("replay_at") is not None:
        parts.append("🔁 slow-mo")
    if cuts:
        parts.append(f"✂ {cuts}")
    if zooms:
        parts.append(f"🔍 {zooms}")
    if pl["emoji"]:
        parts.append(" ".join(e[2] for e in pl["emoji"]))
    if pl["sfx"]:
        parts.append(f"🔊 {len(pl['sfx'])}")
    return " · ".join(parts)


def render_one(ctx: Ctx, c: dict, name: str):
    """c: {start, end, title, keywords, details, edits}. → (video_path, thumb_path, cover_path, start, end)."""
    pl = plan_clip(ctx.tr, ctx.info["duration"], c, ctx.opts, ctx.style)
    o, pieces, kept, total, style, title = pl["o"], pl["pieces"], pl["kept"], pl["total"], pl["style"], pl["title"]
    start, end = pl["start"], pl["end"]
    layout = ctx.layout
    render_layout = None
    src_w, src_h = ctx.info["width"], ctx.info["height"]
    out_w0, out_h0 = render.frame_size(ctx.aspect)
    if pl["action"] and layout in ("face", "crop") and src_w and src_h and src_w / src_h > out_w0 / out_h0 + 0.03:
        # экшен: «оператор» ведёт камеру за бойцами, чтобы удары не уходили за кадр
        track = tracking.track_action(ctx.src, start, end, src_w, src_h)
        share = (out_w0 / out_h0) / (src_w / src_h)
        pieces, found = tracking.assign(pieces, track, share)
        if found:
            layout, render_layout = "crop", "track"
    if layout == "face":
        faces = render.detect_faces(ctx.src, start, end, ctx.info["width"], ctx.info["height"])
        pieces, found = render.assign_framing(pieces, faces)
        if not found:
            layout = "blur"  # лиц нет (экран, слайды) — показываем кадр целиком

    translated = None
    if ctx.sub_lang in ("uz", "ru") and ctx.sub_lang != ctx.tr.get("language"):
        phrases = render.translated_phrases(kept, 0, total)
        try:
            texts = ai.translate_lines([p[2] for p in phrases], ctx.sub_lang)
            translated = [(p[0], p[1], txt) for p, txt in zip(phrases, texts)]
        except Exception as e:  # noqa: BLE001 — без перевода лучше, чем без клипа
            log.warning("translate failed: %s", e)

    logo = ctx._asset(pl["logo_key"], f"{name}_logo") if pl["logo_key"] else ctx.logo
    music = ctx._asset(pl["music_key"], f"{name}_music") if pl["music_key"] else ctx.music
    ass = render.build_ass(kept, 0, total, title, layout, ctx.info["width"], ctx.info["height"], translated,
                           style=style, brand_color=ctx.brand_color, keywords=c.get("keywords") or (),
                           aspect=ctx.aspect, hook=o.get("hook") or "full",
                           handle=ctx.handle if o["brand"] else "", words_in_clip_time=True, duration=total,
                           logo=bool(logo and pl["logo_on"]), extra_texts=pl["texts"])
    out = os.path.join(ctx.work, f"{name}.mp4")
    out_w, out_h = render.frame_size(ctx.aspect)
    emojis = []
    if pl["emoji"] and not translated:
        size = int(out_w * 0.13)
        x, y = render.emoji_pos(ctx.aspect, layout, ctx.info["width"], ctx.info["height"], style, size)
        for n, (ea, eb, em) in enumerate(pl["emoji"]):
            png = director.emoji_png(em, size, os.path.join(ctx.work, f"{name}_e{n}.png"))
            if png:
                emojis.append((ea, min(eb, total), png, x, y))
    for n, st in enumerate(pl["stickers"]):  # стикеры, которые клиент поставил руками
        size = int(out_w * st["size"] / 100)
        png = director.emoji_png(st["emoji"], size, os.path.join(ctx.work, f"{name}_s{n}.png"))
        if png:
            x = int(min(max(0, out_w * st["x"] / 100 - size / 2), out_w - size))
            y = int(min(max(0, out_h * st["y"] / 100 - size / 2), out_h - size))
            emojis.append((st["start"], st["end"], png, x, y))
    sfx = None
    if pl["sfx"]:
        sfx = director.sfx_track(pl["sfx"], total, os.path.join(ctx.work, f"{name}_sfx.wav"))
    render.render_clip(ctx.src, out, start, end, ass, render_layout or layout, ctx.work, pieces=pieces, aspect=ctx.aspect,
                       src_w=ctx.info["width"], src_h=ctx.info["height"], progress=o["progress"],
                       progress_color=(ctx.brand_color or "#FFE500"), audio=o["audio"],
                       music_path=music if pl["music_on"] else None,
                       logo_path=logo if pl["logo_on"] else None, color=pl["filter"], sfx_path=sfx, emojis=emojis,
                       logo_pos=pl["logo_pos"], logo_size=pl["logo_size"], logo_opacity=pl["logo_opacity"],
                       voice_vol=pl["voice"], music_vol=pl["music_vol"], sfx_vol=pl["sfx_vol"],
                       hdr=bool(ctx.info.get("hdr")), fps=60 if (ctx.info.get("fps") or 0) >= 49 else 30,
                       promo=ctx.promo)
    at = min(1.5, total / 3)
    thumb = render.thumbnail(out, os.path.join(ctx.work, f"{name}.jpg"), at=at)
    cover = render.cover(out, os.path.join(ctx.work, f"{name}_cover.jpg"), at=min(0.8, total / 4))
    return out, thumb, cover, start, end


VISION = os.getenv("VISION", "1") not in ("0", "false", "off")
ACTION_RE = re.compile(r"удар|драк|бой|боев|спарр|спорт|танц|трюк|гол\b|экшн|экшен|яркие момент|кик|бокс|мма|mma|"
                       r"тайск|карат|борьб|дзюдо|ufc|нокаут|zarba|jang|sport|raqs|kurash|boks|"
                       r"fight|punch|kick|box|spar|dance|goal|stunt|action|knock", re.I)
STORY_RE = re.compile(r"стори|сторис|stories|story|storis|istoriya", re.I)


def clip_lengths(length, prompt, duration, n):
    """Длина клипов: из настройки, «для сторис» — коротко, а короткое видео делим так, чтобы хватило на n клипов."""
    lo, hi = ai.LENGTHS.get(length, ai.LENGTHS["auto"])
    if length == "auto" and STORY_RE.search(prompt or ""):
        lo, hi = 8, 15  # сторис: короткие яркие куски
    fit = duration / max(n, 1)
    if fit < lo * 1.1:  # видео короткое — уменьшаем клипы, чтобы сделать столько, сколько просили
        lo = max(5, int(fit * 0.6))
        hi = max(lo + 3, int(fit * 0.95))
    return lo, hi


def _trim_source(src, a, b, work):
    out = os.path.join(work, "source_range.mp4")
    res = subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.2f}", "-i", src, "-t", f"{b - a:.2f}",
                          "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero", out],
                         capture_output=True, text=True, timeout=1800)
    if res.returncode != 0 or not os.path.exists(out):
        raise UserError("Не удалось вырезать выбранный фрагмент видео")
    os.replace(out, src)
    return src


def process_job(job_id):
    with Session() as s:
        job = s.get(Job, job_id)
        user = s.get(User, job.user_id)
        lang_ui = user.lang
        s.expunge(job)
        s.expunge(user)
    params = {c: getattr(job, c) for c in ("source_type", "source_url", "source_key", "prompt", "clips_wanted",
                                           "clip_length", "sub_lang", "layout", "minutes_charged", "user_id")}
    opts = job.options or {}
    work = tempfile.mkdtemp(prefix=f"job{job_id}_", dir=_workdir())
    try:
        # 1. Исходник
        src = os.path.join(work, "source.mp4")
        if params["source_type"] == "upload":
            storage.get_file(params["source_key"], src)
        elif params["source_type"] == "drive":
            source.download_drive(params["source_url"], src)
        elif params["source_type"] == "youtube":
            source.download_youtube(params["source_url"], src)
        elif params["source_type"] == "telegram":
            try:
                notify.download_file(params["source_url"], src)
            except Exception as e:  # noqa: BLE001
                raise UserError(f"Telegram: {str(e)[:150]}") from e
        info = source.probe(src)
        job_log(job_id, lang_ui, "lg_source", w=info["width"], h=info["height"], d=int(info["duration"]))
        trimmed = False
        ra, rb = float(opts.get("range_start") or 0), float(opts.get("range_end") or 0)
        if (ra > 0 or rb > 0) and info["duration"] > 0:
            rb = min(rb or info["duration"], info["duration"])
            if rb - ra >= 20:
                _trim_source(src, ra, rb, work)
                info = source.probe(src)
                trimmed = True
        duration = info["duration"]
        if duration < 20:
            raise UserError("Видео слишком короткое (меньше 20 секунд)")
        if duration > MAX_SOURCE_MINUTES * 60:
            raise UserError(f"Видео длиннее {MAX_SOURCE_MINUTES} минут")
        if not info["has_audio"]:
            raise UserError("В видео нет звука — нечего распознавать")
        minutes = math.ceil((rb - ra if trimmed else duration) / 60 - 0.001)
        if params["minutes_charged"] <= 0 and not charge_minutes(job_id, params["user_id"], minutes):
            raise UserError(t("err_no_minutes", lang_ui))
        set_status(job_id, "transcribing", 10, duration_sec=duration)

        # 2. Расшифровка (со словарём пользователя: имена, бренды, термины)
        vocab = (user.brand or {}).get("vocabulary") or ""
        kw = {"prompt": vocab} if vocab else {}
        tr = transcribe.transcribe(src, duration, work,
                                   on_progress=lambda p: set_status(job_id, "transcribing", 10 + 30 * p), **kw)
        tr["duration"] = duration  # видео без речи (спорт, танцы) тоже режем — по экшену
        job_log(job_id, lang_ui, "lg_speech", n=len(tr["words"]), lng=tr.get("language") or "—")
        tpath = os.path.join(work, "transcript.json")
        with open(tpath, "w", encoding="utf-8") as f:
            json.dump(tr, f, ensure_ascii=False)
        storage.put_file(tpath, f"jobs/{job_id}/transcript.json", "application/json")
        set_status(job_id, "selecting", 45, language=tr["language"])

        # 3. Выбор моментов
        n = params["clips_wanted"]
        lo, hi = clip_lengths(params["clip_length"], params["prompt"], duration, n)
        tl = analysis.energy_timeline(src, duration)
        coverage = analysis.speech_coverage(tr["words"], 0, duration)
        meta_lang = ai.meta_language(params["sub_lang"], params["prompt"], tr["language"], lang_ui, coverage)
        peaks = sum(1 for x in tl if x["score"] > 0.7)
        job_log(job_id, lang_ui, "lg_action", p=peaks, s=int(coverage * 100))
        action_mode = coverage < 0.35 or bool(ACTION_RE.search(params["prompt"] or ""))
        clips = []
        if action_mode and VISION:  # экшен: AI смотрит сами кадры — удары, серии, хайкики, броски
            try:
                events, hl = vision.find_events(src, duration, work, params["prompt"], tl, meta_lang)
                clips = vision.to_clips(hl, events, n, lo, hi, duration, meta_lang)
            except Exception as e:  # noqa: BLE001
                log.warning("vision failed: %s", e)
                events = []
            if events:
                job_log(job_id, lang_ui, "lg_vision", n=len(events), k=vision.summary(events))
            else:
                job_log(job_id, lang_ui, "lg_vision_none")
        if not clips:
            try:
                raw = ai.select_clips(tr["segments"], params["prompt"], n, params["clip_length"], duration, meta_lang,
                                      lohi=(lo, hi), timeline=analysis.timeline_text(tl), genre=opts.get("genre"),
                                      series=bool(opts.get("series")), learnings=audience_learnings(params["user_id"]))
            except Exception as e:  # noqa: BLE001 — AI подвёл: режем по речи/движению, а не роняем задачу
                log.warning("AI select failed, fallback: %s", e)
                raw = ai.fallback_clips(tr["segments"], n, params["clip_length"], duration) if coverage > 0.3 else []
            clips = render.normalize_clips(raw, tr["words"], tr["segments"], duration, lo, hi, n)
        if len(clips) < n and action_mode:  # экшен: AI нашёл меньше, чем просили, — добираем самыми «живыми» местами
            clips += analysis.fill_clips(tl, clips, n - len(clips), lo, hi, duration)
            clips.sort(key=lambda c: -c["score"])
        if action_mode:  # запоминаем: при перемонтаже в редакторе тоже ведём камеру за действием
            for c in clips:
                c["details"] = {**(c.get("details") or {}), "action": True}
                if not (c.get("title") or "").strip():
                    c["title"] = vision.default_title([], meta_lang)
        if opts.get("series") and len(clips) > 1:
            label_series(clips, meta_lang)
        if not clips:
            raise UserError("Не нашлось подходящих моментов. Попробуйте изменить запрос или длину клипов.")
        job_log(job_id, lang_ui, "lg_moments", n=len(clips), best=max(c["score"] for c in clips))

        # 4. Монтаж
        set_status(job_id, "rendering", 50)
        ctx = Ctx(src, info, tr, job, user, work)
        for i, c in enumerate(clips):
            out, thumb, cover, c["start"], c["end"] = render_one(ctx, c, f"clip_{i + 1}")
            out_dur = round(source.probe(out)["duration"], 2)
            job_log(job_id, lang_ui, "lg_clip", i=i + 1, n=len(clips), d=out_dur, title=(c.get("title") or "")[:60],
                    fx=_describe(ctx, c))
            vkey, tkey, ckey = (f"jobs/{job_id}/clip_{i + 1}.mp4", f"jobs/{job_id}/clip_{i + 1}.jpg",
                                f"jobs/{job_id}/clip_{i + 1}_cover.jpg")
            storage.put_file(out, vkey, "video/mp4")
            storage.put_file(thumb, tkey, "image/jpeg")
            storage.put_file(cover, ckey, "image/jpeg")
            with Session() as s:
                s.add(Clip(job_id=job_id, start=c["start"], end=c["end"], title=c["title"], caption=c["caption"],
                           hashtags=c["hashtags"], score=c["score"], video_key=vkey, thumb_key=tkey, cover_key=ckey,
                           details={**(c.get("details") or {}), "out_dur": out_dur},
                           keywords=c.get("keywords") or []))
                s.commit()
            set_status(job_id, "rendering", 50 + 50 * (i + 1) / len(clips))
            for p in (out, thumb, cover):
                os.remove(p)

        # 5. Исходник оставляем на KEEP_SOURCE_HOURS — для перемонтажа в редакторе
        keep_key = ""
        if KEEP_SOURCE_HOURS > 0:
            if params["source_type"] == "upload" and not trimmed:
                keep_key = params["source_key"]
            else:
                keep_key = f"sources/{job_id}.mp4"
                storage.put_file(src, keep_key, "video/mp4")
        if params["source_type"] == "upload" and keep_key != params["source_key"]:
            storage.delete(params["source_key"])  # исходник больше не нужен — не платим за хранение
        set_status(job_id, "done", 100, finished_at=utcnow(), source_store_key=keep_key)
        job_log(job_id, lang_ui, "lg_done", n=len(clips))
        log.info("job %s done: %s clips", job_id, len(clips))
        n_auto = auto_schedule(job_id) if opts.get("autopost") else 0
        _tell_user(params["user_id"], "tg_job_done", n=len(clips), url=f"{BASE_URL}/jobs/{job_id}")
        if opts.get("from_tg"):
            send_clips_to_tg(job_id)
        if n_auto:
            _tell_user(params["user_id"], "tg_autoposted", n=n_auto, url=f"{BASE_URL}/calendar")
    except Exception as e:
        known = (UserError, source.SourceError, transcribe.TranscribeError, ai.AIError, render.RenderError)
        msg = str(e) if isinstance(e, known) else "Внутренняя ошибка. Мы уже разбираемся."
        if msg.startswith("err_"):
            msg = t(msg, lang_ui)
        log.error("job %s failed: %s\n%s", job_id, e, traceback.format_exc())
        refund(job_id)
        set_status(job_id, "failed", 0, error=msg[:500], finished_at=utcnow())
        _tell_user(params["user_id"], "tg_job_failed", err=msg[:300], url=f"{BASE_URL}/jobs/{job_id}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ===================== перемонтаж после правок в редакторе =====================
def claim_rerender():
    with Session() as s:
        clip = s.scalars(select(Clip).where(Clip.render_status == "queued").order_by(Clip.id).limit(1)
                         .with_for_update(skip_locked=True)).first()
        if not clip:
            return None
        clip.render_status, clip.render_error = "rendering", ""
        s.commit()
        return clip.id


def rerender_clip(clip_id):
    with Session() as s:
        clip = s.get(Clip, clip_id)
        job = clip.job
        user = s.get(User, job.user_id)
        spec = {"start": clip.start, "end": clip.end, "title": clip.title, "keywords": clip.keywords,
                "details": dict(clip.details or {}),
                "edits": dict(clip.edits or {})}
        old = (clip.video_key, clip.thumb_key, clip.cover_key)
        version = (clip.version or 1) + 1
        for o in (job, user):
            s.expunge(o)
    work = tempfile.mkdtemp(prefix=f"clip{clip_id}_", dir=_workdir())
    try:
        if not job.source_store_key or not storage.exists(job.source_store_key):
            raise UserError("Исходное видео уже удалено — перемонтаж недоступен. Загрузите видео заново.")
        src = storage.get_file(job.source_store_key, os.path.join(work, "source.mp4"))
        tpath = storage.get_file(f"jobs/{job.id}/transcript.json", os.path.join(work, "transcript.json"))
        with open(tpath, encoding="utf-8") as f:
            tr = json.load(f)
        info = source.probe(src)
        ctx = Ctx(src, info, tr, job, user, work)
        out, thumb, cover, start, end = render_one(ctx, spec, f"c{clip_id}_v{version}")
        base = f"jobs/{job.id}/clip{clip_id}_v{version}"
        storage.put_file(out, base + ".mp4", "video/mp4")
        storage.put_file(thumb, base + ".jpg", "image/jpeg")
        storage.put_file(cover, base + "_cover.jpg", "image/jpeg")
        with Session() as s:
            clip = s.get(Clip, clip_id)
            clip.video_key, clip.thumb_key, clip.cover_key = base + ".mp4", base + ".jpg", base + "_cover.jpg"
            clip.start, clip.end, clip.version = round(start, 2), round(end, 2), version
            if "title" in spec["edits"]:
                clip.title = spec["edits"]["title"][:200]
            clip.render_status = "ready"
            clip.details = {**(clip.details or {}), "out_dur": round(source.probe(out)["duration"], 2)}
            s.commit()
        for key in old:
            storage.delete(key)
        log.info("clip %s re-rendered (v%s)", clip_id, version)
    except Exception as e:  # noqa: BLE001
        known = (UserError, source.SourceError, ai.AIError, render.RenderError)
        msg = str(e) if isinstance(e, known) else "Внутренняя ошибка. Мы уже разбираемся."
        log.error("clip %s re-render failed: %s\n%s", clip_id, e, traceback.format_exc())
        with Session() as s:
            s.execute(update(Clip).where(Clip.id == clip_id).values(render_status="failed", render_error=msg[:500]))
            s.commit()
    finally:
        shutil.rmtree(work, ignore_errors=True)


TZ = ZoneInfo("Asia/Tashkent")
UTC = ZoneInfo("UTC")


def next_slots(n, hhmm, every, after_utc=None, now_utc=None):
    """n времён публикации (UTC, naive): каждый `every`-й день в hhmm по Ташкенту,
    не раньше чем через 30 минут и не раньше дня после последнего запланированного поста."""
    try:
        hh, mm = (int(x) for x in (hhmm or "19:00").split(":"))
    except ValueError:
        hh, mm = 19, 0
    now = (now_utc or utcnow()).replace(tzinfo=UTC).astimezone(TZ)
    first = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if first < now + timedelta(minutes=30):
        first += timedelta(days=1)
    if after_utc:
        last = after_utc.replace(tzinfo=UTC).astimezone(TZ)
        nxt = (last + timedelta(days=every)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        first = max(first, nxt)
    return [(first + timedelta(days=every * i)).astimezone(UTC).replace(tzinfo=None) for i in range(n)]


def auto_schedule(job_id):
    """Автопубликация: готовые клипы сами встают в контент-план клиента (лучшие — первыми)."""
    with Session() as s:
        job = s.get(Job, job_id)
        user = s.get(User, job.user_id)
        cfg = (user.brand or {}).get("autopost") or {}
        platforms = (["instagram"] if user.instagram else []) + [
            a.platform for a in user.socials if cfg.get(a.platform, True)]
        if not platforms:
            return 0
        every = max(1, min(14, int(cfg.get("every") or 1)))
        min_score = int(cfg.get("min_score") or 0)
        last = s.scalars(select(Post.scheduled_at).where(Post.user_id == user.id, Post.status == "scheduled")
                         .order_by(Post.scheduled_at.desc()).limit(1)).first()
        busy = {p.clip_id for p in s.scalars(select(Post).where(Post.user_id == user.id)).all()}
        clips = [c for c in sorted(job.clips, key=lambda c: -c.score) if c.id not in busy and c.score >= min_score]
        for c, when in zip(clips, next_slots(len(clips), cfg.get("time"), every, last)):
            for p in platforms:  # один клип — во все подключённые площадки в одно время
                s.add(Post(user_id=user.id, clip_id=c.id, platform=p, caption=c.full_caption[:2200], scheduled_at=when))
        s.commit()
        return len(clips)


def cleanup_sources():
    """Удаляем исходники старше KEEP_SOURCE_HOURS (перемонтаж после этого недоступен)."""
    border = utcnow() - timedelta(hours=KEEP_SOURCE_HOURS)
    with Session() as s:
        jobs = s.scalars(select(Job).where(Job.source_store_key != "", Job.finished_at < border).limit(50)).all()
        for job in jobs:
            busy = any(c.render_status in ("queued", "rendering") for c in job.clips)
            if busy:
                continue
            storage.delete(job.source_store_key)
            job.source_store_key = ""
        s.commit()


def _workdir():
    os.makedirs(WORK_DIR, exist_ok=True)
    return WORK_DIR


def requeue_stale():
    """После перезапуска воркера задачи «в работе» возвращаются в очередь (минуты повторно не списываются)."""
    with Session() as s:
        n = s.execute(update(Job).where(Job.status.in_(PROCESSING)).values(status="queued", progress=0)).rowcount
        m = s.execute(update(Clip).where(Clip.render_status == "rendering").values(render_status="queued")).rowcount
        s.commit()
    if n or m:
        log.info("requeued %s stale jobs, %s clips", n, m)


def _tell_user(user_id, key, **kw):
    """Сообщение клиенту в Telegram, если он подключил бота в настройках."""
    if not notify.bot_enabled():
        return
    with Session() as s:
        u = s.get(User, user_id)
        if not u or not u.tg_chat_id:
            return
        chat, lang = u.tg_chat_id, u.lang
    notify.send_user(chat, t(key, lang, **kw))


def send_clips_to_tg(job_id, limit=5):
    """Клиент прислал видео боту — лучшие клипы присылаем обратно прямо в чат."""
    with Session() as s:
        job = s.get(Job, job_id)
        user = s.get(User, job.user_id)
        chat = user.tg_chat_id if user else ""
        clips = [(c.video_key, f"{c.title}\n\n{c.full_caption}".strip()) for c in job.clips[:limit]]
    if not chat or not notify.bot_enabled():
        return
    tmp = tempfile.mkdtemp(prefix=f"tg{job_id}_", dir=_workdir())
    try:
        for i, (key, cap) in enumerate(clips, 1):
            try:
                notify.send_video(chat, storage.get_file(key, os.path.join(tmp, f"{i}.mp4")), cap)
            except Exception as e:  # noqa: BLE001
                log.info("tg clip %s: %s", key, e)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ===== Публикации в Instagram =====
def process_posts():
    now = utcnow()
    with Session() as s:
        due = s.scalars(select(Post).where(Post.status == "scheduled", Post.scheduled_at <= now,
                                           Post.platform == "instagram")
                        .order_by(Post.scheduled_at).limit(5).with_for_update(skip_locked=True)).all()
        for post in due:
            acc = s.scalars(select(InstagramAccount).where(InstagramAccount.user_id == post.user_id)).first()
            post.attempts += 1
            if not acc:
                post.status, post.error = "failed", "Instagram не подключён"
                continue
            if post.clip.render_status in ("queued", "rendering"):
                post.attempts -= 1  # клип ещё перемонтируется — опубликуем новую версию чуть позже
                continue
            try:
                video_url = storage.url(post.clip.video_key, expires=24 * 3600)
                cover_url = storage.url(post.clip.cover_key, expires=24 * 3600) if post.clip.cover_key else None
                args = (acc.ig_user_id, acc.access_token, video_url, post.caption)
                post.container_id = (instagram.create_reel_container(*args, cover_url=cover_url) if cover_url
                                     else instagram.create_reel_container(*args))
                post.status = "processing"
            except instagram.IGError as e:
                post.status, post.error = "failed", str(e)[:500]
        s.commit()

        processing = s.scalars(select(Post).where(Post.status == "processing", Post.platform == "instagram").limit(20)
                               .with_for_update(skip_locked=True)).all()
        done = []
        for post in processing:
            acc = s.scalars(select(InstagramAccount).where(InstagramAccount.user_id == post.user_id)).first()
            try:
                code, detail = instagram.container_status(post.container_id, acc.access_token)
                if code == "FINISHED":
                    post.media_id, post.permalink = instagram.publish_container(acc.ig_user_id, post.container_id,
                                                                                acc.access_token)
                    post.status, post.published_at = "published", utcnow()
                    done.append((post.user_id, "tg_post_published", {"url": post.permalink or BASE_URL}))
                elif code in ("ERROR", "EXPIRED"):
                    post.status, post.error = "failed", f"Instagram: {detail or code}"[:500]
                    done.append((post.user_id, "tg_post_failed", {"err": post.error}))
            except instagram.IGError as e:
                post.attempts += 1
                if post.attempts >= 5:
                    post.status, post.error = "failed", str(e)[:500]
        s.commit()
    for uid, key, kw in done:
        _tell_user(uid, key, **kw)


PLATFORM_NAME = {"instagram": "Instagram", "youtube": "YouTube Shorts", "tiktok": "TikTok"}


def process_social_posts():
    """Публикации в YouTube Shorts и TikTok: качаем готовый клип из хранилища и загружаем на площадку."""
    now = utcnow()
    done = []
    with Session() as s:
        due = s.scalars(select(Post).where(Post.status == "scheduled", Post.scheduled_at <= now,
                                           Post.platform.in_(social.PLATFORMS))
                        .order_by(Post.scheduled_at).limit(3).with_for_update(skip_locked=True)).all()
        for post in due:
            acc = s.scalars(select(SocialAccount).where(SocialAccount.user_id == post.user_id,
                                                        SocialAccount.platform == post.platform)).first()
            if post.clip.render_status in ("queued", "rendering"):
                continue
            post.attempts += 1
            if not acc:
                post.status, post.error = "failed", f"{PLATFORM_NAME[post.platform]} не подключён"
                continue
            tmp = tempfile.mkdtemp(prefix=f"post{post.id}_", dir=_workdir())
            try:
                token = social.ensure_token(acc)
                path = storage.get_file(post.clip.video_key, os.path.join(tmp, "clip.mp4"))
                if post.platform == "youtube":
                    post.media_id, post.permalink = social.youtube_upload(token, path, post.clip.title, post.caption)
                    post.status, post.published_at = "published", utcnow()
                    done.append((post.user_id, "tg_post_published", {"url": post.permalink}))
                else:
                    post.container_id = social.tiktok_upload(token, path, post.clip.title, post.caption)
                    post.status = "processing"
            except (social.SocialError, OSError, Exception) as e:  # noqa: BLE001 — сеть/API: пробуем ещё пару раз
                log.warning("post %s (%s): %s", post.id, post.platform, e)
                if post.attempts >= 3 or isinstance(e, social.SocialError):
                    post.status, post.error = "failed", str(e)[:500]
                    done.append((post.user_id, "tg_post_failed", {"err": post.error}))
                else:
                    post.scheduled_at = utcnow() + timedelta(minutes=10)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            s.commit()

        waiting = s.scalars(select(Post).where(Post.status == "processing", Post.platform == "tiktok").limit(20)
                            .with_for_update(skip_locked=True)).all()
        for post in waiting:
            acc = s.scalars(select(SocialAccount).where(SocialAccount.user_id == post.user_id,
                                                        SocialAccount.platform == "tiktok")).first()
            try:
                code, detail = social.tiktok_status(social.ensure_token(acc), post.container_id)
            except (social.SocialError, AttributeError, Exception) as e:  # noqa: BLE001
                post.attempts += 1
                if post.attempts >= 8:
                    post.status, post.error = "failed", str(e)[:500]
                continue
            if code in ("PUBLISH_COMPLETE", "SEND_TO_USER_INBOX"):
                post.status, post.published_at = "published", utcnow()
                post.media_id = detail or post.media_id
                post.permalink = f"https://www.tiktok.com/video/{detail}" if detail else "https://www.tiktok.com/"
                done.append((post.user_id, "tg_post_published", {"url": post.permalink}))
            elif code == "FAILED":
                post.status, post.error = "failed", f"TikTok: {detail or code}"[:500]
                done.append((post.user_id, "tg_post_failed", {"err": post.error}))
        s.commit()
    for uid, key, kw in done:
        _tell_user(uid, key, **kw)


def refresh_insights():
    """Раз в несколько часов обновляем просмотры/охват/лайки опубликованных Reels."""
    border = utcnow() - timedelta(hours=3)
    since = utcnow() - timedelta(days=45)
    with Session() as s:
        posts = s.scalars(select(Post).where(Post.status == "published", Post.media_id != "",
                                             Post.created_at > since, Post.platform == "instagram")
                          .where((Post.insights_at.is_(None)) | (Post.insights_at < border)).limit(40)).all()
        for post in posts:
            acc = s.scalars(select(InstagramAccount).where(InstagramAccount.user_id == post.user_id)).first()
            post.insights_at = utcnow()
            if not acc:
                continue
            try:
                post.insights = instagram.media_insights(post.media_id, acc.access_token)
            except instagram.IGError as e:
                log.info("insights %s: %s", post.media_id, e)
        s.commit()
        # YouTube Shorts: просмотры/лайки/комментарии одним запросом на аккаунт
        yt = s.scalars(select(Post).where(Post.status == "published", Post.media_id != "", Post.created_at > since,
                                          Post.platform == "youtube")
                       .where((Post.insights_at.is_(None)) | (Post.insights_at < border)).limit(50)).all()
        by_user = {}
        for post in yt:
            by_user.setdefault(post.user_id, []).append(post)
        for uid, posts in by_user.items():
            acc = s.scalars(select(SocialAccount).where(SocialAccount.user_id == uid,
                                                        SocialAccount.platform == "youtube")).first()
            for post in posts:
                post.insights_at = utcnow()
            if not acc:
                continue
            try:
                stats = social.youtube_stats(social.ensure_token(acc), [p.media_id for p in posts])
            except Exception as e:  # noqa: BLE001
                log.info("yt stats: %s", e)
                continue
            for post in posts:
                if post.media_id in stats:
                    post.insights = stats[post.media_id]
        s.commit()


def refresh_tokens():
    soon = utcnow() + timedelta(days=10)
    with Session() as s:
        for acc in s.scalars(select(InstagramAccount).where(InstagramAccount.token_expires_at < soon)).all():
            try:
                acc.access_token, acc.token_expires_at = instagram.refresh_token(acc.access_token)
            except instagram.IGError as e:
                log.warning("token refresh failed for %s: %s", acc.username, e)
        s.commit()


SERIES_LABEL = {"ru": ("Часть {i}", "Продолжение — в части {j} 👉 в профиле"),
                "uz": ("{i}-qism", "Davomi — {j}-qismda 👉 profilda"),
                "en": ("Part {i}", "Part {j} is on my profile 👉")}


def audience_learnings(user_id, min_posts=4):
    """Что заходит аудитории клиента: заголовки лучших и худших опубликованных клипов по просмотрам."""
    with Session() as s:
        rows = s.execute(select(Clip.title, Clip.score, Post.insights, Post.platform).join(Post, Post.clip_id == Clip.id)
                         .where(Post.user_id == user_id, Post.status == "published")
                         .order_by(Post.id.desc()).limit(80)).all()
    seen, items = set(), []
    for title, score, ins, pf in rows:
        views = int((ins or {}).get("views") or (ins or {}).get("reach") or 0)
        if not title or not views or title in seen:
            continue
        seen.add(title)
        items.append((views, title, pf))
    if len(items) < min_posts:
        return ""
    items.sort(reverse=True)
    k = max(2, min(5, len(items) // 3))
    fmt = lambda xs: "\n".join(f"- «{t[:90]}» ({v} views, {pf})" for v, t, pf in xs)  # noqa: E731
    return f"Top clips:\n{fmt(items[:k])}\nWeakest clips:\n{fmt(items[-k:])}"


def label_series(clips, lang):
    """Серия: клипы по порядку видео, «Часть 1/2/3» в заголовке и призыв смотреть следующую часть."""
    clips.sort(key=lambda c: c["start"])
    part, nxt = SERIES_LABEL.get(lang, SERIES_LABEL["uz"])
    for i, c in enumerate(clips, 1):
        title = (c.get("title") or "").strip()
        c["title"] = f"{part.format(i=i)}: {title}"[:200] if title else part.format(i=i)
        if i < len(clips):
            c["caption"] = f"{(c.get('caption') or '').strip()}\n\n{nxt.format(j=i + 1)}".strip()
        c["details"] = {**(c.get("details") or {}), "series": i}


# ===== Автопилот YouTube =====
WATCH_OPTS = {"teaser": True, "replay": True, "sfx": True, "emoji": True, "color": True, "jumpcuts": True,
              "fillers": True, "zoom": True, "audio": True, "progress": False, "music": False, "hook": "full"}
WATCH_MAX_NEW = 2          # сколько новых видео одного канала ставим в работу за одну проверку
WATCH_MIN_AGE = 15 * 60    # даём YouTube обработать свежее видео (и пропускаем ещё не начавшиеся премьеры)


def job_from_watch(w, user, video):
    """Задача нарезки для нового видео канала — с настройками автопилота и бренд-кита клиента."""
    st, b = w.settings or {}, user.brand or {}
    opts = {**WATCH_OPTS, "brand": bool(b.get("logo_key") or b.get("handle")),
            "autopost": bool(st.get("autopost")) and user.can_publish, "watch_id": w.id,
            "genre": st.get("genre") if st.get("genre") in ai.GENRES else None}
    return Job(user_id=user.id, source_type="youtube", source_url=video["url"].replace("/shorts/", "/watch?v="),
               source_name=(video["title"] or "YouTube")[:255], prompt=(st.get("prompt") or "")[:2000],
               clips_wanted=int(st.get("clips_wanted") or 5), clip_length=st.get("clip_length") or "auto",
               sub_lang=st.get("sub_lang") or "orig", layout=b.get("layout") or "face",
               aspect=b.get("aspect") or "9:16", caption_style=st.get("caption_style") or b.get("style") or "karaoke",
               options=opts)


def check_watches():
    now = utcnow()
    with Session() as s:
        watches = s.scalars(select(Watch).where(Watch.active.is_(True)).order_by(Watch.checked_at.asc().nullsfirst())
                            .limit(300)).all()
        for w in watches:
            try:
                feed = youtube_watch.fetch_feed(w.channel_id)
                w.error = ""
            except youtube_watch.WatchError as e:
                w.checked_at, w.error = now, str(e)
                s.commit()
                continue
            seen = list(w.seen or [])
            first = w.checked_at is None and not seen
            w.checked_at = now
            if first:  # старые видео не трогаем — автопилот работает с новыми
                w.seen = [v["id"] for v in feed["videos"]][-60:]
                s.commit()
                continue
            fresh = [v for v in reversed(feed["videos"]) if v["id"] not in seen and not v["is_short"]
                     and (not v["published"] or v["published"] >= w.created_at - timedelta(hours=1))]
            ready = [v for v in fresh if not v["published"] or (now - v["published"]).total_seconds() >= WATCH_MIN_AGE]
            user = s.get(User, w.user_id)
            for v in ready[:WATCH_MAX_NEW]:
                seen.append(v["id"])
                if not user or user.is_blocked:
                    continue
                if user.minutes_left < 1:
                    _tell_user(user.id, "tg_watch_no_minutes", title=v["title"][:80], url=f"{BASE_URL}/pricing")
                    continue
                job = job_from_watch(w, user, v)
                s.add(job)
                s.flush()
                w.jobs_made = (w.jobs_made or 0) + 1
                log.info("watch %s: new video %s -> job %s", w.id, v["id"], job.id)
                _tell_user(user.id, "tg_watch_new", title=v["title"][:80], url=f"{BASE_URL}/jobs/{job.id}")
            # короткие ролики канала помечаем как просмотренные, чтобы не проверять их снова
            seen += [v["id"] for v in feed["videos"] if v["is_short"] and v["id"] not in seen]
            w.seen = list(dict.fromkeys(seen))[-60:]
            s.commit()


def main():
    init_db()
    requeue_stale()
    log.info("worker started")
    last = {"posts": 0.0, "tokens": 0.0, "insights": 0.0, "cleanup": 0.0, "watches": 0.0}
    every = {"posts": 20, "tokens": 6 * 3600, "insights": 1800, "cleanup": 3600,
             "watches": int(os.getenv("WATCH_EVERY_SEC", "900"))}
    tasks = {"posts": lambda: (process_posts(), process_social_posts()), "tokens": refresh_tokens, "insights": refresh_insights,
             "cleanup": cleanup_sources, "watches": check_watches}
    while True:
        try:
            for name, fn in tasks.items():
                if time.time() - last[name] > every[name]:
                    last[name] = time.time()
                    try:
                        fn()
                    except Exception:  # noqa: BLE001
                        log.exception("%s failed", name)
            clip_id = claim_rerender()  # правки клиента — быстрее, чем новые видео
            if clip_id:
                rerender_clip(clip_id)
                continue
            job_id = claim_job()
            if job_id:
                log.info("processing job %s", job_id)
                process_job(job_id)
            else:
                time.sleep(3)
        except Exception:
            log.exception("worker loop error")
            time.sleep(10)


if __name__ == "__main__":
    main()
