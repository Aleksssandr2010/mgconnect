import secrets
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..config import settings
from ..deps import Ctx, auth
from ..events import emit
from ..logic import (blocked_either, broadcast_chat, can_message_new, chat_dict, chat_for, has_blocked, member_ids,
                     member_row, members, personal_pin_limit, require_profile, settings_row, user_public)
from ..models import Chat, ChatMember, ChatSettings, Envelope, Invite, JoinRequest, Message, Pin, User
from ..util import ApiError, aware, check_text, iso, limiter, now

router = APIRouter(prefix="/api/v1", tags=["chats"])


def _lock_chat(ctx: Ctx, chat_id: int) -> Chat:
    return ctx.db.execute(select(Chat).where(Chat.id == chat_id).with_for_update().execution_options(populate_existing=True)).scalar_one()


@router.get("/chats")
def list_chats(ctx: Ctx = Depends(auth)):
    rows = ctx.db.execute(select(Chat).join(ChatMember, ChatMember.chat_id == Chat.id).where(
        ChatMember.user_id == ctx.user.id, Chat.deleted_at.is_(None))).scalars().all()
    return {"chats": [chat_dict(ctx.db, c, ctx.user.id) for c in rows]}


@router.get("/chats/{chat_id}")
def get_chat(chat_id: int, ctx: Ctx = Depends(auth)):
    chat, _ = chat_for(ctx.db, chat_id, ctx.user.id)
    return {"chat": chat_dict(ctx.db, chat, ctx.user.id)}


def _saved(ctx: Ctx) -> Chat:
    db, uid = ctx.db, ctx.user.id
    key = f"s:{uid}"
    chat = db.execute(select(Chat).where(Chat.pair_key == key)).scalar_one_or_none()
    if chat:
        return chat
    chat = Chat(type="saved", title="", pair_key=key, created_by=uid, created_at=now(), seq=0, request_state="accepted")
    db.add(chat)
    db.flush()
    db.add(ChatMember(chat_id=chat.id, user_id=uid, role="owner", joined_at=now(), joined_seq=0))
    db.flush()
    emit(db, [uid], "chat.updated", {"chat": chat_dict(db, chat, uid)})
    return chat


@router.post("/chats/saved")
def saved(ctx: Ctx = Depends(auth)):
    try:
        chat = _saved(ctx)
        ctx.db.commit()
    except IntegrityError:
        ctx.db.rollback()
        chat = ctx.db.execute(select(Chat).where(Chat.pair_key == f"s:{ctx.user.id}")).scalar_one()
    return {"chat": chat_dict(ctx.db, chat, ctx.user.id)}


class DirectBody(BaseModel):
    user_id: str = Field(max_length=36)


@router.post("/chats/direct")
def direct(body: DirectBody, ctx: Ctx = Depends(auth)):
    db, me = ctx.db, ctx.user
    require_profile(me)
    if body.user_id == me.id:
        return saved(ctx)
    target = db.get(User, body.user_id)
    if not target or not target.tag:
        raise ApiError(404, "not_found", "Пользователь не найден")
    a, b = sorted([me.id, target.id])
    key = f"d:{a}:{b}"
    chat = db.execute(select(Chat).where(Chat.pair_key == key)).scalar_one_or_none()
    if chat:
        return {"chat": chat_dict(db, chat, me.id)}
    if blocked_either(db, me.id, target.id):
        raise ApiError(403, "cannot_message", "Нельзя начать чат с этим пользователем")
    can_message_new(db, me, target)
    sent_today = db.execute(select(func.count()).select_from(Chat).where(
        Chat.request_from == me.id, Chat.created_at > now() - timedelta(days=1))).scalar_one()
    if sent_today >= settings.requests_per_day:
        raise ApiError(429, "too_many_requests", "Слишком много новых обращений за сутки")
    t = now()
    try:
        chat = Chat(type="direct", title="", pair_key=key, created_by=me.id, created_at=t, seq=0,
                    request_from=me.id, request_state="pending")
        db.add(chat)
        db.flush()
        for uid in (me.id, target.id):
            db.add(ChatMember(chat_id=chat.id, user_id=uid, role="member", joined_at=t, joined_seq=0))
        db.flush()
        broadcast_chat(db, chat)
        db.commit()
    except IntegrityError:  # concurrent creation: exactly one dialog per pair
        db.rollback()
        chat = db.execute(select(Chat).where(Chat.pair_key == key)).scalar_one()
    return {"chat": chat_dict(db, chat, me.id)}


