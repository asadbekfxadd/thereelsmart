"""TheReelSmart — сайт. Запуск: gunicorn app:app  (локально: python app.py)."""

import os
import re
import secrets
import uuid
from datetime import datetime
from functools import wraps
from zoneinfo import ZoneInfo

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request, send_file, session,
                   url_for)
from sqlalchemy import func, or_, select
from werkzeug.security import check_password_hash, generate_password_hash

import config
import notify
import payments
import storage
from i18n import t as _t
from models import Clip, InstagramAccount, Job, Order, Post, Session, User, init_db, stats, utcnow
from pipeline import instagram
from pipeline.source import drive_file_id, youtube_id

TZ = ZoneInfo("Asia/Tashkent")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
YOUTUBE_ENABLED = os.getenv("YOUTUBE_ENABLED", "0") == "1"

app = Flask(__name__)
app.secret_key = config.SECRET_KEY
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=config.BASE_URL.startswith("https"),
                  MAX_CONTENT_LENGTH=config.MAX_UPLOAD_MB * 1024 * 1024,
                  PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30)
app.register_blueprint(payments.bp)
init_db()
storage.ensure_cors(config.BASE_URL)
notify.setup_webhook()
RECEIPT_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".pdf"}


# ===================== общее =====================
@app.before_request
def load_user():
    g.db = Session()
    g.user = None
    uid = session.get("uid")
    if uid:
        g.user = g.db.get(User, uid)
        if g.user and g.user.is_blocked:
            session.clear()
            g.user = None
    g.lang = (g.user.lang if g.user else None) or session.get("lang") or _guess_lang()
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    webhook = request.path in ("/pay/payme", "/tg/webhook") or request.path.startswith("/pay/click/")
    if request.method == "POST" and not webhook:
        token = request.form.get("csrf") or request.headers.get("X-CSRF")
        if not token or not secrets.compare_digest(token, session["csrf"]):
            abort(400, "CSRF")


@app.teardown_request
def close_db(exc):
    db = g.pop("db", None)
    if db:
        db.close()


def _guess_lang():
    accept = request.headers.get("Accept-Language", "").lower()
    return "ru" if accept.startswith("ru") else "uz"


def t(key, **kw):
    return _t(key, g.get("lang", "uz"), **kw)


def local(dt, fmt="%d.%m.%Y %H:%M"):
    if not dt:
        return ""
    return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(TZ).strftime(fmt)


def money(n):
    return f"{int(n):,}".replace(",", " ")


@app.context_processor
def inject():
    return {"t": t, "user": g.get("user"), "lang": g.get("lang", "uz"), "csrf": session.get("csrf", ""),
            "plans": config.PLANS, "free_minutes": config.FREE_MINUTES, "money": money, "local": local,
            "brand": config.BRAND, "support": config.SUPPORT_TELEGRAM, "is_admin": is_admin(),
            "storage_url": storage.url, "youtube_enabled": YOUTUBE_ENABLED, "max_mb": config.MAX_UPLOAD_MB}


def is_admin():
    u = g.get("user")
    return bool(u and u.email.lower() in config.ADMIN_EMAILS)


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not g.user:
            return redirect(url_for("login", next=request.path))
        return f(*a, **kw)
    return wrapper


def admin_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not is_admin():
            abort(404)
        return f(*a, **kw)
    return wrapper


def own_job(job_id) -> Job:
    job = g.db.get(Job, job_id)
    if not job or (job.user_id != g.user.id and not is_admin()):
        abort(404)
    return job


def own_clip(clip_id) -> Clip:
    clip = g.db.get(Clip, clip_id)
    if not clip or (clip.job.user_id != g.user.id and not is_admin()):
        abort(404)
    return clip


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/lang/<code>")
def set_lang(code):
    if code in ("uz", "ru"):
        session["lang"] = code
        if g.user:
            g.user.lang = code
            g.db.commit()
    return redirect(request.referrer or url_for("index"))


