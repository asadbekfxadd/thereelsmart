"""База данных TheReelSmart (SQLAlchemy 2.0). Таблицы создаются автоматически при старте."""

from datetime import datetime, timedelta, timezone

import logging
import secrets

from sqlalchemy import (JSON, BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, create_engine,
                        func, inspect, select, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from config import DATABASE_URL, FREE_MINUTES

engine = create_engine(DATABASE_URL, pool_pre_ping=True, future=True)
Session = sessionmaker(engine, expire_on_commit=False)


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(120), default="")
    lang: Mapped[str] = mapped_column(String(2), default="uz")
    minutes_left: Mapped[float] = mapped_column(Float, default=float(FREE_MINUTES))
    plan: Mapped[str] = mapped_column(String(20), default="free")
    plan_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    # Бренд-кит: {handle, color, style, logo_key, logo_pos, music_key, vocabulary, aspect, layout}
    brand: Mapped[dict] = mapped_column(JSON, default=dict)
    tg_chat_id: Mapped[str] = mapped_column(String(32), default="")
    tg_link_token: Mapped[str] = mapped_column(String(32), default="")
    ref_code: Mapped[str] = mapped_column(String(16), default="", index=True)
    referred_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ref_rewarded: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    jobs: Mapped[list["Job"]] = relationship(back_populates="user", order_by="Job.id.desc()")
    instagram: Mapped["InstagramAccount | None"] = relationship(back_populates="user", uselist=False)
    socials: Mapped[list["SocialAccount"]] = relationship(order_by="SocialAccount.id")

    def social(self, platform):
        return next((a for a in self.socials if a.platform == platform), None)

    @property
    def can_publish(self) -> bool:
        """Подключена хоть одна площадка для автопубликации."""
        return self.instagram is not None or bool(self.socials)

    @property
    def plan_active(self) -> bool:
        return bool(self.plan_until and self.plan_until > utcnow())

    def b(self, key, default=None):
        return (self.brand or {}).get(key) or default


