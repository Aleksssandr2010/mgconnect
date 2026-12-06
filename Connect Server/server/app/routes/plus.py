"""Connect Plus API, the demo cashier pages and the YooKassa notification endpoint."""
import html
import logging
from datetime import timedelta
from typing import Literal

from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import plus
from ..config import settings
from ..deps import Ctx, auth, get_db
from ..logic import blocked_either
from ..models import Payment, PromoCode, User
from ..util import ApiError, limiter, now, sha256_hex
from .misc import _staff, audit

log = logging.getLogger("connect.plus")
router = APIRouter(prefix="/api/v1", tags=["plus"])
pages = APIRouter(include_in_schema=False)


def base_url(request: Request) -> str:
    return (settings.public_url or str(request.base_url)).rstrip("/")


@router.get("/plus")
def plus_status(ctx: Ctx = Depends(auth)):
    return plus.status_dict(ctx.db, ctx.user)


class CheckoutBody(BaseModel):
    plan: Literal["month", "year"]
    gift_to: str | None = Field(default=None, max_length=36)
    idempotency_key: str = Field(min_length=8, max_length=64)


@router.post("/plus/checkout")
def checkout(body: CheckoutBody, request: Request, ctx: Ctx = Depends(auth)):
    limiter.hit(f"checkout:{ctx.user.id}", 20, 3600)
    recipient = ctx.user
    if body.gift_to and body.gift_to != ctx.user.id:
        recipient = ctx.db.get(User, body.gift_to)
        if not recipient or not recipient.tag or recipient.deleted_at:
            raise ApiError(404, "not_found", "Пользователь не найден")
        if blocked_either(ctx.db, ctx.user.id, recipient.id):
            raise ApiError(403, "cannot_gift", "Этому пользователю нельзя сделать подарок")
    p = plus.checkout(ctx.db, ctx.user, body.plan, recipient, body.idempotency_key, base_url(request))
    return {"payment": plus.payment_dict(ctx.db, p, ctx.user.id), "confirmation_url": p.confirmation_url}


def _own_payment(ctx: Ctx, pid: str) -> Payment:
    p = plus.locked_payment(ctx.db, id=pid)
    if not p or p.user_id != ctx.user.id:
        raise ApiError(404, "not_found", "Платёж не найден")
    return p


@router.get("/plus/payments/{pid}")
def payment_status(pid: str, ctx: Ctx = Depends(auth)):
    """The app polls this after opening the payment page. Pending YooKassa payments are re-checked via the API."""
    limiter.hit(f"paystatus:{ctx.user.id}", 240, 3600)
    p = _own_payment(ctx, pid)
    if p.status == "pending":
        plus.sync(ctx.db, p)
    ctx.db.commit()
    ctx.db.refresh(ctx.user)
    return {"payment": plus.payment_dict(ctx.db, p, ctx.user.id), **plus.status_dict(ctx.db, ctx.user)}


@router.post("/plus/restore")
def restore(ctx: Ctx = Depends(auth)):
    """«Восстановить покупки»: re-verifies unfinished payments with the provider and recomputes the period."""
    limiter.hit(f"restore:{ctx.user.id}", 20, 3600)
    pending = ctx.db.execute(select(Payment).where(Payment.user_id == ctx.user.id, Payment.status == "pending",
                                                   Payment.created_at > now() - timedelta(days=7))).scalars().all()
    for p in pending:
        try:
            plus.sync(ctx.db, p)
        except ApiError:
            pass  # provider unavailable: keep pending, the user can retry
    before = ctx.user.plus_until
    plus.recompute(ctx.db, ctx.user)
    if ctx.user.plus_until is None and before is not None and not _has_grants(ctx):
        ctx.user.plus_until = before  # legacy period set before grants were recorded
    ctx.db.commit()
    return plus.status_dict(ctx.db, ctx.user)


def _has_grants(ctx: Ctx) -> bool:
    from ..models import PlusGrant
    return ctx.db.execute(select(PlusGrant.id).where(PlusGrant.user_id == ctx.user.id).limit(1)).first() is not None


class PromoBody(BaseModel):
    code: str = Field(min_length=1, max_length=40)


@router.post("/plus/promo")
def promo(body: PromoBody, ctx: Ctx = Depends(auth)):
    limiter.hit(f"promo:{ctx.user.id}", 10, 3600)  # codes are random: guessing is not practical with this limit
    pc = plus.redeem(ctx.db, ctx.user, body.code)
    ctx.db.commit()
    return {"applied": True, "days": pc.days, "sparks": pc.sparks or 0, **plus.status_dict(ctx.db, ctx.user)}