# ===================== страницы =====================
@app.get("/")
def index():
    return render_template("index.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if g.user:
        return redirect(url_for("dashboard"))
    error = None
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        name = (request.form.get("name") or "").strip()[:120]
        if not EMAIL_RE.match(email):
            error = t("err_email")
        elif len(password) < 8:
            error = t("err_password_short")
        elif g.db.scalar(select(User).where(User.email == email)):
            error = t("err_exists")
        else:
            user = User(email=email, password_hash=generate_password_hash(password), name=name, lang=g.lang)
            g.db.add(user)
            g.db.commit()
            session.clear()
            session["uid"], session["lang"] = user.id, user.lang
            session.permanent = True
            flash(t("welcome_bonus", n=config.FREE_MINUTES), "ok")
            return redirect(url_for("new_job"))
    return render_template("auth.html", mode="register", error=error)


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("dashboard"))
    error = None
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        user = g.db.scalar(select(User).where(User.email == email))
        if user and not user.is_blocked and check_password_hash(user.password_hash, request.form.get("password") or ""):
            session.clear()
            session["uid"], session["lang"] = user.id, user.lang
            session.permanent = True
            nxt = request.args.get("next") or ""
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("dashboard"))
        error = t("err_login")
    return render_template("auth.html", mode="login", error=error)


@app.get("/logout")
def logout():
    lang = session.get("lang")
    session.clear()
    session["lang"] = lang
    return redirect(url_for("index"))


@app.get("/dashboard")
@login_required
def dashboard():
    jobs = g.db.scalars(select(Job).where(Job.user_id == g.user.id).order_by(Job.id.desc()).limit(100)).all()
    return render_template("dashboard.html", jobs=jobs)


@app.get("/new")
@login_required
def new_job():
    return render_template("new.html")


@app.post("/upload/sign")
@login_required
def upload_sign():
    """Шаг 1 загрузки: выдаём ключ и адрес, куда браузер зальёт файл (прямо в бакет, если он есть)."""
    name = re.sub(r"[^\w.\-]+", "_", (request.json or {}).get("name") or "video.mp4")[-80:]
    ctype = (request.json or {}).get("type") or "video/mp4"
    if not ctype.startswith("video/"):
        return jsonify({"error": "not a video"}), 400
    key = f"uploads/{g.user.id}/{uuid.uuid4().hex}_{name}"
    direct = storage.upload_url(key, ctype)
    return jsonify({"key": key, "url": direct or url_for("upload_direct", key=key), "direct": bool(direct),
                    "type": ctype})


@app.put("/upload/direct")
@login_required
def upload_direct():
    """Запасной путь без бакета: файл идёт через сайт (локальная разработка)."""
    key = request.args.get("key", "")
    if not key.startswith(f"uploads/{g.user.id}/"):
        abort(403)
    tmp = os.path.join(config.WORK_DIR, "incoming")
    os.makedirs(tmp, exist_ok=True)
    path = os.path.join(tmp, uuid.uuid4().hex)
    with open(path, "wb") as f:
        while True:
            chunk = request.stream.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
    storage.put_file(path, key, request.content_type or "video/mp4")
    os.remove(path)
    return jsonify({"ok": True})


@app.post("/jobs")
@login_required
def create_job():
    f = request.form
    src = f.get("source_type", "upload")
    job = Job(user_id=g.user.id, source_type=src, prompt=(f.get("prompt") or "")[:2000],
              clips_wanted=max(1, min(10, int(f.get("clips_wanted") or 5))),
              clip_length=f.get("clip_length") if f.get("clip_length") in ("auto", "short", "medium", "long") else "auto",
              sub_lang=f.get("sub_lang") if f.get("sub_lang") in ("orig", "uz", "ru") else "orig",
              layout=f.get("layout") if f.get("layout") in ("blur", "crop") else "blur")
    error = None
    if g.user.minutes_left < 1:
        error = t("err_no_minutes")
    elif src == "upload":
        key = f.get("source_key", "")
        if not key.startswith(f"uploads/{g.user.id}/") or not storage.exists(key):
            error = t("err_no_source")
        job.source_key, job.source_name = key, (f.get("source_name") or key.rsplit("/", 1)[-1])[:255]
    elif src == "drive":
        link = (f.get("drive_url") or "").strip()
        if not drive_file_id(link):
            error = t("err_drive_link")
        job.source_url, job.source_name = link, "Google Drive"
    elif src == "youtube" and YOUTUBE_ENABLED:
        link = (f.get("youtube_url") or "").strip()
        if not youtube_id(link):
            error = t("err_youtube_link")
        job.source_url, job.source_name = link, "YouTube"
    else:
        error = t("err_no_source")
    if error:
        if request.headers.get("Accept") == "application/json":
            return jsonify({"error": error}), 400
        flash(error, "error")
        return redirect(url_for("new_job"))
    g.db.add(job)
    g.db.commit()
    if request.headers.get("Accept") == "application/json":
        return jsonify({"redirect": url_for("job_page", job_id=job.id)})
    return redirect(url_for("job_page", job_id=job.id))