class Job(Base):
    """Одна задача: исходное видео + пожелания → набор клипов."""
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    source_type: Mapped[str] = mapped_column(String(20))          # upload | drive | youtube
    source_url: Mapped[str] = mapped_column(Text, default="")     # ссылка Drive/YouTube
    source_key: Mapped[str] = mapped_column(Text, default="")     # ключ файла в хранилище
    source_name: Mapped[str] = mapped_column(String(255), default="")
    prompt: Mapped[str] = mapped_column(Text, default="")
    clips_wanted: Mapped[int] = mapped_column(Integer, default=5)
    clip_length: Mapped[str] = mapped_column(String(10), default="auto")  # auto | short(15-30) | medium(30-60) | long(60-90)
    sub_lang: Mapped[str] = mapped_column(String(10), default="orig")      # orig | uz | ru
    layout: Mapped[str] = mapped_column(String(10), default="blur")        # blur | crop | face
    aspect: Mapped[str] = mapped_column(String(6), default="9:16")          # 9:16 | 4:5 | 1:1 | 16:9
    caption_style: Mapped[str] = mapped_column(String(20), default="karaoke")
    # Доп. обработка: {jumpcuts, fillers, zoom, progress, audio, music, brand, hook, range_start, range_end}
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    source_store_key: Mapped[str] = mapped_column(Text, default="")  # исходник для перемонтажа (хранится N часов)
    log: Mapped[list] = mapped_column(JSON, default=list)  # «как монтируется»: шаги работы для клиента
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    # queued → downloading → transcribing → selecting → rendering → done | failed
    progress: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    duration_sec: Mapped[float] = mapped_column(Float, default=0)
    minutes_charged: Mapped[float] = mapped_column(Float, default=0)
    language: Mapped[str] = mapped_column(String(10), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped[User] = relationship(back_populates="jobs")
    clips: Mapped[list["Clip"]] = relationship(back_populates="job", order_by="Clip.score.desc()",
                                               cascade="all, delete-orphan")


class Clip(Base):
    __tablename__ = "clips"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"), index=True)
    start: Mapped[float] = mapped_column(Float)
    end: Mapped[float] = mapped_column(Float)
    title: Mapped[str] = mapped_column(String(200), default="")
    caption: Mapped[str] = mapped_column(Text, default="")
    hashtags: Mapped[list] = mapped_column(JSON, default=list)
    score: Mapped[int] = mapped_column(Integer, default=0)
    video_key: Mapped[str] = mapped_column(Text, default="")
    thumb_key: Mapped[str] = mapped_column(Text, default="")
    cover_key: Mapped[str] = mapped_column(Text, default="")
    # {hook, flow, value, trend, reason} — разбор виральности от AI
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    keywords: Mapped[list] = mapped_column(JSON, default=list)
    # Правки из редактора: {start, end, title, style, words: {"idx": {"text", "del"}}, options: {...}}
    edits: Mapped[dict] = mapped_column(JSON, default=dict)
    render_status: Mapped[str] = mapped_column(String(12), default="ready", index=True)  # ready|queued|rendering|failed
    render_error: Mapped[str] = mapped_column(Text, default="")
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    job: Mapped[Job] = relationship(back_populates="clips")
    posts: Mapped[list["Post"]] = relationship(back_populates="clip")

    @property
    def duration(self):
        """Длина готового ролика (после вырезанных пауз и тизера), иначе — длина фрагмента."""
        d = (self.details or {}).get("out_dur")
        return round(float(d), 1) if d else round(self.end - self.start, 1)

    @property
    def full_caption(self):
        tags = " ".join("#" + h.lstrip("#") for h in (self.hashtags or []))
        return f"{self.caption}\n\n{tags}".strip()


class InstagramAccount(Base):
    __tablename__ = "instagram_accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)
    ig_user_id: Mapped[str] = mapped_column(String(64))
    username: Mapped[str] = mapped_column(String(120), default="")
    access_token: Mapped[str] = mapped_column(Text)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    user: Mapped[User] = relationship(back_populates="instagram")


class SocialAccount(Base):
    """YouTube / TikTok аккаунт клиента для автопубликации (Instagram — в InstagramAccount)."""
    __tablename__ = "social_accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    platform: Mapped[str] = mapped_column(String(12))             # youtube | tiktok
    account_id: Mapped[str] = mapped_column(String(128), default="")
    username: Mapped[str] = mapped_column(String(200), default="")
    access_token: Mapped[str] = mapped_column(Text, default="")
    refresh_token: Mapped[str] = mapped_column(Text, default="")
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Watch(Base):
    """Автопилот: слежение за YouTube-каналом — каждое новое видео само нарезается (и планируется в Instagram)."""
    __tablename__ = "watches"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    url: Mapped[str] = mapped_column(Text, default="")
    channel_id: Mapped[str] = mapped_column(String(32), default="", index=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    settings: Mapped[dict] = mapped_column(JSON, default=dict)   # prompt, clips_wanted, clip_length, sub_lang, ...
    seen: Mapped[list] = mapped_column(JSON, default=list)       # id видео, которые уже видели (последние 60)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    jobs_made: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Post(Base):
    """Публикация клипа в Instagram (сразу или по расписанию)."""
    __tablename__ = "posts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    clip_id: Mapped[int] = mapped_column(ForeignKey("clips.id"))
    platform: Mapped[str] = mapped_column(String(12), default="instagram", index=True)  # instagram | youtube | tiktok
    caption: Mapped[str] = mapped_column(Text, default="")
    scheduled_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    status: Mapped[str] = mapped_column(String(20), default="scheduled", index=True)
    # scheduled → uploading → processing → published | failed
    container_id: Mapped[str] = mapped_column(String(64), default="")
    media_id: Mapped[str] = mapped_column(String(64), default="")
    permalink: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    insights: Mapped[dict] = mapped_column(JSON, default=dict)   # {views, reach, likes, comments, shares, saved}
    insights_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    clip: Mapped[Clip] = relationship(back_populates="posts")


class Order(Base):
    """Оплата тарифа через Payme или Click. Состояния как в Payme: 1 создан, 2 оплачен, -1/-2 отменён."""
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    plan: Mapped[str] = mapped_column(String(20))
    amount: Mapped[int] = mapped_column(BigInteger)                 # сумы
    provider: Mapped[str] = mapped_column(String(10), default="")  # payme | click | manual
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending | paid | cancelled
    provider_tx_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    state: Mapped[int] = mapped_column(Integer, default=0)
    reason: Mapped[int | None] = mapped_column(Integer, nullable=True)
    create_time: Mapped[int] = mapped_column(BigInteger, default=0)   # мс, как требует Payme
    perform_time: Mapped[int] = mapped_column(BigInteger, default=0)
    cancel_time: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


def init_db():
    Base.metadata.create_all(engine)
    migrate()


def migrate():
    """create_all не добавляет колонки в существующие таблицы — дописываем новые сами (без Alembic)."""
    insp = inspect(engine)
    added = []
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = col.type.compile(engine.dialect)
                default = _sql_default(col)
                conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN {col.name} {ddl}'
                                  + (f" DEFAULT {default}" if default is not None else "")))
                added.append(f"{table.name}.{col.name}")
    if added:
        logging.getLogger("models").info("migrated columns: %s", ", ".join(added))


def _sql_default(col):
    d = col.default.arg if col.default is not None and not callable(col.default.arg) else None
    if d is None:
        if isinstance(col.type, JSON):
            return "'{}'" if col.name not in ("keywords", "hashtags", "log") else "'[]'"
        return None
    if isinstance(d, bool):
        return "TRUE" if d else "FALSE"
    if isinstance(d, (int, float)):
        return str(d)
    if isinstance(d, (dict, list)) or callable(d):
        return "'{}'" if not isinstance(d, list) else "'[]'"
    return "'" + str(d).replace("'", "''") + "'"


def new_ref_code():
    return secrets.token_urlsafe(6).replace("-", "x").replace("_", "y")[:8]


def grant_plan(s, user: User, plan: str, extra_minutes: float = 0):
    """Начисляет тариф: минуты добавляются к остатку, срок продлевается на 30 дней от текущей даты окончания."""
    from config import PLANS
    p = PLANS[plan]
    base = user.plan_until if user.plan_active else utcnow()
    user.plan_until = base + timedelta(days=p["days"])
    user.plan = plan
    user.minutes_left = max(user.minutes_left, 0) + p["minutes"] + extra_minutes


def stats(s):
    return {
        "users": s.scalar(select(func.count(User.id))),
        "jobs": s.scalar(select(func.count(Job.id))),
        "jobs_done": s.scalar(select(func.count(Job.id)).where(Job.status == "done")),
        "clips": s.scalar(select(func.count(Clip.id))),
        "posts": s.scalar(select(func.count(Post.id)).where(Post.status == "published")),
        "revenue": s.scalar(select(func.coalesce(func.sum(Order.amount), 0)).where(Order.status == "paid")),
        "paying": s.scalar(select(func.count(func.distinct(Order.user_id))).where(Order.status == "paid")),
    }
