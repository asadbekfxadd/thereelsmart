"""Оплата в сумах: Payme (Merchant API, JSON-RPC) и Click (SHOP API, prepare/complete).

Payme: в кабинете Payme Business указать адрес  {BASE_URL}/pay/payme  и поле счёта  order_id.
Click: в кабинете merchant.click.uz указать Prepare и Complete URL:  {BASE_URL}/pay/click/prepare  и  /complete.
"""

import base64
import hashlib
import hmac
import time

from flask import Blueprint, jsonify, request
from sqlalchemy import select

from config import (CLICK_MERCHANT_ID, CLICK_SECRET_KEY, CLICK_SERVICE_ID, PAYME_CHECKOUT, PAYME_KEY,
                    PAYME_MERCHANT_ID, PLANS)
from models import Order, Session, User, grant_plan, utcnow

bp = Blueprint("payments", __name__)

PAYME_TIMEOUT_MS = 12 * 60 * 60 * 1000  # 12 часов — требование Payme


def now_ms():
    return int(time.time() * 1000)


def payme_enabled():
    return bool(PAYME_MERCHANT_ID and PAYME_KEY)


def click_enabled():
    return bool(CLICK_SERVICE_ID and CLICK_MERCHANT_ID and CLICK_SECRET_KEY)


def payme_url(order: Order, return_url: str) -> str:
    raw = f"m={PAYME_MERCHANT_ID};ac.order_id={order.id};a={order.amount * 100};c={return_url}"
    return f"{PAYME_CHECKOUT}/{base64.b64encode(raw.encode()).decode()}"


def click_url(order: Order, return_url: str) -> str:
    from urllib.parse import urlencode
    return "https://my.click.uz/services/pay?" + urlencode({
        "service_id": CLICK_SERVICE_ID, "merchant_id": CLICK_MERCHANT_ID, "amount": order.amount,
        "transaction_param": order.id, "return_url": return_url})


def card_enabled():
    from config import CARD_NUMBER
    return bool(CARD_NUMBER)


def decide_card(s, order_id: int, approve: bool) -> str:
    """Решение админа по оплате на карту. Возвращает итоговый статус заказа."""
    order = s.get(Order, order_id)
    if not order or order.provider != "card":
        return "not_found"
    if order.status in ("paid", "cancelled"):
        return order.status  # уже решено — повторное нажатие ничего не меняет
    if approve:
        order.state, order.perform_time = 2, now_ms()
        mark_paid(s, order)
    else:
        order.status, order.state, order.cancel_time = "cancelled", -1, now_ms()
    s.commit()
    return order.status


def mark_paid(s, order: Order):
    if order.status == "paid":
        return
    user = s.get(User, order.user_id)
    grant_plan(s, user, order.plan)
    order.status, order.paid_at = "paid", utcnow()
    if user.referred_by and not user.ref_rewarded and order.provider != "manual":
        # первая оплата приглашённого друга — бонус тому, кто пригласил
        from config import REF_BONUS
        ref = s.get(User, user.referred_by)
        if ref:
            ref.minutes_left = max(ref.minutes_left, 0) + REF_BONUS
        user.ref_rewarded = True


def revoke(s, order: Order):
    """Возврат оплаченного заказа: снимаем начисленные минуты (не уходя в минус)."""
    if order.status != "paid":
        order.status = "cancelled"
        return
    user = s.get(User, order.user_id)
    user.minutes_left = max(0.0, user.minutes_left - PLANS[order.plan]["minutes"])
    order.status = "cancelled"


# =================== PAYME ===================
def _msg(ru, uz=None, en=None):
    return {"ru": ru, "uz": uz or ru, "en": en or ru}


class PaymeError(Exception):
    def __init__(self, code, message, data=None):
        self.code, self.message, self.data = code, message, data


def _payme_auth_ok():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return False
    try:
        login, _, key = base64.b64decode(header[6:]).decode().partition(":")
    except Exception:
        return False
    return login == "Paycom" and bool(PAYME_KEY) and hmac.compare_digest(key, PAYME_KEY)


def _order_from_account(s, params):
    order_id = str((params.get("account") or {}).get("order_id", ""))
    if not order_id.isdigit():
        raise PaymeError(-31050, _msg("Заказ не найден", "Buyurtma topilmadi", "Order not found"), "order_id")
    order = s.get(Order, int(order_id))
    if not order:
        raise PaymeError(-31050, _msg("Заказ не найден", "Buyurtma topilmadi", "Order not found"), "order_id")
    return order