class GroupBody(BaseModel):
    title: str = Field(max_length=300)
    member_ids: list[str] = Field(default=[], max_length=60)


def _addable(ctx: Ctx, uid: str) -> bool:
    u = ctx.db.get(User, uid)
    return bool(u and u.tag and not has_blocked(ctx.db, uid, ctx.user.id))


@router.post("/chats/group")
def create_group(body: GroupBody, ctx: Ctx = Depends(auth)):
    db, me = ctx.db, ctx.user
    require_profile(me)
    limiter.hit(f"group-create:{me.id}", 30, 86400)
    title = check_text(body.title, "Название", 128)
    if not title:
        raise ApiError(400, "empty_title", "Укажите название группы")
    ids = [i for i in dict.fromkeys(body.member_ids) if i != me.id]
    ok = [i for i in ids if _addable(ctx, i)]
    if len(ok) + 1 > settings.group_limit:
        raise ApiError(400, "group_limit", f"В группе не более {settings.group_limit} участников")
    t = now()
    chat = Chat(type="group", title=title, created_by=me.id, created_at=t, seq=0, request_state="accepted")
    db.add(chat)
    db.flush()
    db.add(ChatMember(chat_id=chat.id, user_id=me.id, role="owner", joined_at=t, joined_seq=0))
    for uid in ok:
        db.add(ChatMember(chat_id=chat.id, user_id=uid, role="member", joined_at=t, joined_seq=0))
    db.flush()
    broadcast_chat(db, chat)
    db.commit()
    return {"chat": chat_dict(db, chat, me.id), "skipped": len(ids) - len(ok)}


def _group_admin(ctx: Ctx, chat_id: int, owner_only=False) -> tuple[Chat, ChatMember]:
    chat, m = chat_for(ctx.db, chat_id, ctx.user.id)
    if chat.type != "group":
        raise ApiError(400, "not_group", "Действие доступно только в группах")
    if m.role not in (("owner",) if owner_only else ("owner", "admin")):
        raise ApiError(403, "forbidden", "Недостаточно прав")
    return chat, m


class TitleBody(BaseModel):
    title: str = Field(max_length=300)


@router.patch("/chats/{chat_id}")
def rename(chat_id: int, body: TitleBody, ctx: Ctx = Depends(auth)):
    chat, _ = _group_admin(ctx, chat_id)
    title = check_text(body.title, "Название", 128)
    if not title:
        raise ApiError(400, "empty_title", "Укажите название группы")
    chat.title = title
    broadcast_chat(ctx.db, chat)
    ctx.db.commit()
    return {"chat": chat_dict(ctx.db, chat, ctx.user.id)}


class MembersBody(BaseModel):
    user_ids: list[str] = Field(max_length=60)


def _add_members(ctx: Ctx, chat: Chat, ids: list[str]) -> int:
    db = ctx.db
    current = set(member_ids(db, chat.id))
    new = [i for i in dict.fromkeys(ids) if i not in current and _addable(ctx, i)]
    if len(current) + len(new) > settings.group_limit:
        raise ApiError(400, "group_limit", f"В группе не более {settings.group_limit} участников")
    for uid in new:
        db.add(ChatMember(chat_id=chat.id, user_id=uid, role="member", joined_at=now(), joined_seq=chat.seq))
        db.query(JoinRequest).filter(JoinRequest.chat_id == chat.id, JoinRequest.user_id == uid).delete()
    db.flush()
    return len(new)


@router.post("/chats/{chat_id}/members")
def add_members(chat_id: int, body: MembersBody, ctx: Ctx = Depends(auth)):
    _group_admin(ctx, chat_id)
    chat = _lock_chat(ctx, chat_id)
    added = _add_members(ctx, chat, body.user_ids)
    broadcast_chat(ctx.db, chat)
    ctx.db.commit()
    return {"chat": chat_dict(ctx.db, chat, ctx.user.id), "added": added, "skipped": len(body.user_ids) - added}


