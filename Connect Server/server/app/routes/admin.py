"""Server administration from the app (1.4, role «admin»): overview, sign-in codes of a server without SMS,
users, sparks / items / roles, sign-in keys. Message contents are end-to-end encrypted and never available here."""
import re
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from .. import loginkeys, shop, sms
from ..config import settings
from ..deps import Ctx, auth
from ..hub import hub
from ..logic import broadcast_profile
from ..models import Chat, Device, LoginKey, Message, Upload, User
from ..util import ApiError, aware, iso, is_plus, new_id, now, pretty_phone
from .misc import _staff, audit

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def server_urls(request: Request) -> list[str]:
    urls = []
    if settings.public_url:
        urls.append(settings.public_url.rstrip("/"))
    base = str(request.base_url).rstrip("/")
    if base not in urls:
        urls.append(base)
    return urls


def _brief(u: User) -> dict:
    return {"id": u.id, "display_name": u.display_name, "tag": u.tag, "role": u.role, "plus": is_plus(u),
            "plus_until": iso(u.plus_until), "sparks": u.sparks or 0, "created_at": iso(u.created_at),
            "last_seen": iso(u.last_seen_at), "online": hub.online(u.id), "key_account": u.phone.startswith("key:"),
            "phone": pretty_phone(u.phone) if u.phone.startswith("+") else None, "deleted": u.deleted_at is not None}


