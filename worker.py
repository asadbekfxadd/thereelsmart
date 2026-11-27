"""Воркер TheReelSmart: обрабатывает видео из очереди и публикует запланированные посты в Instagram.

Запуск: python worker.py  (отдельный сервис на Railway с тем же репозиторием и переменными)
"""

import json
import logging
import math
import os
import shutil
import tempfile
import time
import traceback
from datetime import timedelta

from sqlalchemy import select, update

import storage
from config import MAX_SOURCE_MINUTES, WORK_DIR
from i18n import t
from models import Clip, InstagramAccount, Job, Post, Session, User, init_db, utcnow
from pipeline import ai, instagram, render, source, transcribe

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("worker")

PROCESSING = ("downloading", "transcribing", "selecting", "rendering")


class UserError(Exception):
    """Ошибка, понятная пользователю (текст или ключ i18n)."""


def set_status(job_id, status, progress=None, **extra):
    with Session() as s:
        values = {"status": status, **extra}
        if progress is not None:
            values["progress"] = int(progress)
        s.execute(update(Job).where(Job.id == job_id).values(**values))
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


def process_job(job_id):
    with Session() as s:
        job = s.get(Job, job_id)
        user = s.get(User, job.user_id)
        lang_ui = user.lang
        params = {c: getattr(job, c) for c in ("source_type", "source_url", "source_key", "prompt", "clips_wanted",
                                               "clip_length", "sub_lang", "layout", "minutes_charged", "user_id")}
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
        info = source.probe(src)
        duration = info["duration"]
        if duration < 20:
            raise UserError("Видео слишком короткое (меньше 20 секунд)")
        if duration > MAX_SOURCE_MINUTES * 60:
            raise UserError(f"Видео длиннее {MAX_SOURCE_MINUTES} минут")
        if not info["has_audio"]:
            raise UserError("В видео нет звука — нечего распознавать")
        minutes = math.ceil(duration / 60)
        if params["minutes_charged"] <= 0 and not charge_minutes(job_id, params["user_id"], minutes):
            raise UserError(t("err_no_minutes", lang_ui))
        set_status(job_id, "transcribing", 10, duration_sec=duration)

        # 2. Расшифровка
        tr = transcribe.transcribe(src, duration, work,
                                   on_progress=lambda p: set_status(job_id, "transcribing", 10 + 30 * p))
        if not tr["words"]:
            raise UserError("Не удалось распознать речь в видео")
        storage_key = f"jobs/{job_id}/transcript.json"
        tpath = os.path.join(work, "transcript.json")
        with open(tpath, "w", encoding="utf-8") as f:
            json.dump(tr, f, ensure_ascii=False)
        storage.put_file(tpath, storage_key, "application/json")
        set_status(job_id, "selecting", 45, language=tr["language"])

        # 3. Выбор моментов
        lo, hi = ai.LENGTHS.get(params["clip_length"], ai.LENGTHS["auto"])
        meta_lang = params["sub_lang"] if params["sub_lang"] in ("uz", "ru") else tr["language"]
        try:
            raw = ai.select_clips(tr["segments"], params["prompt"], params["clips_wanted"], params["clip_length"],
                                  duration, meta_lang)
        except ai.AIError as e:
            log.warning("AI select failed, fallback: %s", e)
            raw = ai.fallback_clips(tr["segments"], params["clips_wanted"], params["clip_length"], duration)
        clips = render.normalize_clips(raw, tr["words"], tr["segments"], duration, lo, hi, params["clips_wanted"])
        if not clips:
            raise UserError("Не нашлось подходящих моментов. Попробуйте изменить запрос или длину клипов.")

        # 4. Монтаж
        need_translation = params["sub_lang"] in ("uz", "ru") and params["sub_lang"] != tr["language"]
        set_status(job_id, "rendering", 50)
        for i, c in enumerate(clips):
            translated = None
            if need_translation:
                phrases = render.translated_phrases(tr["words"], c["start"], c["end"])
                texts = ai.translate_lines([p[2] for p in phrases], params["sub_lang"])
                translated = [(p[0], p[1], txt) for p, txt in zip(phrases, texts)]
            ass = render.build_ass(tr["words"], c["start"], c["end"], c["title"], params["layout"],
                                   info["width"], info["height"], translated)
            out = os.path.join(work, f"clip_{i + 1}.mp4")
            render.render_clip(src, out, c["start"], c["end"], ass, params["layout"], work)
            thumb = render.thumbnail(out, os.path.join(work, f"clip_{i + 1}.jpg"), at=min(1.5, (c["end"] - c["start"]) / 3))
            vkey = f"jobs/{job_id}/clip_{i + 1}.mp4"
            tkey = f"jobs/{job_id}/clip_{i + 1}.jpg"
            storage.put_file(out, vkey, "video/mp4")
            storage.put_file(thumb, tkey, "image/jpeg")
            with Session() as s:
                s.add(Clip(job_id=job_id, start=c["start"], end=c["end"], title=c["title"], caption=c["caption"],
                           hashtags=c["hashtags"], score=c["score"], video_key=vkey, thumb_key=tkey))
                s.commit()
            set_status(job_id, "rendering", 50 + 50 * (i + 1) / len(clips))
            os.remove(out)

        set_status(job_id, "done", 100, finished_at=utcnow())
        if params["source_type"] == "upload":
            storage.delete(params["source_key"])  # исходник больше не нужен — не платим за хранение
        log.info("job %s done: %s clips", job_id, len(clips))
    except Exception as e:
        known = (UserError, source.SourceError, transcribe.TranscribeError, ai.AIError, render.RenderError)
        msg = str(e) if isinstance(e, known) else "Внутренняя ошибка. Мы уже разбираемся."
        if msg.startswith("err_"):
            msg = t(msg, lang_ui)
        log.error("job %s failed: %s\n%s", job_id, e, traceback.format_exc())
        refund(job_id)
        set_status(job_id, "failed", 0, error=msg[:500], finished_at=utcnow())
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _workdir():
    os.makedirs(WORK_DIR, exist_ok=True)
    return WORK_DIR