def _drop_member(ctx: Ctx, chat: Chat, uid: str):
    db = ctx.db
    m = member_row(db, chat.id, uid)
    db.delete(m)
    db.query(ChatSettings).filter(ChatSettings.chat_id == chat.id, ChatSettings.user_id == uid).delete()
    # Access revocation: undelivered ciphertext for removed member's devices is withdrawn.
    from ..models import Device
    dev_ids = select(Device.id).where(Device.user_id == uid)
    msg_ids = select(Message.id).where(Message.chat_id == chat.id)
    db.query(Envelope).filter(Envelope.device_id.in_(dev_ids), Envelope.message_id.in_(msg_ids)).delete(synchronize_session=False)
    db.flush()
    emit(db, [uid], "chat.removed", {"chat_id": chat.id})


@router.delete("/chats/{chat_id}/members/{user_id}")
def remove_member(chat_id: int, user_id: str, ctx: Ctx = Depends(auth)):
    if user_id == ctx.user.id:
        return leave(chat_id, ctx)
    chat, me = _group_admin(ctx, chat_id)
    chat = _lock_chat(ctx, chat_id)
    target = member_row(ctx.db, chat_id, user_id)
    if not target:
        raise ApiError(404, "not_found", "Участник не найден")
    if target.role == "owner" or (target.role == "admin" and me.role != "owner"):
        raise ApiError(403, "forbidden", "Недостаточно прав")
    _drop_member(ctx, chat, user_id)
    broadcast_chat(ctx.db, chat)
    ctx.db.commit()
    return {"chat": chat_dict(ctx.db, chat, ctx.user.id)}


class RoleBody(BaseModel):
    role: Literal["admin", "member"]


@router.post("/chats/{chat_id}/members/{user_id}/role")
def set_role(chat_id: int, user_id: str, body: RoleBody, ctx: Ctx = Depends(auth)):
    chat, _ = _group_admin(ctx, chat_id, owner_only=True)
    target = member_row(ctx.db, chat_id, user_id)
    if not target or target.role == "owner":
        raise ApiError(400, "bad_target", "Нельзя изменить роль этого участника")
    target.role = body.role
    broadcast_chat(ctx.db, chat)
    ctx.db.commit()
    return {"chat": chat_dict(ctx.db, chat, ctx.user.id)}


class TransferBody(BaseModel):
    user_id: str


@router.post("/chats/{chat_id}/transfer-ownership")
def transfer(chat_id: int, body: TransferBody, ctx: Ctx = Depends(auth)):
    _group_admin(ctx, chat_id, owner_only=True)
    chat = _lock_chat(ctx, chat_id)
    me = member_row(ctx.db, chat_id, ctx.user.id)
    target = member_row(ctx.db, chat_id, body.user_id)
    if not target or target.user_id == ctx.user.id or me.role != "owner":
        raise ApiError(400, "bad_target", "Выберите другого участника группы")
    me.role, target.role = "admin", "owner"  # one transaction: exactly one owner at any time
    broadcast_chat(ctx.db, chat)
    ctx.db.commit()
    return {"chat": chat_dict(ctx.db, chat, ctx.user.id)}


@router.post("/chats/{chat_id}/leave")
def leave(chat_id: int, ctx: Ctx = Depends(auth)):
    chat, me = chat_for(ctx.db, chat_id, ctx.user.id)
    if chat.type != "group":
        raise ApiError(400, "not_group", "Из личного чата нельзя выйти — его можно архивировать или заблокировать собеседника")
    chat = _lock_chat(ctx, chat_id)
    if me.role == "owner":
        if len(members(ctx.db, chat_id)) > 1:
            raise ApiError(409, "transfer_first", "Сначала передайте владение группой")
        raise ApiError(409, "delete_instead", "Вы последний участник: удалите группу")
    _drop_member(ctx, chat, ctx.user.id)
    broadcast_chat(ctx.db, chat)
    ctx.db.commit()
    return {"ok": True}