def _check_order(order, amount):
    if order.status == "paid":
        raise PaymeError(-31051, _msg("Заказ уже оплачен", "Buyurtma allaqachon to'langan", "Order already paid"),
                         "order_id")
    if order.status == "cancelled":
        raise PaymeError(-31052, _msg("Заказ отменён", "Buyurtma bekor qilingan", "Order cancelled"), "order_id")
    if int(amount) != order.amount * 100:
        raise PaymeError(-31001, _msg("Неверная сумма", "Noto'g'ri summa", "Incorrect amount"))


def _tx(order):
    return {"create_time": order.create_time, "perform_time": order.perform_time, "cancel_time": order.cancel_time,
            "transaction": str(order.id), "state": order.state, "reason": order.reason}


def _by_tx(s, tx_id):
    order = s.scalars(select(Order).where(Order.provider == "payme", Order.provider_tx_id == str(tx_id))).first()
    if not order:
        raise PaymeError(-31003, _msg("Транзакция не найдена", "Tranzaksiya topilmadi", "Transaction not found"))
    return order


def payme_dispatch(s, method, params):
    if method == "CheckPerformTransaction":
        order = _order_from_account(s, params)
        _check_order(order, params.get("amount", 0))
        return {"allow": True}

    if method == "CreateTransaction":
        tx_id = str(params.get("id"))
        existing = s.scalars(select(Order).where(Order.provider == "payme", Order.provider_tx_id == tx_id)).first()
        if existing:
            if existing.state != 1:
                raise PaymeError(-31008, _msg("Невозможно выполнить операцию", "Amalni bajarib bo'lmaydi"))
            if now_ms() - existing.create_time > PAYME_TIMEOUT_MS:
                existing.state, existing.reason, existing.cancel_time, existing.status = -1, 4, now_ms(), "cancelled"
                s.commit()
                raise PaymeError(-31008, _msg("Время ожидания истекло", "Kutish vaqti tugadi"))
            return {"create_time": existing.create_time, "transaction": str(existing.id), "state": existing.state}
        order = _order_from_account(s, params)
        _check_order(order, params.get("amount", 0))
        if order.provider == "payme" and order.provider_tx_id and order.state == 1:
            raise PaymeError(-31050, _msg("По заказу уже есть ожидающая оплата", "Buyurtma bo'yicha kutilayotgan to'lov bor"),
                             "order_id")
        order.provider, order.provider_tx_id, order.state = "payme", tx_id, 1
        order.create_time = int(params.get("time") or now_ms())
        s.commit()
        return {"create_time": order.create_time, "transaction": str(order.id), "state": 1}

    if method == "PerformTransaction":
        order = _by_tx(s, params.get("id"))
        if order.state == 2:
            return {"transaction": str(order.id), "perform_time": order.perform_time, "state": 2}
        if order.state != 1:
            raise PaymeError(-31008, _msg("Невозможно выполнить операцию", "Amalni bajarib bo'lmaydi"))
        if now_ms() - order.create_time > PAYME_TIMEOUT_MS:
            order.state, order.reason, order.cancel_time, order.status = -1, 4, now_ms(), "cancelled"
            s.commit()
            raise PaymeError(-31008, _msg("Время ожидания истекло", "Kutish vaqti tugadi"))
        order.state, order.perform_time = 2, now_ms()
        mark_paid(s, order)
        s.commit()
        return {"transaction": str(order.id), "perform_time": order.perform_time, "state": 2}

    if method == "CancelTransaction":
        order = _by_tx(s, params.get("id"))
        if order.state == 1:
            order.state = -1
        elif order.state == 2:
            order.state = -2
            revoke(s, order)
        if order.state in (-1, -2) and not order.cancel_time:
            order.cancel_time, order.reason = now_ms(), params.get("reason")
            order.status = "cancelled"
        s.commit()
        return {"transaction": str(order.id), "cancel_time": order.cancel_time, "state": order.state}

    if method == "CheckTransaction":
        return _tx(_by_tx(s, params.get("id")))

    if method == "GetStatement":
        frm, to = int(params.get("from", 0)), int(params.get("to", 0))
        rows = s.scalars(select(Order).where(Order.provider == "payme", Order.create_time >= frm,
                                             Order.create_time <= to).order_by(Order.create_time)).all()
        return {"transactions": [{"id": o.provider_tx_id, "time": o.create_time, "amount": o.amount * 100,
                                  "account": {"order_id": str(o.id)}, **_tx(o)} for o in rows]}

    raise PaymeError(-32601, _msg("Метод не найден", "Metod topilmadi", "Method not found"))