@app.get("/jobs/<int:job_id>")
@login_required
def job_page(job_id):
    job = own_job(job_id)
    posts = {p.clip_id: p for p in g.db.scalars(select(Post).where(Post.user_id == job.user_id)
                                                 .order_by(Post.id)).all()}
    return render_template("job.html", job=job, posts=posts, ig=g.user.instagram,
                           ig_ready=instagram.configured())


@app.get("/jobs/<int:job_id>/status")
@login_required
def job_status(job_id):
    job = own_job(job_id)
    return jsonify({"status": job.status, "progress": job.progress, "label": t(f"st_{job.status}"),
                    "clips": len(job.clips), "error": job.error})


@app.post("/jobs/<int:job_id>/delete")
@login_required
def delete_job(job_id):
    job = own_job(job_id)
    if job.status not in ("done", "failed"):
        abort(400)
    for c in job.clips:
        storage.delete(c.video_key)
        storage.delete(c.thumb_key)
        for p in c.posts:
            g.db.delete(p)
    g.db.delete(job)
    g.db.commit()
    return redirect(url_for("dashboard"))


@app.get("/clips/<int:clip_id>/download")
@login_required
def clip_download(clip_id):
    clip = own_clip(clip_id)
    name = re.sub(r"[^\w\-]+", "_", clip.title or f"clip_{clip.id}")[:60] or f"clip_{clip.id}"
    return redirect(storage.url(clip.video_key, expires=3600, download_name=f"{name}.mp4"))


@app.post("/clips/<int:clip_id>/caption")
@login_required
def clip_caption(clip_id):
    clip = own_clip(clip_id)
    clip.caption = (request.form.get("caption") or "")[:2000]
    tags = request.form.get("hashtags")
    if tags is not None:
        clip.hashtags = [x.lstrip("#") for x in re.split(r"[\s,]+", tags) if x.strip("#")][:15]
    g.db.commit()
    return jsonify({"ok": True})


@app.post("/clips/<int:clip_id>/publish")
@login_required
def clip_publish(clip_id):
    clip = own_clip(clip_id)
    if not g.user.instagram:
        flash(t("connect_ig_first"), "error")
        return redirect(url_for("settings"))
    when = utcnow()
    raw = request.form.get("scheduled_at")  # локальное время Ташкента из <input type=datetime-local>
    if raw:
        try:
            when = datetime.fromisoformat(raw).replace(tzinfo=TZ).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        except ValueError:
            pass
    caption = (request.form.get("caption") or clip.full_caption)[:2200]
    g.db.add(Post(user_id=g.user.id, clip_id=clip.id, caption=caption, scheduled_at=max(when, utcnow())))
    g.db.commit()
    flash(t("post_scheduled"), "ok")
    return redirect(url_for("job_page", job_id=clip.job_id) + f"#clip-{clip.id}")


# ===================== настройки и Instagram =====================
@app.get("/settings")
@login_required
def settings():
    return render_template("settings.html", ig=g.user.instagram, ig_ready=instagram.configured())


@app.get("/instagram/connect")
@login_required
def ig_connect():
    if not instagram.configured():
        flash(t("ig_not_configured"), "error")
        return redirect(url_for("settings"))
    session["ig_state"] = secrets.token_urlsafe(16)
    return redirect(instagram.auth_url(session["ig_state"]))


@app.get("/instagram/callback")
@login_required
def ig_callback():
    if request.args.get("state") != session.pop("ig_state", None) or not request.args.get("code"):
        flash(request.args.get("error_description") or "Instagram: доступ не выдан", "error")
        return redirect(url_for("settings"))
    try:
        data = instagram.exchange_code(request.args["code"].split("#")[0])
    except instagram.IGError as e:
        flash(str(e), "error")
        return redirect(url_for("settings"))
    acc = g.user.instagram or InstagramAccount(user_id=g.user.id)
    acc.ig_user_id, acc.username = data["ig_user_id"], data["username"]
    acc.access_token, acc.token_expires_at = data["access_token"], data["expires_at"]
    g.db.add(acc)
    g.db.commit()
    flash(t("ig_connected", u=acc.username), "ok")
    return redirect(url_for("settings"))


