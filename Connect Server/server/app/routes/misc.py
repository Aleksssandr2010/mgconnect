import base64
import hashlib
import hmac
import json
import time
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..config import settings
from ..deps import Ctx, auth
from ..events import emit
from ..logic import chat_dict, chat_for, member_row
from ..metrics import metrics
from ..models import AuditLog, Block, Chat, Envelope, Folder, Report, Upload, User
from ..util import ApiError, iso, limiter, now

router = APIRouter(prefix="/api/v1", tags=["misc"])
API_VERSION = 1


@router.get("/meta")
def meta():
    return {"name": "Connect", "api_version": API_VERSION, "crypto_version": 1, "environment": settings.environment,
            "test_mode": settings.sms_provider == "test", "min_client_build": settings.min_client_build,
            "capabilities": ["e2ee.libsignal.pqxdh", "sas.emoji7", "attachments.chunked", "scheduled.server",
                             "calls.webrtc.audio", "invites", "folders", "reports", "plus.entitlements",
                             "plus.payments", "account.delete", "profile.card", "auth.key", "shop.sparks", "admin.app"],
            "server_name": settings.server_name or None, "home": settings.home_mode,
            "limits": {"message_chars": 4000, "attachment_bytes": settings.max_attachment_plain,
                       "group_members": settings.group_limit, "chat_pins": settings.chat_pins_limit,
                       "personal_pins_free": settings.personal_pins_free, "personal_pins_plus": settings.personal_pins_plus},
            "payments": {"provider": settings.payments_provider, "demo": settings.payments_provider == "demo"}}


# ---------- folders ----------
class FolderIn(BaseModel):
    name: str = Field(min_length=1, max_length=32)
    chat_ids: list[int] = Field(default=[], max_length=500)


class FoldersBody(BaseModel):
    folders: list[FolderIn] = Field(max_length=30)


def _folders(ctx: Ctx):
    rows = ctx.db.execute(select(Folder).where(Folder.user_id == ctx.user.id).order_by(Folder.position)).scalars()
    return [{"id": f.id, "name": f.name, "chat_ids": json.loads(f.chat_ids)} for f in rows]


@router.get("/folders")
def get_folders(ctx: Ctx = Depends(auth)):
    return {"folders": _folders(ctx)}


@router.put("/folders")
def put_folders(body: FoldersBody, ctx: Ctx = Depends(auth)):
    db = ctx.db
    db.query(Folder).filter(Folder.user_id == ctx.user.id).delete()
    for i, f in enumerate(body.folders):
        ids = [c for c in dict.fromkeys(f.chat_ids) if member_row(db, c, ctx.user.id)]
        db.add(Folder(user_id=ctx.user.id, name=f.name.strip()[:32], position=i, chat_ids=json.dumps(ids)))
    db.flush()
    out = _folders(ctx)
    emit(db, [ctx.user.id], "folders.updated", {"folders": out})
    db.commit()
    return {"folders": out}


# ---------- blocks ----------
class BlockBody(BaseModel):
    user_id: str


def _blocks(ctx):
    return list(ctx.db.execute(select(Block.blocked_id).where(Block.blocker_id == ctx.user.id)).scalars())


def _direct_with(ctx: Ctx, other: str):
    a, b = sorted([ctx.user.id, other])
    return ctx.db.execute(select(Chat).where(Chat.pair_key == f"d:{a}:{b}")).scalar_one_or_none()


@router.get("/blocks")
def get_blocks(ctx: Ctx = Depends(auth)):
    return {"blocks": _blocks(ctx)}


@router.post("/blocks")
def add_block(body: BlockBody, ctx: Ctx = Depends(auth)):
    if body.user_id == ctx.user.id or not ctx.db.get(User, body.user_id):
        raise ApiError(400, "bad_target", "Нельзя заблокировать этого пользователя")
    if not ctx.db.get(Block, (ctx.user.id, body.user_id)):
        ctx.db.add(Block(blocker_id=ctx.user.id, blocked_id=body.user_id, created_at=now()))
        ctx.db.flush()
    emit(ctx.db, [ctx.user.id], "blocks.updated", {"blocks": _blocks(ctx)})
    chat = _direct_with(ctx, body.user_id)
    if chat:
        emit(ctx.db, [ctx.user.id], "chat.updated", {"chat": chat_dict(ctx.db, chat, ctx.user.id)})
    ctx.db.commit()
    return {"blocks": _blocks(ctx)}


@router.delete("/blocks/{user_id}")
def remove_block(user_id: str, ctx: Ctx = Depends(auth)):
    b = ctx.db.get(Block, (ctx.user.id, user_id))
    if b:
        ctx.db.delete(b)
        ctx.db.flush()
    emit(ctx.db, [ctx.user.id], "blocks.updated", {"blocks": _blocks(ctx)})
    chat = _direct_with(ctx, user_id)
    if chat:
        emit(ctx.db, [ctx.user.id], "chat.updated", {"chat": chat_dict(ctx.db, chat, ctx.user.id)})
    ctx.db.commit()
    return {"blocks": _blocks(ctx)}


# ---------- reports (user-disclosed content only) ----------
class DisclosedMessage(BaseModel):
    message_id: int
    sender_id: str = Field(max_length=36)
    text: str = Field(default="", max_length=4000)
    sent_at: str | None = Field(default=None, max_length=40)
    type: str = Field(default="text", max_length=16)