@router.delete("/chats/{chat_id}")
def delete_group(chat_id: int, ctx: Ctx = Depends(auth)):
    chat, me = _group_admin(ctx, chat_id, owner_only=True)
    if len(members(ctx.db, chat_id)) > 1:
        raise ApiError(409, "transfer_first", "Группу можно удалить, когда в ней остался только владелец")
    chat.deleted_at = now()
    _drop_member(ctx, chat, ctx.user.id)
    ctx.db.commit()
    return {"ok": True}


@router.post("/chats/{chat_id}/accept")
def accept(chat_id: int, ctx: Ctx = Depends(auth)):
    chat, _ = chat_for(ctx.db, chat_id, ctx.user.id)
    if chat.type == "direct" and chat.request_state != "accepted" and chat.request_from != ctx.user.id:
        chat.request_state, chat.request_from = "accepted", None
        broadcast_chat(ctx.db, chat)
        ctx.db.commit()
    return {"chat": chat_dict(ctx.db, chat, ctx.user.id)}


@router.post("/chats/{chat_id}/decline")
def decline(chat_id: int, ctx: Ctx = Depends(auth)):
    chat, _ = chat_for(ctx.db, chat_id, ctx.user.id)
    if chat.type != "direct" or chat.request_state != "pending" or chat.request_from == ctx.user.id:
        raise ApiError(400, "not_request", "Это не входящий запрос")
    chat.request_state, chat.declined_at = "declined", now()
    s = settings_row(ctx.db, ctx.user.id, chat_id)
    s.archived = True
    broadcast_chat(ctx.db, chat)
    ctx.db.commit()
    return {"chat": chat_dict(ctx.db, chat, ctx.user.id)}


class SettingsBody(BaseModel):
    archived: bool | None = None
    keep_archived: bool | None = None
    muted_until: datetime | None = None
    unmute: bool | None = None
    sound: bool | None = None
    preview: bool | None = None
    mentions_only: bool | None = None
    pinned: bool | None = None


@router.patch("/chats/{chat_id}/settings")
def chat_settings(chat_id: int, body: SettingsBody, ctx: Ctx = Depends(auth)):
    db = ctx.db
    chat_for(db, chat_id, ctx.user.id)
    db.execute(select(User).where(User.id == ctx.user.id).with_for_update())  # serialise quota checks per user
    s = settings_row(db, ctx.user.id, chat_id)
    for f in ("archived", "keep_archived", "sound", "preview", "mentions_only"):
        v = getattr(body, f)
        if v is not None:
            setattr(s, f, v)
    if body.unmute:
        s.muted_until = None
    elif body.muted_until is not None:
        s.muted_until = body.muted_until
    if body.pinned is True and not s.pinned_at:
        count = db.execute(select(func.count()).select_from(ChatSettings).where(
            ChatSettings.user_id == ctx.user.id, ChatSettings.pinned_at.is_not(None))).scalar_one()
        limit = personal_pin_limit(ctx.user)
        if count >= limit:
            raise ApiError(409, "pin_limit", f"Можно закрепить не более {limit} чатов" +
                           ("" if limit == settings.personal_pins_plus else " (20 с Connect Plus)"))
        s.pinned_at = now()
    elif body.pinned is False:
        s.pinned_at = None
    chat = db.get(Chat, chat_id)
    emit(db, [ctx.user.id], "chat.updated", {"chat": chat_dict(db, chat, ctx.user.id)})
    db.commit()
    return {"chat": chat_dict(db, chat, ctx.user.id)}


class ReadBody(BaseModel):
    seq: int = Field(ge=0)


@router.post("/chats/{chat_id}/read")
def mark_read(chat_id: int, body: ReadBody, ctx: Ctx = Depends(auth)):
    db = ctx.db
    chat, _ = chat_for(db, chat_id, ctx.user.id)
    s = settings_row(db, ctx.user.id, chat_id)
    seq = min(body.seq, chat.seq)
    if seq <= s.last_read_seq:
        return {"ok": True, "seq": s.last_read_seq}
    s.last_read_seq = seq
    payload = {"chat_id": chat_id, "user_id": ctx.user.id, "seq": seq}
    targets = [ctx.user.id]
    if ctx.user.read_receipts:
        for uid in member_ids(db, chat_id):
            u = db.get(User, uid)
            if uid != ctx.user.id and u and u.read_receipts:
                targets.append(uid)
    emit(db, targets, "chat.read", payload)
    db.commit()
    return {"ok": True, "seq": seq}