# ---------- administration ----------
class PromoCreate(BaseModel):
    days: int = Field(default=0, ge=0, le=3650)
    sparks: int = Field(default=0, ge=0, le=100_000)
    max_uses: int | None = Field(default=None, ge=1, le=1_000_000)
    expires_days: int | None = Field(default=None, ge=1, le=3650)
    code: str | None = Field(default=None, max_length=32)
    note: str = Field(default="", max_length=100)


@router.post("/admin/promo")
def admin_promo_create(body: PromoCreate, ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    exp = now() + timedelta(days=body.expires_days) if body.expires_days else None
    if body.days == 0 and body.sparks == 0:
        raise ApiError(400, "bad_promo", "Промокод должен давать дни Plus или Искры")
    pc = plus.create_promo(ctx.db, body.days, body.max_uses, exp, body.note, body.code, ctx.user.id, sparks=body.sparks)
    audit(ctx.db, ctx.user.id, "promo.create", f"{pc.id}:{pc.days}:{pc.sparks}")
    ctx.db.commit()
    return {"promo": plus.promo_dict(pc)}


@router.get("/admin/promo")
def admin_promo_list(ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    rows = ctx.db.execute(select(PromoCode).order_by(PromoCode.created_at.desc()).limit(200)).scalars().all()
    return {"promo": [plus.promo_dict(pc) for pc in rows]}


@router.delete("/admin/promo/{promo_id}")
def admin_promo_revoke(promo_id: int, ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    pc = ctx.db.get(PromoCode, promo_id)
    if not pc:
        raise ApiError(404, "not_found", "Промокод не найден")
    pc.revoked_at = pc.revoked_at or now()
    audit(ctx.db, ctx.user.id, "promo.revoke", promo_id)
    ctx.db.commit()
    return {"promo": plus.promo_dict(pc)}


@router.get("/admin/payments")
def admin_payments(user_id: str | None = None, ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    q = select(Payment).order_by(Payment.created_at.desc()).limit(200)
    if user_id:
        q = q.where((Payment.user_id == user_id) | (Payment.recipient_id == user_id))
    rows = ctx.db.execute(q).scalars().all()
    return {"payments": [{**plus.payment_dict(ctx.db, p, p.user_id), "user_id": p.user_id,
                          "recipient_id": p.recipient_id, "provider_payment_id": p.provider_payment_id} for p in rows]}


@router.post("/admin/payments/{pid}/refund")
def admin_refund(pid: str, ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    p = plus.locked_payment(ctx.db, id=pid)
    if not p:
        raise ApiError(404, "not_found", "Платёж не найден")
    result = plus.refund(ctx.db, p)
    audit(ctx.db, ctx.user.id, "payment.refund", f"{pid}:{result}")
    ctx.db.commit()
    return {"result": result, "payment": plus.payment_dict(ctx.db, p, p.user_id)}


# ---------- YooKassa HTTP notifications ----------
@pages.post("/pay/yookassa/webhook")
async def yookassa_webhook(request: Request):
    if settings.payments_provider != "yookassa":
        return JSONResponse({"ok": False}, status_code=404)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False}, status_code=400)
    return await run_in_threadpool(_webhook, body)


def _webhook(body: dict):
    from .. import db as dbmod
    with dbmod.SessionLocal() as db:
        try:
            result = plus.handle_notification(db, body)
        except ApiError:  # provider API unavailable: non-2xx makes YooKassa repeat the notification later
            db.rollback()
            return JSONResponse({"ok": False}, status_code=503)
        db.commit()
        return {"ok": True, "result": result}


# ---------- demo cashier (PAYMENTS_PROVIDER=demo): a page of this server, no money involved ----------
CSP = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'self'",
       "Cache-Control": "no-store", "X-Robots-Tag": "noindex"}

PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>
body{{margin:0;font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;background:#f6f4f1;color:#1d1b1a;
display:flex;min-height:100vh;align-items:center;justify-content:center}}
.card{{background:#fff;border-radius:22px;box-shadow:0 6px 30px rgba(0,0,0,.08);padding:30px 26px;max-width:420px;margin:16px;width:100%}}
.bar{{height:5px;border-radius:3px;background:linear-gradient(90deg,#ffc800,#d60303);margin:-6px 0 22px}}
h1{{font-size:21px;margin:0 0 6px}} p{{color:#6b6460;line-height:1.45;margin:8px 0}}
.demo{{background:#fff6dc;border:1.5px solid #ffc800;border-radius:12px;padding:10px 12px;color:#6b4a00;font-size:14px}}
.row{{display:flex;justify-content:space-between;padding:10px 0;border-bottom:1px solid #eee}} .row b{{font-weight:600}}
button{{width:100%;margin-top:14px;padding:14px;border-radius:14px;border:0;font-size:16px;font-weight:600;cursor:pointer}}
.pay{{background:linear-gradient(90deg,#ffc800,#d60303);color:#fff}} .cancel{{background:#f1eeea;color:#3b3633}}
</style></head><body><div class="card"><div class="bar"></div>{body}</div></body></html>"""


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(PAGE.format(title=html.escape(title), body=body), status_code=status, headers=CSP)


def _demo_payment(db: Session, pid: str, k: str) -> Payment | None:
    p = plus.locked_payment(db, id=pid[:36])
    if not p or p.provider != "demo" or not p.secret_hash or not k or sha256_hex(k) != p.secret_hash:
        return None
    return p


def _done(text: str) -> str:
    return (f"<h1>{text}</h1><p>Вернитесь в приложение Connect — статус обновится автоматически.</p>"
            "<p><a href=\"connect://plus\">Открыть Connect</a></p>")


@pages.get("/pay/demo/{pid}", response_class=HTMLResponse)
def demo_page(pid: str, k: str = "", db: Session = Depends(get_db, scope="function")):
    p = _demo_payment(db, pid, k)
    if not p or settings.payments_provider != "demo":
        return _page("Платёж не найден", "<h1>Платёж не найден</h1><p>Ссылка недействительна.</p>", 404)
    if p.status != "pending":
        return _page("Connect Plus", _done("Платёж уже обработан" if p.status != "canceled" else "Платёж отменён"))
    gift = ""
    if p.recipient_id != p.user_id:
        r = db.get(User, p.recipient_id)
        gift = f'<div class="row"><span>Подарок для</span><b>{html.escape(r.display_name if r else "")}</b></div>'
    ek = html.escape(k)
    body = (f"<h1>Connect Plus — {html.escape(plus.PLAN_TITLES[p.plan])}</h1>"
            '<p class="demo"><b>Демо-касса.</b> Это учебная оплата: деньги не списываются, данные карты не нужны.</p>'
            f'<div class="row"><span>Срок</span><b>{p.days} дн.</b></div>{gift}'
            f'<div class="row"><span>Сумма</span><b>{plus.money(p.amount).replace(".", ",")} ₽</b></div>'
            f'<form method="post" action="/pay/demo/{html.escape(p.id)}"><input type="hidden" name="k" value="{ek}">'
            '<button class="pay" name="action" value="pay">Оплатить (демо)</button>'
            '<button class="cancel" name="action" value="cancel">Отменить</button></form>')
    return _page("Демо-касса Connect", body)


@pages.post("/pay/demo/{pid}", response_class=HTMLResponse)
async def demo_submit(pid: str, request: Request):
    raw = (await request.body())[:2048].decode("utf-8", "replace")
    form = {key: v[0] for key, v in parse_qs(raw).items()}
    return await run_in_threadpool(_demo_apply, pid, form.get("k", "")[:64], form.get("action", "")[:8])


def _demo_apply(pid: str, k: str, action: str) -> HTMLResponse:
    from .. import db as dbmod
    from ..events import emit
    with dbmod.SessionLocal() as db:
        p = _demo_payment(db, pid, k)
        if not p or settings.payments_provider != "demo":
            return _page("Платёж не найден", "<h1>Платёж не найден</h1><p>Ссылка недействительна.</p>", 404)
        if p.status == "pending" and action == "pay":
            plus.mark_paid(db, p)
        elif p.status == "pending" and action == "cancel":
            p.status, p.updated_at = "canceled", now()
            emit(db, [p.user_id], "plus.payment", {"payment": plus.payment_dict(db, p, p.user_id)})
        db.commit()
        text = {"succeeded": "Оплата прошла (демо)", "canceled": "Платёж отменён",
                "refunded": "Платёж возвращён"}.get(p.status, "Готово")
        return _page("Connect Plus", _done(text))


@pages.get("/pay/return/{pid}", response_class=HTMLResponse)
def return_page(pid: str):
    return _page("Connect Plus", _done("Проверяем оплату"))