def requeue_stale():
    """После перезапуска воркера задачи «в работе» возвращаются в очередь (минуты повторно не списываются)."""
    with Session() as s:
        n = s.execute(update(Job).where(Job.status.in_(PROCESSING)).values(status="queued", progress=0)).rowcount
        s.commit()
    if n:
        log.info("requeued %s stale jobs", n)


# ===== Публикации в Instagram =====
def process_posts():
    now = utcnow()
    with Session() as s:
        due = s.scalars(select(Post).where(Post.status == "scheduled", Post.scheduled_at <= now)
                        .order_by(Post.scheduled_at).limit(5).with_for_update(skip_locked=True)).all()
        for post in due:
            acc = s.scalars(select(InstagramAccount).where(InstagramAccount.user_id == post.user_id)).first()
            post.attempts += 1
            if not acc:
                post.status, post.error = "failed", "Instagram не подключён"
                continue
            try:
                video_url = storage.url(post.clip.video_key, expires=24 * 3600)
                post.container_id = instagram.create_reel_container(acc.ig_user_id, acc.access_token, video_url,
                                                                    post.caption)
                post.status = "processing"
            except instagram.IGError as e:
                post.status, post.error = "failed", str(e)[:500]
        s.commit()

        processing = s.scalars(select(Post).where(Post.status == "processing").limit(20)
                               .with_for_update(skip_locked=True)).all()
        for post in processing:
            acc = s.scalars(select(InstagramAccount).where(InstagramAccount.user_id == post.user_id)).first()
            try:
                code, detail = instagram.container_status(post.container_id, acc.access_token)
                if code == "FINISHED":
                    post.media_id, post.permalink = instagram.publish_container(acc.ig_user_id, post.container_id,
                                                                                acc.access_token)
                    post.status = "published"
                elif code in ("ERROR", "EXPIRED"):
                    post.status, post.error = "failed", f"Instagram: {detail or code}"[:500]
            except instagram.IGError as e:
                post.attempts += 1
                if post.attempts >= 5:
                    post.status, post.error = "failed", str(e)[:500]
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


def main():
    init_db()
    requeue_stale()
    log.info("worker started")
    last_posts = last_tokens = 0.0
    while True:
        try:
            if time.time() - last_posts > 20:
                process_posts()
                last_posts = time.time()
            if time.time() - last_tokens > 6 * 3600:
                refresh_tokens()
                last_tokens = time.time()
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
