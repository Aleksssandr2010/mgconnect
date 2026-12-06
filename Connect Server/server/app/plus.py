"""Connect Plus (spec 26.3): grants, payments, promo codes. The server is the only source of truth.

* plus_until is always recomputed from non-revoked grants, so refunds and repeated notifications cannot drift it.
* A payment becomes "succeeded" only after the server itself confirms it with the provider (YooKassa API v3:
  GET /payments/{id}); the demo cashier is a page served by this server. Nothing the client sends can enable Plus.
* Every grant has a unique external_id ("pay:<payment>", "promo:<code>:<user>", …): notifications are idempotent.
* No auto-renewal: each purchase adds a fixed period after the current end.
"""
import logging
import secrets
from datetime import timedelta

import httpx
from sqlalchemy import or_, select, update

from .config import settings
from .events import emit
from .models import Payment, PlusGrant, PromoCode, PromoRedemption, User
from .util import ApiError, aware, iso, new_id, now, sha256_hex

log = logging.getLogger("connect.plus")

PLAN_DAYS = {"month": 30, "year": 365}
PLAN_TITLES = {"month": "1 месяц", "year": "1 год"}
PROMO_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
yk_transport: httpx.BaseTransport | None = None  # tests plug an httpx.MockTransport emulating YooKassa here


def plan_amount(plan: str) -> int:
    return settings.plus_price_month if plan == "month" else settings.plus_price_year


def plans() -> list[dict]:
    return [{"id": p, "days": d, "amount": plan_amount(p), "currency": "RUB", "title": PLAN_TITLES[p]}
            for p, d in PLAN_DAYS.items()]


def money(kopecks: int) -> str:
    return f"{kopecks // 100}.{kopecks % 100:02d}"


# ---------- grants ----------
def recompute(db, user: User) -> None:
    """Replays the non-revoked grants in order: each one starts at max(its creation, previous end)."""
    grants = db.execute(select(PlusGrant).where(PlusGrant.user_id == user.id, PlusGrant.revoked_at.is_(None))
                        .order_by(PlusGrant.created_at, PlusGrant.id)).scalars().all()
    end = None
    for g in grants:
        start = aware(g.created_at)
        if end is not None and end > start:
            start = end
        end = start + timedelta(days=g.days)
    user.plus_until = end


def _changed(db, user: User) -> None:
    from .logic import broadcast_profile
    broadcast_profile(db, user)


def add_grant(db, user: User, days: int, source: str, key: str, payment_id: str | None = None,
              from_user_id: str | None = None) -> bool:
    """Idempotent: a second call with the same key changes nothing and returns False."""
    from .routes.messages import insert_ignore
    if not insert_ignore(db, PlusGrant, user_id=user.id, source=source, external_id=key, days=days, created_at=now(),
                         payment_id=payment_id, from_user_id=from_user_id):
        return False
    db.flush()
    recompute(db, user)
    _changed(db, user)
    return True


def revoke_grant(db, grant: PlusGrant) -> None:
    if grant.revoked_at:
        return
    grant.revoked_at = now()
    db.flush()
    user = db.get(User, grant.user_id)
    if user:
        recompute(db, user)
        _changed(db, user)


# ---------- serialisation ----------
def _brief(db, uid: str) -> dict:
    u = db.get(User, uid)
    if not u or u.deleted_at:
        return {"id": uid, "display_name": "Удалённый аккаунт", "tag": None}
    return {"id": u.id, "display_name": u.display_name, "tag": u.tag}


def payment_dict(db, p: Payment, viewer_id: str) -> dict:
    d = {"id": p.id, "plan": p.plan, "days": p.days, "amount": p.amount, "currency": p.currency, "provider": p.provider,
         "status": p.status, "created_at": iso(p.created_at), "paid_at": iso(p.paid_at),
         "refunded_at": iso(p.refunded_at), "gift": p.recipient_id != p.user_id}
    if d["gift"]:
        if viewer_id == p.user_id:
            d["to"] = _brief(db, p.recipient_id)
        else:
            d["from"] = _brief(db, p.user_id)
    if viewer_id == p.user_id and p.status == "pending":
        d["confirmation_url"] = p.confirmation_url
    return d