class PinBody(BaseModel):
    message_id: int


def _pin_rights(ctx: Ctx, chat_id: int) -> Chat:
    chat, m = chat_for(ctx.db, chat_id, ctx.user.id)
    if chat.type == "group" and m.role not in ("owner", "admin"):
        raise ApiError(403, "forbidden", "Закреплять сообщения могут владелец и администраторы")
    return chat


def _emit_pins(ctx: Ctx, chat: Chat):
    pins = [p.message_id for p in ctx.db.execute(select(Pin).where(Pin.chat_id == chat.id).order_by(Pin.pinned_at)).scalars()]
    emit(ctx.db, member_ids(ctx.db, chat.id), "pins.updated", {"chat_id": chat.id, "pins": pins})
    return pins


@router.post("/chats/{chat_id}/pins")
def pin(chat_id: int, body: PinBody, ctx: Ctx = Depends(auth)):
    _pin_rights(ctx, chat_id)
    chat = _lock_chat(ctx, chat_id)
    msg = ctx.db.get(Message, body.message_id)
    if not msg or msg.chat_id != chat_id or msg.deleted_at or msg.seq is None or msg.kind != "message":
        raise ApiError(404, "not_found", "Сообщение не найдено")
    if ctx.db.get(Pin, (chat_id, msg.id)):
        return {"pins": _emit_pins(ctx, chat)}
    count = ctx.db.execute(select(func.count()).select_from(Pin).where(Pin.chat_id == chat_id)).scalar_one()
    if count >= settings.chat_pins_limit:
        raise ApiError(409, "pin_limit", f"В чате можно закрепить не более {settings.chat_pins_limit} сообщений")
    ctx.db.add(Pin(chat_id=chat_id, message_id=msg.id, pinned_by=ctx.user.id, pinned_at=now()))
    ctx.db.flush()
    pins = _emit_pins(ctx, chat)
    ctx.db.commit()
    return {"pins": pins}


@router.delete("/chats/{chat_id}/pins/{message_id}")
def unpin(chat_id: int, message_id: int, ctx: Ctx = Depends(auth)):
    chat = _pin_rights(ctx, chat_id)
    p = ctx.db.get(Pin, (chat_id, message_id))
    if p:
        ctx.db.delete(p)
        ctx.db.flush()
    pins = _emit_pins(ctx, chat)
    ctx.db.commit()
    return {"pins": pins}


# ---------- invites ----------
class InviteBody(BaseModel):
    expires_in_hours: int | None = Field(default=None, ge=1, le=24 * 365)
    max_uses: int | None = Field(default=None, ge=1, le=1000)
    requires_approval: bool = False


def _invite_dict(i: Invite) -> dict:
    return {"id": i.id, "token": i.token, "created_at": iso(i.created_at), "expires_at": iso(i.expires_at),
            "max_uses": i.max_uses, "uses": i.uses, "requires_approval": i.requires_approval,
            "revoked": i.revoked_at is not None}


@router.post("/chats/{chat_id}/invites")
def create_invite(chat_id: int, body: InviteBody, ctx: Ctx = Depends(auth)):
    _group_admin(ctx, chat_id)
    t = now()
    inv = Invite(chat_id=chat_id, token=secrets.token_urlsafe(12), created_by=ctx.user.id, created_at=t,
                 expires_at=t + timedelta(hours=body.expires_in_hours) if body.expires_in_hours else None,
                 max_uses=body.max_uses, uses=0, requires_approval=body.requires_approval)
    ctx.db.add(inv)
    ctx.db.commit()
    return {"invite": _invite_dict(inv)}


@router.get("/chats/{chat_id}/invites")
def list_invites(chat_id: int, ctx: Ctx = Depends(auth)):
    _group_admin(ctx, chat_id)
    rows = ctx.db.execute(select(Invite).where(Invite.chat_id == chat_id).order_by(Invite.created_at.desc())).scalars()
    return {"invites": [_invite_dict(i) for i in rows]}