class ReportBody(BaseModel):
    chat_id: int
    reason: Literal["spam", "abuse", "fraud", "violence", "illegal", "other"]
    comment: str = Field(default="", max_length=1000)
    messages: list[DisclosedMessage] = Field(default=[], max_length=50)
    reported_user_id: str | None = None
    confirm_disclosure: bool


@router.post("/reports")
def report(body: ReportBody, ctx: Ctx = Depends(auth)):
    if not body.confirm_disclosure:
        raise ApiError(400, "confirm_required", "Подтвердите отправку выбранных сообщений")
    limiter.hit(f"report:{ctx.user.id}", 20, 86400)
    chat_for(ctx.db, body.chat_id, ctx.user.id)
    r = Report(reporter_id=ctx.user.id, chat_id=body.chat_id, reported_user_id=body.reported_user_id, reason=body.reason,
               comment=body.comment, disclosed=json.dumps([m.model_dump() for m in body.messages], ensure_ascii=False),
               created_at=now(), status="open")
    ctx.db.add(r)
    ctx.db.commit()
    return {"report_id": r.id}


# ---------- calls: ICE configuration ----------
@router.get("/calls/ice")
def ice(ctx: Ctx = Depends(auth)):
    servers = [{"urls": [u.strip() for u in settings.stun_urls.split(",") if u.strip()]}]
    if settings.turn_urls:
        urls = [u.strip() for u in settings.turn_urls.split(",") if u.strip()]
        if settings.turn_secret:  # coturn REST API credentials, short-lived
            username = f"{int(time.time()) + 3600}:{ctx.user.id}"
            pwd = base64.b64encode(hmac.new(settings.turn_secret.encode(), username.encode(), hashlib.sha1).digest()).decode()
            servers.append({"urls": urls, "username": username, "credential": pwd})
        elif settings.turn_username:
            servers.append({"urls": urls, "username": settings.turn_username, "credential": settings.turn_password})
    return {"ice_servers": servers, "relay_available": bool(settings.turn_urls)}


# ---------- service roles ----------
def _staff(ctx: Ctx, admin=False):
    if ctx.user.role not in (("admin",) if admin else ("admin", "moderator")):
        raise ApiError(403, "forbidden", "Недостаточно прав")


def audit(db, actor, action, target=""):
    db.add(AuditLog(actor_id=actor, action=action, target=str(target)[:128], created_at=now()))


@router.get("/admin/reports")
def admin_reports(status: str = "open", ctx: Ctx = Depends(auth)):
    _staff(ctx)
    audit(ctx.db, ctx.user.id, "reports.list", status)
    rows = ctx.db.execute(select(Report).where(Report.status == status).order_by(Report.created_at).limit(100)).scalars().all()
    ctx.db.commit()
    return {"reports": [{"id": r.id, "reason": r.reason, "comment": r.comment, "chat_id": r.chat_id,
                         "reported_user_id": r.reported_user_id, "messages": json.loads(r.disclosed),
                         "created_at": iso(r.created_at), "status": r.status} for r in rows]}


class Resolve(BaseModel):
    resolution: str = Field(max_length=500)


@router.post("/admin/reports/{rid}/resolve")
def resolve(rid: int, body: Resolve, ctx: Ctx = Depends(auth)):
    _staff(ctx)
    r = ctx.db.get(Report, rid)
    if not r:
        raise ApiError(404, "not_found", "Жалоба не найдена")
    r.status, r.resolution, r.handled_by, r.handled_at = "resolved", body.resolution, ctx.user.id, now()
    audit(ctx.db, ctx.user.id, "reports.resolve", rid)
    ctx.db.commit()
    return {"ok": True}


class PlusBody(BaseModel):
    days: int = Field(ge=-3650, le=3650)
    idempotency_key: str = Field(min_length=6, max_length=64)


def grant_plus(db, user: User, days: int, source: str, key: str) -> bool:
    from ..plus import add_grant
    return add_grant(db, user, days, source, key)  # repeated key: no double extension


@router.post("/admin/users/{uid}/plus")
def admin_plus(uid: str, body: PlusBody, ctx: Ctx = Depends(auth)):
    _staff(ctx, admin=True)
    u = ctx.db.get(User, uid)
    if not u:
        raise ApiError(404, "not_found", "Пользователь не найден")
    applied = grant_plus(ctx.db, u, body.days, "admin", body.idempotency_key)
    audit(ctx.db, ctx.user.id, "plus.grant", f"{uid}:{body.days}")
    ctx.db.commit()
    from .admin import _brief
    return {"applied": applied, "plus_until": iso(u.plus_until), "user": _brief(u)}


@router.get("/metrics", include_in_schema=False)
def prom(request: Request):
    if not settings.metrics_token or request.headers.get("authorization") != f"Bearer {settings.metrics_token}":
        raise ApiError(404, "not_found", "Не найдено")
    from .. import db as dbmod
    with dbmod.SessionLocal() as db:
        gauges = {"connect_pending_envelopes": db.execute(select(func.count()).select_from(Envelope)).scalar_one(),
                  "connect_incomplete_uploads": db.execute(select(func.count()).select_from(Upload).where(Upload.completed_at.is_(None))).scalar_one(),
                  "connect_users": db.execute(select(func.count()).select_from(User)).scalar_one()}
    return Response(metrics.render(gauges), media_type="text/plain; version=0.0.4")