def status_dict(db, user: User) -> dict:
    from .util import is_plus
    pays = db.execute(select(Payment).where(or_(Payment.user_id == user.id, Payment.recipient_id == user.id))
                      .order_by(Payment.created_at.desc()).limit(50)).scalars().all()
    pays = [p for p in pays if p.user_id == user.id or p.status in ("succeeded", "refunded")]
    grants = db.execute(select(PlusGrant).where(PlusGrant.user_id == user.id, PlusGrant.source.in_(("admin", "promo")))
                        .order_by(PlusGrant.created_at.desc()).limit(50)).scalars().all()
    return {"plus": is_plus(user), "plus_until": iso(user.plus_until), "provider": settings.payments_provider,
            "demo": settings.payments_provider == "demo", "auto_renew": False, "plans": plans(),
            "payments": [payment_dict(db, p, user.id) for p in pays],
            "grants": [{"source": g.source, "days": g.days, "created_at": iso(g.created_at),
                        "revoked": g.revoked_at is not None} for g in grants]}


# ---------- YooKassa API v3 ----------
def _yk(method: str, path: str, body: dict | None = None, idem: str | None = None) -> dict:
    headers = {"Idempotence-Key": idem} if idem else {}
    try:
        with httpx.Client(timeout=20, transport=yk_transport) as c:
            r = c.request(method, settings.yookassa_api.rstrip("/") + path, json=body, headers=headers,
                          auth=(settings.yookassa_shop_id or "", settings.yookassa_secret_key or ""))
    except httpx.HTTPError as exc:
        log.warning("yookassa unavailable: %s", type(exc).__name__)
        raise ApiError(502, "payment_provider_unavailable", "Платёжная система недоступна, попробуйте позже")
    if r.status_code >= 400:
        log.warning("yookassa %s %s -> %s", method, path.split("/")[1], r.status_code)
        raise ApiError(502, "payment_provider_error", "Платёжная система отклонила запрос")
    try:
        return r.json()
    except ValueError:
        raise ApiError(502, "payment_provider_error", "Некорректный ответ платёжной системы")


def _yk_create(db, p: Payment, base_url: str) -> dict:
    payer = db.get(User, p.user_id)
    title = f"Connect Plus — {PLAN_TITLES[p.plan]}" + (" (подарок)" if p.recipient_id != p.user_id else "")
    body = {"amount": {"value": money(p.amount), "currency": p.currency}, "capture": True,
            "confirmation": {"type": "redirect", "return_url": f"{base_url}/pay/return/{p.id}"},
            "description": title, "metadata": {"payment_id": p.id}}
    if settings.yookassa_receipt_vat is not None and payer:  # 54-FZ receipt (when the shop requires it)
        body["receipt"] = {"customer": {"phone": payer.phone.lstrip("+")},
                           "items": [{"description": title[:128], "quantity": "1.00",
                                      "amount": {"value": money(p.amount), "currency": p.currency},
                                      "vat_code": settings.yookassa_receipt_vat, "payment_mode": "full_payment",
                                      "payment_subject": "service"}]}
    return _yk("POST", "/payments", body, idem=p.id)


def apply_remote(db, p: Payment, remote: dict) -> None:
    """Applies a payment object fetched by the server from YooKassa (never a notification body)."""
    if remote.get("id") != p.provider_payment_id:
        return
    amount = remote.get("amount") or {}
    meta = remote.get("metadata") or {}
    genuine = (amount.get("value") == money(p.amount) and amount.get("currency") == p.currency
               and meta.get("payment_id") == p.id)
    status = remote.get("status")
    if status == "succeeded" and remote.get("paid") is True and genuine:
        mark_paid(db, p)
        refunded = (remote.get("refunded_amount") or {}).get("value")
        if refunded == money(p.amount):
            mark_refunded(db, p)
    elif status == "canceled" and p.status == "pending":
        p.status, p.updated_at = "canceled", now()
        emit(db, [p.user_id], "plus.payment", {"payment": payment_dict(db, p, p.user_id)})
    elif status == "succeeded" and not genuine:
        log.warning("payment %s: provider data does not match the order, ignored", p.id[:8])