@app.post("/instagram/disconnect")
@login_required
def ig_disconnect():
    if g.user.instagram:
        g.db.delete(g.user.instagram)
        g.db.commit()
    return redirect(url_for("settings"))


# ===================== оплата =====================
@app.get("/pricing")
def pricing():
    return render_template("pricing.html", payme=payments.payme_enabled(), click=payments.click_enabled(),
                           card=payments.card_enabled())


@app.post("/pay/start/<plan>/<provider>")
@login_required
def pay_start(plan, provider):
    if plan not in config.PLANS or provider not in ("payme", "click", "card"):
        abort(404)
    if provider == "card":
        if not payments.card_enabled():
            abort(404)
        order = Order(user_id=g.user.id, plan=plan, amount=config.PLANS[plan]["price"], provider="card")
        g.db.add(order)
        g.db.commit()
        return redirect(url_for("pay_card", order_id=order.id))
    if (provider == "payme" and not payments.payme_enabled()) or (provider == "click" and not payments.click_enabled()):
        flash(t("pay_unavailable"), "error")
        return redirect(url_for("pricing"))
    order = Order(user_id=g.user.id, plan=plan, amount=config.PLANS[plan]["price"], provider=provider)
    g.db.add(order)
    g.db.commit()
    back = f"{config.BASE_URL}{url_for('pay_return', order_id=order.id)}"
    return redirect(payments.payme_url(order, back) if provider == "payme" else payments.click_url(order, back))


def my_order(order_id) -> Order:
    order = g.db.get(Order, order_id)
    if not order or order.user_id != g.user.id:
        abort(404)
    return order


@app.get("/pay/card/<int:order_id>")
@login_required
def pay_card(order_id):
    order = my_order(order_id)
    if order.provider != "card":
        abort(404)
    if order.status != "pending":
        return redirect(url_for("pay_return", order_id=order.id))
    return render_template("pay_card.html", order=order, card_number=config.CARD_NUMBER,
                           card_holder=config.CARD_HOLDER, card_bank=config.CARD_BANK)


@app.post("/pay/card/<int:order_id>/receipt")
@login_required
def pay_card_receipt(order_id):
    order = my_order(order_id)
    if order.provider != "card" or order.status != "pending":
        return redirect(url_for("pay_return", order_id=order.id))
    f = request.files.get("receipt")
    ext = os.path.splitext((f.filename if f else "") or "")[1].lower()
    if not f or ext not in RECEIPT_EXT:
        flash(t("receipt_bad"), "error")
        return redirect(url_for("pay_card", order_id=order.id))
    tmp = os.path.join(config.WORK_DIR, "receipts")
    os.makedirs(tmp, exist_ok=True)
    path = os.path.join(tmp, f"{order.id}_{uuid.uuid4().hex}{ext}")
    f.save(path)
    if os.path.getsize(path) > 10 * 1024 * 1024:
        os.remove(path)
        flash(t("receipt_bad"), "error")
        return redirect(url_for("pay_card", order_id=order.id))
    key = f"receipts/{g.user.id}/{os.path.basename(path)}"
    storage.put_file(path, key)
    order.status, order.provider_tx_id, order.state, order.create_time = "review", key, 1, payments.now_ms()
    g.db.commit()
    notify.send_receipt(order, g.user.email, path, f"receipt_{order.id}{ext}", ext in (".jpg", ".jpeg", ".png", ".webp"))
    os.remove(path)
    return redirect(url_for("pay_return", order_id=order.id))


@app.post("/tg/webhook")
def tg_webhook():
    """Нажатие «Подтвердить» / «Отклонить» под чеком в Telegram."""
    if not notify.enabled() or not secrets.compare_digest(
            request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), notify.webhook_secret()):
        abort(403)
    cq = (request.get_json(silent=True) or {}).get("callback_query")
    if not cq:
        return "ok"
    if str(cq.get("from", {}).get("id")) not in config.ADMIN_TG_CHAT_IDS:
        notify.answer_callback(cq["id"], "Нет доступа")
        return "ok"
    action, _, oid = (cq.get("data") or "").partition(":")
    if action not in ("approve", "reject") or not oid.isdigit():
        return "ok"
    status = payments.decide_card(g.db, int(oid), action == "approve")
    verdict = {"paid": "✅ Подтверждено, минуты начислены", "cancelled": "❌ Отклонено"}.get(status, "Заказ не найден")
    notify.answer_callback(cq["id"], verdict)
    msg = cq.get("message") or {}
    if msg:
        notify.mark_message(msg["chat"]["id"], msg["message_id"], msg.get("caption", ""), verdict)
    return "ok"