@router.delete("/chats/{chat_id}/invites/{invite_id}")
def revoke_invite(chat_id: int, invite_id: int, ctx: Ctx = Depends(auth)):
    _group_admin(ctx, chat_id)
    inv = ctx.db.get(Invite, invite_id)
    if not inv or inv.chat_id != chat_id:
        raise ApiError(404, "not_found", "Приглашение не найдено")
    inv.revoked_at = now()
    ctx.db.commit()
    return {"invite": _invite_dict(inv)}


def _valid_invite(ctx: Ctx, token: str) -> tuple[Invite, Chat]:
    limiter.hit(f"invite:{ctx.user.id}", 60, 3600)
    inv = ctx.db.execute(select(Invite).where(Invite.token == token)).scalar_one_or_none()
    chat = ctx.db.get(Chat, inv.chat_id) if inv else None
    if (not inv or not chat or chat.deleted_at or inv.revoked_at or (inv.expires_at and aware(inv.expires_at) < now())
            or (inv.max_uses is not None and inv.uses >= inv.max_uses)):
        raise ApiError(404, "invite_invalid", "Приглашение недействительно или истекло")
    return inv, chat


@router.get("/invites/{token}")
def preview_invite(token: str, ctx: Ctx = Depends(auth)):
    inv, chat = _valid_invite(ctx, token)
    return {"title": chat.title, "members": len(members(ctx.db, chat.id)), "requires_approval": inv.requires_approval,
            "chat_id": chat.id if member_row(ctx.db, chat.id, ctx.user.id) else None}


@router.post("/invites/{token}/join")
def join_invite(token: str, ctx: Ctx = Depends(auth)):
    require_profile(ctx.user)
    inv, chat = _valid_invite(ctx, token)
    if member_row(ctx.db, chat.id, ctx.user.id):
        return {"status": "member", "chat": chat_dict(ctx.db, chat, ctx.user.id)}
    if inv.requires_approval:
        if not ctx.db.get(JoinRequest, (chat.id, ctx.user.id)):
            ctx.db.add(JoinRequest(chat_id=chat.id, user_id=ctx.user.id, invite_id=inv.id, created_at=now()))
            admins = [m.user_id for m in members(ctx.db, chat.id) if m.role in ("owner", "admin")]
            ctx.db.flush()
            emit(ctx.db, admins, "chat.join_request", {"chat_id": chat.id, "user": user_public(ctx.user, None)})
        ctx.db.commit()
        return {"status": "pending"}
    chat = _lock_chat(ctx, chat.id)
    if not _add_members(ctx, chat, [ctx.user.id]):
        raise ApiError(403, "cannot_join", "Не удалось вступить в группу")
    inv.uses += 1
    broadcast_chat(ctx.db, chat)
    ctx.db.commit()
    return {"status": "joined", "chat": chat_dict(ctx.db, chat, ctx.user.id)}


@router.get("/chats/{chat_id}/join-requests")
def join_requests(chat_id: int, ctx: Ctx = Depends(auth)):
    _group_admin(ctx, chat_id)
    rows = ctx.db.execute(select(JoinRequest).where(JoinRequest.chat_id == chat_id)).scalars()
    out = []
    for r in rows:
        u = ctx.db.get(User, r.user_id)
        if u:
            out.append({"user": user_public(u, ctx.user), "created_at": iso(r.created_at)})
    return {"requests": out}


class DecisionBody(BaseModel):
    approve: bool


@router.post("/chats/{chat_id}/join-requests/{user_id}")
def decide_join(chat_id: int, user_id: str, body: DecisionBody, ctx: Ctx = Depends(auth)):
    _group_admin(ctx, chat_id)
    chat = _lock_chat(ctx, chat_id)
    req = ctx.db.get(JoinRequest, (chat_id, user_id))
    if not req:
        raise ApiError(404, "not_found", "Заявка не найдена")
    if body.approve:
        inv = ctx.db.get(Invite, req.invite_id)
        if _add_members(ctx, chat, [user_id]) and inv:
            inv.uses += 1
        broadcast_chat(ctx.db, chat)
    ctx.db.query(JoinRequest).filter(JoinRequest.chat_id == chat_id, JoinRequest.user_id == user_id).delete()
    ctx.db.commit()
    return {"ok": True}
