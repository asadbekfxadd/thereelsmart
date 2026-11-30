"""TheReelSmart — настройки. Всё берётся из переменных окружения (Railway → Variables)."""

import os

from dotenv import load_dotenv

load_dotenv()


def env(name, default=None):
    v = os.getenv(name)
    if v is not None:  # частая ошибка при вставке ключа: пробелы, кавычки, «Bearer »
        v = v.strip().strip('"').strip("'").strip()
        if v.lower().startswith("bearer "):
            v = v[7:].strip()
    return v if v not in (None, "") else default


# --- Основное ---
SECRET_KEY = env("SECRET_KEY", "dev-secret-change-me")
DATABASE_URL = env("DATABASE_URL", "sqlite:///reelsmart.db")
if env("RAILWAY_ENVIRONMENT") and DATABASE_URL.startswith("sqlite"):
    # На Railway диск временный: без настоящей базы данные пропадут при перезапуске — лучше упасть сразу.
    raise RuntimeError("DATABASE_URL не задан: подключите PostgreSQL (${{Postgres.DATABASE_URL}})")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql+psycopg://" + DATABASE_URL[len("postgres://"):]
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = "postgresql+psycopg://" + DATABASE_URL[len("postgresql://"):]
BASE_URL = env("BASE_URL", "http://localhost:5000").rstrip("/")  # публичный адрес сайта
ADMIN_EMAILS = {e.strip().lower() for e in env("ADMIN_EMAILS", "").split(",") if e.strip()}
SUPPORT_TELEGRAM = env("SUPPORT_TELEGRAM", "")  # @username поддержки
BRAND = "TheReelSmart"

# --- Хранилище (S3-совместимый бакет Railway). Без него — локальная папка (для разработки) ---
S3_ENDPOINT = env("BUCKET_ENDPOINT") or env("S3_ENDPOINT")
S3_BUCKET = env("BUCKET_NAME") or env("S3_BUCKET")
S3_KEY = env("BUCKET_ACCESS_KEY_ID") or env("S3_ACCESS_KEY_ID")
S3_SECRET = env("BUCKET_SECRET_ACCESS_KEY") or env("S3_SECRET_ACCESS_KEY")
S3_REGION = env("BUCKET_REGION") or env("S3_REGION", "auto")
LOCAL_STORAGE_DIR = env("LOCAL_STORAGE_DIR", os.path.join(os.path.dirname(__file__), "storage"))
WORK_DIR = env("WORK_DIR", "/tmp/reelsmart")

# --- Расшифровка речи (любой OpenAI-совместимый Whisper: Groq по умолчанию, или OpenAI) ---
TRANSCRIBE_API_KEY = env("TRANSCRIBE_API_KEY") or env("GROQ_API_KEY") or env("OPENAI_API_KEY")
TRANSCRIBE_BASE_URL = env("TRANSCRIBE_BASE_URL",
                          "https://api.groq.com/openai/v1" if env("GROQ_API_KEY") or not env("OPENAI_API_KEY")
                          else "https://api.openai.com/v1")
TRANSCRIBE_MODEL = env("TRANSCRIBE_MODEL",
                       "whisper-large-v3" if "groq" in TRANSCRIBE_BASE_URL else "whisper-1")

# --- AI (Claude) выбирает моменты, пишет заголовки и подписи, переводит субтитры ---
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY")
AI_MODEL = env("AI_MODEL", "claude-sonnet-5-5")

# --- Тарифы: код → (минуты, цена в сумах, дней) ---
FREE_MINUTES = int(env("FREE_MINUTES", "10"))
PLANS = {
    "start": {"minutes": int(env("PLAN_START_MINUTES", "60")), "price": int(env("PLAN_START_PRICE", "99000")), "days": 30},
    "pro": {"minutes": int(env("PLAN_PRO_MINUTES", "150")), "price": int(env("PLAN_PRO_PRICE", "199000")), "days": 30},
}
MAX_SOURCE_MINUTES = int(env("MAX_SOURCE_MINUTES", "180"))   # максимальная длина исходника
MAX_UPLOAD_MB = int(env("MAX_UPLOAD_MB", "2048"))

# --- Payme (Merchant API) ---
PAYME_MERCHANT_ID = env("PAYME_MERCHANT_ID")
PAYME_KEY = env("PAYME_KEY")                     # ключ кассы (боевой или тестовый)
PAYME_TEST = env("PAYME_TEST", "0") == "1"
PAYME_CHECKOUT = "https://checkout.test.paycom.uz" if PAYME_TEST else "https://checkout.paycom.uz"

# --- Click (SHOP API) ---
CLICK_SERVICE_ID = env("CLICK_SERVICE_ID")
CLICK_MERCHANT_ID = env("CLICK_MERCHANT_ID")
CLICK_SECRET_KEY = env("CLICK_SECRET_KEY")

# --- Оплата переводом на карту (ручное подтверждение) ---
CARD_NUMBER = env("CARD_NUMBER", "")          # например 8600 1234 5678 9012
CARD_HOLDER = env("CARD_HOLDER", "")          # имя на карте
CARD_BANK = env("CARD_BANK", "")              # Uzcard / Humo / банк
ADMIN_TG_BOT_TOKEN = env("ADMIN_TG_BOT_TOKEN")
ADMIN_TG_CHAT_IDS = [c.strip() for c in env("ADMIN_TG_CHAT_IDS", "").split(",") if c.strip()]

# --- Instagram (Instagram API with Instagram Login) ---
# YouTube Shorts (Google Cloud → OAuth client «Web», YouTube Data API v3) и TikTok (Content Posting API)
YT_CLIENT_ID = env("YT_CLIENT_ID")
YT_CLIENT_SECRET = env("YT_CLIENT_SECRET")
YT_PRIVACY = env("YT_PRIVACY", "public")              # public | unlisted | private
TIKTOK_CLIENT_KEY = env("TIKTOK_CLIENT_KEY")
TIKTOK_CLIENT_SECRET = env("TIKTOK_CLIENT_SECRET")
TIKTOK_PRIVACY = env("TIKTOK_PRIVACY", "PUBLIC_TO_EVERYONE")  # до аудита TikTok разрешает только SELF_ONLY

IG_APP_ID = env("IG_APP_ID")
IG_APP_SECRET = env("IG_APP_SECRET")
IG_API_VERSION = env("IG_API_VERSION", "v25.0")
IG_INSIGHTS = env("IG_INSIGHTS", "0") == "1"   # статистика Reels: добавь разрешение instagram_business_manage_insights
IG_SCOPES = "instagram_business_basic,instagram_business_content_publish" + (
    ",instagram_business_manage_insights" if IG_INSIGHTS else "")

# --- Монтаж и хранение ---
KEEP_SOURCE_HOURS = int(env("KEEP_SOURCE_HOURS", "72"))   # сколько хранить исходник для перемонтажа в редакторе
MAX_BRAND_MB = int(env("MAX_BRAND_MB", "15"))              # логотип / музыка бренд-кита

# --- Рефералы: другу +REF_BONUS_NEW минут сразу, пригласившему +REF_BONUS после первой оплаты друга ---
REF_BONUS = int(env("REF_BONUS", "30"))
REF_BONUS_NEW = int(env("REF_BONUS_NEW", "5"))

# --- Telegram-бот для клиентов (тот же бот, что для админа): уведомления о готовых клипах ---
TG_BOT_USERNAME = env("TG_BOT_USERNAME", "")  # без @; если пусто — узнаём через getMe
