"""Уведомления админу в Telegram и подтверждение оплат на карту кнопками.

Нужно: ADMIN_TG_BOT_TOKEN (отдельный бот из @BotFather) и ADMIN_TG_CHAT_IDS (твой Telegram id, через запятую).
Сайт сам ставит webhook на  {BASE_URL}/tg/webhook  при старте.
"""

import hashlib
import hmac
import logging

import requests

from config import ADMIN_TG_BOT_TOKEN, ADMIN_TG_CHAT_IDS, BASE_URL, SECRET_KEY, TG_BOT_USERNAME

log = logging.getLogger("notify")
API = f"https://api.telegram.org/bot{ADMIN_TG_BOT_TOKEN}" if ADMIN_TG_BOT_TOKEN else ""


def enabled() -> bool:
    return bool(ADMIN_TG_BOT_TOKEN and ADMIN_TG_CHAT_IDS)


def bot_enabled() -> bool:
    """Бот есть — значит можно слать клиентам уведомления (после того, как они нажмут /start)."""
    return bool(ADMIN_TG_BOT_TOKEN)


_username = {"v": TG_BOT_USERNAME.lstrip("@") if TG_BOT_USERNAME else ""}


def bot_username() -> str:
    if not _username["v"] and bot_enabled():
        res = _call("getMe") or {}
        _username["v"] = (res.get("result") or {}).get("username", "")
    return _username["v"]


def send_user(chat_id, text):
    _call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", disable_web_page_preview="true")


TG_MAX_DOWNLOAD = 20 * 1024 * 1024   # Bot API отдаёт ботам файлы до 20 МБ
TG_MAX_UPLOAD = 49 * 1024 * 1024     # и принимает от них до 50 МБ


def download_file(file_id: str, out_path: str) -> str:
    """Файл, который клиент прислал боту, → на диск (getFile + скачивание)."""
    res = _call("getFile", file_id=file_id) or {}
    fp = (res.get("result") or {}).get("file_path")
    if not fp:
        raise RuntimeError((res or {}).get("description") or "Telegram: файл недоступен (больше 20 МБ?)")
    with requests.get(f"https://api.telegram.org/file/bot{ADMIN_TG_BOT_TOKEN}/{fp}", stream=True, timeout=300) as r:
        r.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in r.iter_content(1024 * 1024):
                f.write(chunk)
    return out_path


def send_video(chat_id, path, caption=""):
    """Готовый клип прямо в чат клиенту (если влезает в лимит Telegram)."""
    import os
    if not API or os.path.getsize(path) > TG_MAX_UPLOAD:
        return None
    with open(path, "rb") as f:
        return _call("sendVideo", files={"video": ("clip.mp4", f, "video/mp4")}, chat_id=chat_id,
                     caption=caption[:1000], supports_streaming="true")


def webhook_secret() -> str:
    return hmac.new(SECRET_KEY.encode(), b"tg-webhook", hashlib.sha256).hexdigest()[:48]


def _call(method, files=None, **data):
    if not API:
        return None
    try:
        r = requests.post(f"{API}/{method}", data=data, files=files, timeout=20)
        res = r.json()
        if not res.get("ok"):
            log.warning("telegram %s: %s", method, res.get("description"))
        return res
    except Exception as e:  # noqa: BLE001 — уведомление не должно ронять сайт
        log.warning("telegram %s failed: %s", method, e)
        return None


def setup_webhook():
    if not bot_enabled():
        return
    _call("setWebhook", url=f"{BASE_URL}/tg/webhook", secret_token=webhook_secret(),
          allowed_updates='["callback_query","message"]', drop_pending_updates="false")


def send_text(text):
    for chat in ADMIN_TG_CHAT_IDS:
        _call("sendMessage", chat_id=chat, text=text, parse_mode="HTML", disable_web_page_preview="true")


def _kb(order_id):
    import json
    return json.dumps({"inline_keyboard": [[
        {"text": "✅ Подтвердить", "callback_data": f"approve:{order_id}"},
        {"text": "❌ Отклонить", "callback_data": f"reject:{order_id}"},
    ]]})


def send_receipt(order, user_email, file_path, filename, is_image):
    """Чек об оплате на карту → админам, с кнопками подтверждения."""
    from config import PLANS
    caption = (f"💳 <b>Оплата на карту</b> · заказ #{order.id}\n"
               f"👤 {user_email}\n"
               f"📦 Тариф: {order.plan} ({PLANS[order.plan]['minutes']} мин)\n"
               f"💰 Сумма: <b>{order.amount:,} сум</b>".replace(",", " "))
    for chat in ADMIN_TG_CHAT_IDS:
        with open(file_path, "rb") as f:
            files = {("photo" if is_image else "document"): (filename, f)}
            res = _call("sendPhoto" if is_image else "sendDocument", files=files, chat_id=chat, caption=caption,
                        parse_mode="HTML", reply_markup=_kb(order.id))
        if is_image and (not res or not res.get("ok")):  # телеграм не принял как фото — шлём файлом
            with open(file_path, "rb") as f:
                _call("sendDocument", files={"document": (filename, f)}, chat_id=chat, caption=caption,
                      parse_mode="HTML", reply_markup=_kb(order.id))


def answer_callback(callback_id, text):
    _call("answerCallbackQuery", callback_query_id=callback_id, text=text)


def mark_message(chat_id, message_id, old_caption, verdict):
    _call("editMessageCaption", chat_id=chat_id, message_id=message_id,
          caption=f"{old_caption}\n\n{verdict}", reply_markup='{"inline_keyboard": []}')
