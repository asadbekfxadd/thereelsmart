"""База данных TheReelSmart (SQLAlchemy 2.0). Таблицы создаются автоматически при старте."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import (JSON, BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, create_engine,
                        func, select)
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
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    jobs: Mapped[list["Job"]] = relationship(back_populates="user", order_by="Job.id.desc()")
    instagram: Mapped["InstagramAccount | None"] = relationship(back_populates="user", uselist=False)

    @property
    def plan_active(self) -> bool:
        return bool(self.plan_until and self.plan_until > utcnow())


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
    layout: Mapped[str] = mapped_column(String(10), default="blur")        # blur | crop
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
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    job: Mapped[Job] = relationship(back_populates="clips")
    posts: Mapped[list["Post"]] = relationship(back_populates="clip")

    @property
    def duration(self):
        return round(self.end - self.start, 1)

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


class Post(Base):
    """Публикация клипа в Instagram (сразу или по расписанию)."""
    __tablename__ = "posts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    clip_id: Mapped[int] = mapped_column(ForeignKey("clips.id"))
    caption: Mapped[str] = mapped_column(Text, default="")
    scheduled_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    status: Mapped[str] = mapped_column(String(20), default="scheduled", index=True)
    # scheduled → uploading → processing → published | failed
    container_id: Mapped[str] = mapped_column(String(64), default="")
    media_id: Mapped[str] = mapped_column(String(64), default="")
    permalink: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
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