@bp.post("/pay/payme")
def payme_endpoint():
    req_id = None
    try:
        body = request.get_json(force=True, silent=True)
        if not isinstance(body, dict):
            raise PaymeError(-32700, _msg("Ошибка разбора JSON", "JSON xatosi", "Parse error"))
        req_id = body.get("id")
        if not _payme_auth_ok():
            raise PaymeError(-32504, _msg("Недостаточно привилегий", "Ruxsat yo'q", "Insufficient privileges"))
        if "method" not in body:
            raise PaymeError(-32600, _msg("Неверный запрос", "Noto'g'ri so'rov", "Invalid request"))
        with Session() as s:
            result = payme_dispatch(s, body["method"], body.get("params") or {})
        return jsonify({"jsonrpc": "2.0", "id": req_id, "result": result})
    except PaymeError as e:
        err = {"code": e.code, "message": e.message}
        if e.data:
            err["data"] = e.data
        return jsonify({"jsonrpc": "2.0", "id": req_id, "error": err})


# =================== CLICK ===================
def _click_sign(f, prepare_id=""):
    raw = (f"{f.get('click_trans_id', '')}{f.get('service_id', '')}{CLICK_SECRET_KEY}{f.get('merchant_trans_id', '')}"
           f"{prepare_id}{f.get('amount', '')}{f.get('action', '')}{f.get('sign_time', '')}")
    return hashlib.md5(raw.encode()).hexdigest()


def _click_resp(f, error, note, **extra):
    return jsonify({"click_trans_id": f.get("click_trans_id"), "merchant_trans_id": f.get("merchant_trans_id"),
                    "error": error, "error_note": note, **extra})


def _click_common(f, prepare_id=""):
    """Проверки, общие для prepare и complete. Возвращает (order, error_response)."""
    if not click_enabled():
        return None, _click_resp(f, -8, "Click is not configured")
    if not hmac.compare_digest(_click_sign(f, prepare_id), str(f.get("sign_string", ""))):
        return None, _click_resp(f, -1, "SIGN CHECK FAILED!")
    if str(f.get("service_id")) != str(CLICK_SERVICE_ID):
        return None, _click_resp(f, -8, "Error in request from click")
    order_id = str(f.get("merchant_trans_id", ""))
    with Session() as s:
        order = s.get(Order, int(order_id)) if order_id.isdigit() else None
    if not order:
        return None, _click_resp(f, -5, "User does not exist")
    try:
        amount = float(f.get("amount", 0))
    except ValueError:
        return None, _click_resp(f, -2, "Incorrect parameter amount")
    if abs(amount - order.amount) > 0.01:
        return None, _click_resp(f, -2, "Incorrect parameter amount")
    return order, None


@bp.post("/pay/click/prepare")
def click_prepare():
    f = request.form
    if str(f.get("action")) != "0":
        return _click_resp(f, -3, "Action not found")
    order, err = _click_common(f)
    if err:
        return err
    if order.status == "paid":
        return _click_resp(f, -4, "Already paid")
    if order.status == "cancelled":
        return _click_resp(f, -9, "Transaction cancelled")
    with Session() as s:
        o = s.get(Order, order.id)
        o.provider, o.provider_tx_id, o.state = "click", str(f.get("click_trans_id")), 1
        o.create_time = now_ms()
        s.commit()
    return _click_resp(f, 0, "Success", merchant_prepare_id=order.id)


@bp.post("/pay/click/complete")
def click_complete():
    f = request.form
    if str(f.get("action")) != "1":
        return _click_resp(f, -3, "Action not found")
    order, err = _click_common(f, prepare_id=str(f.get("merchant_prepare_id", "")))
    if err:
        return err
    if str(f.get("merchant_prepare_id")) != str(order.id):
        return _click_resp(f, -6, "Transaction does not exist")
    with Session() as s:
        o = s.get(Order, order.id)
        if o.status == "paid":
            return _click_resp(f, -4, "Already paid", merchant_confirm_id=o.id)
        if o.status == "cancelled":
            return _click_resp(f, -9, "Transaction cancelled", merchant_confirm_id=o.id)
        if int(f.get("error", 0) or 0) < 0:  # Click сообщает, что оплата не прошла
            o.status, o.state, o.cancel_time = "cancelled", -1, now_ms()
            s.commit()
            return _click_resp(f, -9, "Transaction cancelled", merchant_confirm_id=o.id)
        o.state, o.perform_time = 2, now_ms()
        mark_paid(s, o)
        s.commit()
        return _click_resp(f, 0, "Success", merchant_confirm_id=o.id)