@app.get("/pay/return/<int:order_id>")
@login_required
def pay_return(order_id):
    order = g.db.get(Order, order_id)
    if not order or order.user_id != g.user.id:
        abort(404)
    return render_template("pay_return.html", order=order)


@app.get("/pay/status/<int:order_id>")
@login_required
def pay_status(order_id):
    order = g.db.get(Order, order_id)
    if not order or order.user_id != g.user.id:
        abort(404)
    return jsonify({"status": order.status})


# ===================== файлы (только без бакета) =====================
@app.get("/files/<path:key>")
def local_file(key):
    if storage.USE_S3 or not storage.verify_local(key, request.args.get("exp", "0"), request.args.get("sig", "")):
        abort(404)
    path = storage._local_path(key)
    if not os.path.exists(path):
        abort(404)
    dl = request.args.get("dl")
    return send_file(path, as_attachment=bool(dl), download_name=dl or None, conditional=True)


# ===================== админка =====================
@app.get("/admin")
@login_required
@admin_required
def admin():
    q = (request.args.get("q") or "").strip().lower()
    users_q = select(User).order_by(User.id.desc()).limit(50)
    if q:
        users_q = select(User).where(or_(User.email.contains(q), User.name.ilike(f"%{q}%"))).limit(50)
    users = g.db.scalars(users_q).all()
    jobs = g.db.scalars(select(Job).order_by(Job.id.desc()).limit(30)).all()
    orders = g.db.scalars(select(Order).where(Order.status != "pending").order_by(Order.id.desc()).limit(30)).all()
    review = g.db.scalars(select(Order).where(Order.status == "review").order_by(Order.id)).all()
    queue = g.db.scalar(select(func.count(Job.id)).where(Job.status == "queued"))
    integrations = {
        "PostgreSQL": config.DATABASE_URL.startswith("postgresql"),
        "Хранилище (бакет)": storage.USE_S3,
        "Распознавание речи (Groq/OpenAI)": bool(config.TRANSCRIBE_API_KEY),
        "Claude": bool(config.ANTHROPIC_API_KEY),
        "Payme": payments.payme_enabled(),
        "Click": payments.click_enabled(),
        "Instagram": instagram.configured(),
    }
    integrations["Оплата на карту"] = payments.card_enabled()
    integrations["Telegram-уведомления"] = notify.enabled()
    return render_template("admin.html", s=stats(g.db), users=users, jobs=jobs, orders=orders, queue=queue, q=q,
                           integrations=integrations, review=review)


@app.post("/admin/orders/<int:order_id>")
@login_required
@admin_required
def admin_order(order_id):
    payments.decide_card(g.db, order_id, request.form.get("action") == "approve")
    return redirect(url_for("admin"))


@app.get("/admin/receipt/<int:order_id>")
@login_required
@admin_required
def admin_receipt(order_id):
    order = g.db.get(Order, order_id) or abort(404)
    if order.provider != "card" or not order.provider_tx_id:
        abort(404)
    return redirect(storage.url(order.provider_tx_id, expires=600))


@app.post("/admin/users/<int:user_id>")
@login_required
@admin_required
def admin_user(user_id):
    user = g.db.get(User, user_id) or abort(404)
    action = request.form.get("action")
    if action == "minutes":
        user.minutes_left = max(0.0, user.minutes_left + float(request.form.get("minutes") or 0))
    elif action == "plan" and request.form.get("plan") in config.PLANS:
        order = Order(user_id=user.id, plan=request.form["plan"], amount=config.PLANS[request.form["plan"]]["price"],
                      provider="manual")
        g.db.add(order)
        g.db.flush()
        payments.mark_paid(g.db, order)
    elif action == "block":
        user.is_blocked = not user.is_blocked
    g.db.commit()
    return redirect(url_for("admin", q=user.email))


@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", code=404), 404


@app.errorhandler(413)
def too_large(e):
    return jsonify({"error": f"max {config.MAX_UPLOAD_MB} MB"}), 413


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)), debug=os.getenv("FLASK_DEBUG") == "1")