@router.get("/overview")
def overview(ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    db = ctx.db
    day = now() - timedelta(days=1)
    users = db.execute(select(func.count()).select_from(User).where(User.deleted_at.is_(None))).scalar_one()
    online = sum(1 for uid in list(hub.conns.keys()) if hub.online(uid))
    return {"server": {"name": settings.server_name or "Connect", "home": settings.home_mode,
                       "environment": settings.environment, "sms": settings.sms_provider,
                       "codes_visible": settings.sms_provider == "console",
                       "show_code_in_app": settings.otp_show_in_app, "payments": settings.payments_provider},
            "stats": {"users": users, "online": online,
                      "new_users_day": db.execute(select(func.count()).select_from(User).where(
                          User.created_at >= day, User.deleted_at.is_(None))).scalar_one(),
                      "devices": db.execute(select(func.count()).select_from(Device).where(Device.removed_at.is_(None))).scalar_one(),
                      "chats": db.execute(select(func.count()).select_from(Chat).where(Chat.deleted_at.is_(None))).scalar_one(),
                      "messages": db.execute(select(func.count()).select_from(Message).where(Message.kind == "message")).scalar_one(),
                      "messages_day": db.execute(select(func.count()).select_from(Message).where(
                          Message.kind == "message", Message.created_at >= day)).scalar_one(),
                      "files_bytes": db.execute(select(func.coalesce(func.sum(Upload.size), 0)).where(
                          Upload.completed_at.is_not(None))).scalar_one()}}


@router.get("/codes")
def codes(ctx: Ctx = Depends(auth)):
    """Sign-in codes of a server without an SMS provider (codes are shown in its window anyway)."""
    _staff(ctx, admin=True)
    if settings.sms_provider != "console":
        return {"available": False, "codes": []}
    return {"available": True, "codes": [{"phone": pretty_phone(c["phone"]), "code": c["code"],
                                          "expires_in": c["expires_in"]} for c in sms.recent_codes()]}


@router.get("/users")
def users(q: str = Query(default="", max_length=40), ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    stmt = select(User).where(User.deleted_at.is_(None))
    q = q.strip().lstrip("@")
    if q:
        like = f"%{q.lower()}%"
        conds = [User.tag_lower.like(like), func.lower(User.display_name).like(like)]
        # a phone number only when the query looks like one: «borya2024» is a tag, not digits of a number
        if re.fullmatch(r"[\d\s+()\-]+", q):
            digits = re.sub(r"\D", "", q)
            if len(digits) >= 4:
                conds.append(User.phone.like(f"%{digits}%"))
        stmt = stmt.where(or_(*conds))
    rows = ctx.db.execute(stmt.order_by(User.created_at.desc()).limit(50)).scalars().all()
    return {"users": [_brief(u) for u in rows]}


def _user(ctx: Ctx, uid: str) -> User:
    u = ctx.db.get(User, uid)
    if not u or u.deleted_at:
        raise ApiError(404, "not_found", "Пользователь не найден")
    return u


class SparksBody(BaseModel):
    amount: int = Field(ge=-100_000, le=100_000)
    note: str = Field(default="", max_length=100)
    idempotency_key: str = Field(min_length=6, max_length=64)


@router.post("/users/{uid}/sparks")
def give_sparks(uid: str, body: SparksBody, ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    u = _user(ctx, uid)
    if body.amount == 0:
        raise ApiError(400, "bad_amount", "Укажите количество")
    applied = shop.apply(ctx.db, u.id, body.amount, "admin", body.idempotency_key, body.note or "От администратора")
    if applied:
        shop._changed(ctx.db, u)
        audit(ctx.db, ctx.user.id, "sparks.grant", f"{uid}:{body.amount}")
    ctx.db.commit()
    return {"applied": applied, "user": _brief(u)}


class ItemBody(BaseModel):
    item: str = Field(max_length=24)


@router.post("/users/{uid}/items")
def give_item(uid: str, body: ItemBody, ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    u = _user(ctx, uid)
    ids = shop.BUNDLES[body.item][1] if body.item in shop.BUNDLES else [body.item]
    added = [i for i in ids if shop.grant_item(ctx.db, u.id, i, "admin", ctx.user.id)]
    if added:
        shop._changed(ctx.db, u)
    audit(ctx.db, ctx.user.id, "items.grant", f"{uid}:{body.item}")
    ctx.db.commit()
    return {"added": added, "user": _brief(u)}


class RoleBody(BaseModel):
    role: Literal["user", "moderator", "admin"]


@router.post("/users/{uid}/role")
def set_role(uid: str, body: RoleBody, ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    u = _user(ctx, uid)
    if u.id == ctx.user.id and body.role != "admin":
        others = ctx.db.execute(select(func.count()).select_from(User).where(
            User.role == "admin", User.id != u.id, User.deleted_at.is_(None))).scalar_one()
        if not others:
            raise ApiError(409, "last_admin", "Нельзя снять права с последнего администратора")
    u.role = body.role
    broadcast_profile(ctx.db, u)
    audit(ctx.db, ctx.user.id, "role.set", f"{uid}:{body.role}")
    ctx.db.commit()
    return {"user": _brief(u)}


# ---------- sign-in keys ----------
@router.get("/keys")
def keys(ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    rows = ctx.db.execute(select(LoginKey, User).join(User, User.id == LoginKey.user_id)
                          .where(LoginKey.revoked_at.is_(None)).order_by(LoginKey.created_at.desc()).limit(200)).all()
    t = now()
    return {"keys": [{**loginkeys.key_dict(k), "user": {"id": u.id, "display_name": u.display_name, "tag": u.tag}}
                     for k, u in rows if not (k.expires_at and aware(k.expires_at) < t)]}


class NewAccount(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    role: Literal["user", "moderator", "admin"] = "user"


class KeyCreate(BaseModel):
    user_id: str | None = Field(default=None, max_length=36)  # existing account (e.g. yourself, for another device)
    new_account: NewAccount | None = None  # or an account without a phone number (tests, guests, a second admin)
    name: str = Field(default="", max_length=64)


@router.post("/keys")
def create_key(body: KeyCreate, request: Request, ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    if bool(body.user_id) == bool(body.new_account):
        raise ApiError(400, "bad_request", "Укажите аккаунт или данные нового аккаунта")
    if body.new_account:
        import secrets
        u = User(id=new_id(), phone="key:" + secrets.token_hex(8), display_name=body.new_account.name.strip()[:64],
                 bio="", role=body.new_account.role, created_at=now(), event_seq=0)
        ctx.db.add(u)
        ctx.db.flush()
    else:
        u = _user(ctx, body.user_id)
    key, token = loginkeys.create_key(ctx.db, u, body.name or "Ключ из приложения", ctx.user.id)
    audit(ctx.db, ctx.user.id, "key.create", f"{u.id}:{key.id}")
    text = loginkeys.key_file_text(token, server_urls(request), u)
    ctx.db.commit()
    safe = re.sub(r"[^\w\-]+", "_", (u.tag or u.display_name or "account"), flags=re.UNICODE).strip("_")[:40] or "account"
    return {"key": loginkeys.key_dict(key), "user": _brief(u), "file_name": f"Connect-{safe}.connectkey", "file": text}


@router.delete("/keys/{kid}")
def revoke_key(kid: str, ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    k = ctx.db.get(LoginKey, kid)
    if not k:
        raise ApiError(404, "not_found", "Ключ не найден")
    k.revoked_at = k.revoked_at or now()
    audit(ctx.db, ctx.user.id, "key.revoke", kid)
    ctx.db.commit()
    return {"key": loginkeys.key_dict(k)}


class ServerSettings(BaseModel):
    show_code_in_app: bool | None = None


@router.post("/server")
def server_settings(body: ServerSettings, ctx: Ctx = Depends(auth)):
    """Testing switch of a home server: show sign-in codes right in the app (no SMS)."""
    _staff(ctx, admin=True)
    if body.show_code_in_app is not None:
        if settings.environment == "production" or settings.sms_provider != "console":
            raise ApiError(409, "not_allowed", "Доступно только на своём сервере без SMS")
        settings.otp_show_in_app = body.show_code_in_app
        from .. import home
        home.save_runtime_settings()
        audit(ctx.db, ctx.user.id, "server.show_code", str(body.show_code_in_app))
        ctx.db.commit()
    return overview(ctx)