def sync(db, p: Payment) -> None:
    """Server-side verification with the provider (used by status polls, «restore» and notifications)."""
    if p.provider == "yookassa" and p.provider_payment_id and p.status in ("pending", "succeeded"):
        apply_remote(db, p, _yk("GET", f"/payments/{p.provider_payment_id}"))


# ---------- payments ----------
def checkout(db, payer: User, plan: str, recipient: User, client_key: str, base_url: str) -> Payment:
    if settings.payments_provider == "off":
        raise ApiError(503, "payments_off", "Оплата Connect Plus на этом сервере не подключена")
    old = db.execute(select(Payment).where(Payment.user_id == payer.id, Payment.client_key == client_key)).scalar_one_or_none()
    if old:
        return old  # retried request: the same payment, not a second one
    t = now()
    p = Payment(id=new_id(), user_id=payer.id, recipient_id=recipient.id, client_key=client_key, plan=plan,
                days=PLAN_DAYS[plan], amount=plan_amount(plan), currency="RUB", provider=settings.payments_provider,
                status="pending", confirmation_url="", created_at=t, updated_at=t)
    if p.provider == "demo":
        secret = secrets.token_urlsafe(24)
        p.secret_hash = sha256_hex(secret)
        p.confirmation_url = f"{base_url}/pay/demo/{p.id}?k={secret}"
        db.add(p)
        db.commit()
        return p
    db.add(p)
    db.commit()  # the order exists before the provider knows about it, so a fast notification always finds it
    try:
        remote = _yk_create(db, p, base_url)
    except ApiError:
        p.status, p.updated_at = "canceled", now()
        db.commit()
        raise
    p.provider_payment_id = str(remote.get("id") or "")[:64] or None
    p.confirmation_url = ((remote.get("confirmation") or {}).get("confirmation_url") or "")[:600]
    if remote.get("status") == "canceled" or not p.provider_payment_id or not p.confirmation_url:
        p.status = "canceled"
    p.updated_at = now()
    db.commit()
    if p.status == "canceled":
        raise ApiError(502, "payment_provider_error", "Платёжная система не приняла платёж")
    return p


def mark_paid(db, p: Payment) -> bool:
    if p.status in ("succeeded", "refunded"):
        return False
    p.status, p.updated_at = "succeeded", now()
    p.paid_at = p.paid_at or p.updated_at
    recipient = db.get(User, p.recipient_id)
    gift = p.recipient_id != p.user_id
    if recipient and not recipient.deleted_at:
        if add_grant(db, recipient, p.days, "gift" if gift else "payment", f"pay:{p.id}", payment_id=p.id,
                     from_user_id=p.user_id if gift else None) and gift:
            emit(db, [recipient.id], "plus.gift", {"from": _brief(db, p.user_id), "days": p.days, "plan": p.plan,
                                                   "payment_id": p.id})
    emit(db, [p.user_id], "plus.payment", {"payment": payment_dict(db, p, p.user_id)})
    return True


def mark_refunded(db, p: Payment) -> None:
    if p.status == "refunded":
        return
    p.status, p.refunded_at, p.updated_at = "refunded", now(), now()
    g = db.execute(select(PlusGrant).where(PlusGrant.external_id == f"pay:{p.id}")).scalar_one_or_none()
    if g:
        revoke_grant(db, g)
    emit(db, [p.user_id], "plus.payment", {"payment": payment_dict(db, p, p.user_id)})


def refund(db, p: Payment) -> str:
    if p.status == "refunded":
        return "refunded"
    if p.status != "succeeded":
        raise ApiError(409, "not_refundable", "Вернуть можно только оплаченный платёж")
    if p.provider == "yookassa":
        r = _yk("POST", "/refunds", {"payment_id": p.provider_payment_id, "description": "Возврат Connect Plus",
                                     "amount": {"value": money(p.amount), "currency": p.currency}}, idem=f"refund-{p.id}")
        if r.get("status") == "canceled":
            raise ApiError(502, "refund_failed", "Платёжная система отклонила возврат")
        if r.get("status") != "succeeded":
            return "pending"  # finished by the refund.succeeded notification
    mark_refunded(db, p)
    return "refunded"


def locked_payment(db, **where) -> Payment | None:
    q = select(Payment).filter_by(**where)
    if db.get_bind().dialect.name == "postgresql":
        q = q.with_for_update().execution_options(populate_existing=True)
    return db.execute(q).scalar_one_or_none()


def handle_notification(db, body: dict) -> str:
    """YooKassa HTTP notification. The body only says *what* to re-check; the facts come from the API."""
    event = str(body.get("event") or "")
    obj = body.get("object") or {}
    oid = str(obj.get("id") or "")[:64]
    if not oid:
        return "ignored"
    if event.startswith("payment."):
        p = locked_payment(db, provider_payment_id=oid)
        if not p:
            return "unknown"
        sync(db, p)
        return p.status
    if event == "refund.succeeded":
        remote = _yk("GET", f"/refunds/{oid}")
        p = locked_payment(db, provider_payment_id=str(remote.get("payment_id") or "")[:64])
        if p and remote.get("status") == "succeeded" and (remote.get("amount") or {}).get("value") == money(p.amount):
            mark_refunded(db, p)
            return "refunded"
        return "ignored"
    return "ignored"


# ---------- promo codes ----------
def normalize_code(code: str) -> str:
    return "".join(ch for ch in (code or "").upper() if ch.isalnum() or ch == "-")[:32]


def new_code() -> str:
    raw = "".join(secrets.choice(PROMO_ALPHABET) for _ in range(8))
    return f"PLUS-{raw[:4]}-{raw[4:]}"


def create_promo(db, days: int, max_uses: int | None, expires_at, note: str, code: str | None, created_by: str | None,
                 sparks: int = 0) -> PromoCode:
    c = normalize_code(code) if code else new_code()
    if len(c) < 6:
        raise ApiError(400, "bad_code", "Промокод: не короче 6 символов")
    if db.execute(select(PromoCode).where(PromoCode.code == c)).scalar_one_or_none():
        raise ApiError(409, "code_taken", "Такой промокод уже есть")
    pc = PromoCode(code=c, days=days, sparks=sparks, max_uses=max_uses, uses=0, expires_at=expires_at, note=note or "",
                   created_by=created_by, created_at=now())
    db.add(pc)
    db.flush()
    return pc


def promo_dict(pc: PromoCode) -> dict:
    return {"id": pc.id, "code": pc.code, "days": pc.days, "sparks": pc.sparks or 0, "max_uses": pc.max_uses, "uses": pc.uses,
            "expires_at": iso(pc.expires_at), "note": pc.note, "revoked": pc.revoked_at is not None,
            "created_at": iso(pc.created_at)}


def redeem(db, user: User, code: str) -> PromoCode:
    from .routes.messages import insert_ignore
    bad = ApiError(404, "promo_invalid", "Промокод не найден или больше не действует")
    pc = db.execute(select(PromoCode).where(PromoCode.code == normalize_code(code))).scalar_one_or_none()
    if not pc or pc.revoked_at or (pc.expires_at and aware(pc.expires_at) < now()):
        raise bad
    if not insert_ignore(db, PromoRedemption, promo_id=pc.id, user_id=user.id, created_at=now()):
        raise ApiError(409, "promo_used", "Вы уже активировали этот промокод")
    taken = db.execute(update(PromoCode).where(PromoCode.id == pc.id, or_(PromoCode.max_uses.is_(None),
                                                                          PromoCode.uses < PromoCode.max_uses))
                       .values(uses=PromoCode.uses + 1))
    if taken.rowcount != 1:
        db.rollback()
        raise bad
    if pc.days > 0:
        add_grant(db, user, pc.days, "promo", f"promo:{pc.id}:{user.id}")
    if pc.sparks:
        from . import shop
        shop.apply(db, user.id, pc.sparks, "promo", f"promo:{pc.id}", f"Промокод {pc.code}")
        shop._changed(db, user)
    return pc
