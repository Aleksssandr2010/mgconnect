import json
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import delete as sa_delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from ..config import settings
from ..deps import Ctx, auth
from ..events import emit, notify_inbox
from ..logic import (active_devices, blocked_either, broadcast_chat, chat_for, member_ids, member_row, message_meta)
from ..models import User, Chat, ChatAttachment, ChatMember, Delivery, Device, Envelope, Message, Pin, Upload
from ..storage import store
from ..util import ApiError, aware, b64d, b64e, limiter, now, sha256_hex

router = APIRouter(prefix="/api/v1", tags=["messages"])


class EnvelopeIn(BaseModel):
    user_id: str = Field(max_length=36)
    device_no: int = Field(ge=1, le=127)
    type: int = Field(ge=1, le=10)
    body: str = Field(max_length=90_000)


class SendBody(BaseModel):
    client_uuid: str = Field(min_length=8, max_length=36)
    kind: Literal["message", "control"] = "message"
    reply_to: int | None = None
    attachment_ids: list[str] = Field(default=[], max_length=10)
    scheduled_for: datetime | None = None
    envelopes: list[EnvelopeIn] = Field(max_length=6500)


def resolve_envelopes(ctx: Ctx, chat_id: int, envs: list[EnvelopeIn]):
    devs = active_devices(ctx.db, member_ids(ctx.db, chat_id))
    expected = {(d.user_id, d.device_no): d for ds in devs.values() for d in ds if d.id != ctx.device.id}
    provided: dict = {}
    for e in envs:
        k = (e.user_id, e.device_no)
        if k in provided:
            raise ApiError(400, "duplicate_envelope", "Повторяющийся адресат")
        provided[k] = e
    missing, extra = expected.keys() - provided.keys(), provided.keys() - expected.keys()
    if missing or extra:
        raise ApiError(409, "devices_mismatch", "Список устройств участников изменился",
                       missing=[{"user_id": u, "device_no": n} for u, n in sorted(missing)],
                       extra=[{"user_id": u, "device_no": n} for u, n in sorted(extra)])
    out = []
    for k, e in provided.items():
        body = b64d(e.body, "envelope", settings.max_message_envelope)
        out.append((expected[k], e.type, body))
    return out


def _payload_hash(chat_id: int, b: SendBody) -> str:
    return sha256_hex(json.dumps({"c": chat_id, "k": b.kind, "r": b.reply_to, "a": b.attachment_ids,
                                  "s": b.scheduled_for.isoformat() if b.scheduled_for else None}, sort_keys=True))


def _direct_rules(ctx: Ctx, chat: Chat, kind: str):
    peer = next((u for u in member_ids(ctx.db, chat.id) if u != ctx.user.id), None)
    peer_user = ctx.db.get(User, peer) if peer else None
    if peer_user and peer_user.deleted_at:
        raise ApiError(410, "peer_deleted", "Аккаунт собеседника удалён")
    if peer and blocked_either(ctx.db, ctx.user.id, peer):
        raise ApiError(403, "cannot_message", "Нельзя отправить сообщение этому пользователю")
    if chat.request_state == "declined" and chat.request_from == ctx.user.id:
        raise ApiError(403, "request_declined", "Пользователь не принимает ваши сообщения")
    if chat.request_state == "pending" and chat.request_from == ctx.user.id and kind == "message":
        sent = ctx.db.execute(select(func.count()).select_from(Message).where(
            Message.chat_id == chat.id, Message.sender_id == ctx.user.id, Message.kind == "message")).scalar_one()
        if sent >= 5:
            raise ApiError(403, "request_pending", "Дождитесь, пока собеседник примет запрос на общение")


def _check_attachments(ctx: Ctx, ids: list[str]):
    for aid in dict.fromkeys(ids):
        up = ctx.db.get(Upload, aid)
        if not up or not up.completed_at:
            raise ApiError(400, "bad_attachment", "Вложение не загружено")
        if up.owner_id != ctx.user.id:
            linked = ctx.db.execute(select(ChatAttachment.chat_id).where(ChatAttachment.attachment_id == aid)).scalars().all()
            if not any(member_row(ctx.db, c, ctx.user.id) for c in linked):
                raise ApiError(403, "bad_attachment", "Нет доступа к вложению")


@router.post("/chats/{chat_id}/messages")
def send(chat_id: int, body: SendBody, ctx: Ctx = Depends(auth)):
    db, me = ctx.db, ctx.user
    phash = _payload_hash(chat_id, body)
    existing = db.execute(select(Message).where(Message.sender_id == me.id, Message.client_uuid == body.client_uuid)).scalar_one_or_none()
    if existing:
        if existing.payload_hash != phash:
            raise ApiError(409, "idempotency_conflict", "Ключ операции уже использован для другого сообщения")
        return {"message": message_meta(existing), "duplicate": True}
    limiter.hit(f"send:{me.id}", 120, 60)
    chat, _ = chat_for(db, chat_id, me.id)
    if chat.type == "direct":
        _direct_rules(ctx, chat, body.kind)
    if body.reply_to is not None:
        target = db.get(Message, body.reply_to)
        if not target or target.chat_id != chat_id or target.kind != "message" or target.seq is None:
            raise ApiError(400, "bad_reply", "Исходное сообщение не найдено")
    _check_attachments(ctx, body.attachment_ids)
    t = now()
    sched = None
    if body.scheduled_for is not None:
        sched = aware(body.scheduled_for)
        if sched < t + timedelta(seconds=10) or sched > t + timedelta(days=365):
            raise ApiError(400, "bad_schedule", "Время отправки: от 10 секунд до года вперёд")
        if body.kind != "message":
            raise ApiError(400, "bad_schedule", "Запланировать можно только сообщение")
    envs = resolve_envelopes(ctx, chat_id, body.envelopes)
    # populate_existing: the chat was loaded (unlocked) above — without it the lock would return that stale copy and
    # two concurrent senders would take the same seq (PostgreSQL answered 409 «conflict»)
    chat = db.execute(select(Chat).where(Chat.id == chat_id).with_for_update().execution_options(populate_existing=True)).scalar_one()
    try:
        msg = Message(chat_id=chat_id, sender_id=me.id, sender_device=ctx.device.device_no, client_uuid=body.client_uuid,
                      payload_hash=phash, kind=body.kind, reply_to=body.reply_to, version=1, created_at=t,
                      attachment_ids=json.dumps(list(dict.fromkeys(body.attachment_ids))),
                      scheduled_for=sched, schedule_state="pending" if sched else None)
        if not sched:
            chat.seq += 1
            msg.seq = chat.seq
        db.add(msg)
        db.flush()
        for dev, typ, data in envs:
            db.add(Envelope(message_id=msg.id, version=1, device_id=dev.id, type=typ, body=data, held=bool(sched)))
        for aid in dict.fromkeys(body.attachment_ids):
            db.add(ChatAttachment(attachment_id=aid, message_id=msg.id, chat_id=chat_id))
            up = db.get(Upload, aid)
            up.expires_at = None  # referenced attachments are retained
        db.flush()
        if sched:
            emit(db, [me.id], "message.scheduled", {"message": message_meta(msg)})
        else:
            deliver_now(db, chat, msg, envs)
            if chat.type == "direct" and chat.request_state == "pending" and chat.request_from != me.id and body.kind == "message":
                chat.request_state, chat.request_from = "accepted", None
                broadcast_chat(db, chat)
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.execute(select(Message).where(Message.sender_id == me.id, Message.client_uuid == body.client_uuid)).scalar_one_or_none()
        if existing and existing.payload_hash == phash:
            return {"message": message_meta(existing), "duplicate": True}
        raise ApiError(409, "conflict", "Конфликт при сохранении, повторите")
    return {"message": message_meta(msg), "duplicate": False}


def deliver_now(db, chat: Chat, msg: Message, envs):
    emit(db, member_ids(db, chat.id), "message.new", {"message": message_meta(msg)})
    for dev, _, _ in envs:
        notify_inbox(db, dev.user_id, dev.id)


class EditBody(BaseModel):
    version: int = Field(ge=2)
    envelopes: list[EnvelopeIn] = Field(max_length=6500)


def _locked_message(ctx: Ctx, mid: int) -> Message:
    msg = ctx.db.execute(select(Message).where(Message.id == mid).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if not msg or not member_row(ctx.db, msg.chat_id, ctx.user.id):
        raise ApiError(404, "not_found", "Сообщение не найдено")
    return msg


@router.post("/messages/{mid}/edit")
def edit(mid: int, body: EditBody, ctx: Ctx = Depends(auth)):
    db = ctx.db
    msg = _locked_message(ctx, mid)
    if msg.sender_id != ctx.user.id or msg.kind != "message":
        raise ApiError(403, "forbidden", "Можно изменять только свои сообщения")
    if msg.deleted_at:
        raise ApiError(410, "deleted", "Сообщение удалено")
    if msg.seq is None:
        raise ApiError(409, "scheduled", "Запланированное сообщение нельзя изменить, отмените и создайте заново")
    if body.version != msg.version + 1:
        raise ApiError(409, "stale_version", "Сообщение уже изменено на другом устройстве", current=msg.version)
    chat = db.get(Chat, msg.chat_id)
    if chat.type == "direct":
        _direct_rules(ctx, chat, "control")
    envs = resolve_envelopes(ctx, msg.chat_id, body.envelopes)
    db.query(Envelope).filter(Envelope.message_id == mid).delete()  # superseded undelivered versions
    for dev, typ, data in envs:
        db.add(Envelope(message_id=mid, version=body.version, device_id=dev.id, type=typ, body=data, held=False))
        notify_inbox(db, dev.user_id, dev.id)
    msg.version, msg.edited_at = body.version, now()
    db.flush()
    emit(db, member_ids(db, msg.chat_id), "message.edited", {"message": message_meta(msg)})
    db.commit()
    return {"message": message_meta(msg)}


def purge_attachments(db, msg: Message):
    ids = json.loads(msg.attachment_ids or "[]")
    db.query(ChatAttachment).filter(ChatAttachment.message_id == msg.id).delete()
    db.flush()
    for aid in ids:
        still = db.execute(select(ChatAttachment).where(ChatAttachment.attachment_id == aid)).first()
        if not still:
            up = db.get(Upload, aid)
            if up:
                store().delete_upload(aid, db)
                db.delete(up)


@router.post("/messages/{mid}/delete")
def delete(mid: int, ctx: Ctx = Depends(auth)):
    db = ctx.db
    msg = _locked_message(ctx, mid)
    chat = db.get(Chat, msg.chat_id)
    me = member_row(db, msg.chat_id, ctx.user.id)
    if msg.sender_id != ctx.user.id and not (chat.type == "group" and me.role in ("owner", "admin")):
        raise ApiError(403, "forbidden", "Можно удалять только свои сообщения")
    if msg.deleted_at:
        return {"message": message_meta(msg)}
    msg.deleted_at, msg.deleted_by = now(), ctx.user.id
    if msg.seq is None:
        msg.schedule_state = "cancelled"
    db.query(Envelope).filter(Envelope.message_id == mid).delete()
    had_pin = db.get(Pin, (msg.chat_id, mid))
    if had_pin:
        db.delete(had_pin)
    purge_attachments(db, msg)
    db.flush()
    if msg.seq is None:
        emit(db, [ctx.user.id], "message.scheduled", {"message": message_meta(msg)})
    else:
        emit(db, member_ids(db, msg.chat_id), "message.deleted", {"message": message_meta(msg), "deleted_by": ctx.user.id})
        if had_pin:
            pins = [p.message_id for p in db.execute(select(Pin).where(Pin.chat_id == msg.chat_id).order_by(Pin.pinned_at)).scalars()]
            emit(db, member_ids(db, msg.chat_id), "pins.updated", {"chat_id": msg.chat_id, "pins": pins})
    db.commit()
    return {"message": message_meta(msg)}


@router.get("/chats/{chat_id}/messages")
def meta(chat_id: int, after_seq: int = 0, limit: int = Query(default=200, le=500), ctx: Ctx = Depends(auth)):
    _, m = chat_for(ctx.db, chat_id, ctx.user.id)
    rows = ctx.db.execute(select(Message).where(Message.chat_id == chat_id, Message.seq > max(after_seq, m.joined_seq))
                          .order_by(Message.seq).limit(limit)).scalars().all()
    return {"messages": [message_meta(x) for x in rows], "has_more": len(rows) == limit}


@router.get("/scheduled")
def scheduled(ctx: Ctx = Depends(auth)):
    rows = ctx.db.execute(select(Message).where(Message.sender_id == ctx.user.id, Message.schedule_state == "pending")
                          .order_by(Message.scheduled_for)).scalars()
    return {"messages": [message_meta(x) for x in rows]}


@router.get("/inbox")
def inbox(limit: int = Query(default=200, le=500), ctx: Ctx = Depends(auth)):
    rows = ctx.db.execute(
        select(Envelope, Message).join(Message, Message.id == Envelope.message_id)
        .join(ChatMember, (ChatMember.chat_id == Message.chat_id) & (ChatMember.user_id == ctx.user.id))
        .where(Envelope.device_id == ctx.device.id, Envelope.held.is_(False), Message.deleted_at.is_(None))
        .order_by(Envelope.id).limit(limit)).all()
    return {"envelopes": [{"id": e.id, "version": e.version, "type": e.type, "body": b64e(e.body), "message": message_meta(m)}
                          for e, m in rows], "has_more": len(rows) == limit}


class AckBody(BaseModel):
    ids: list[int] = Field(max_length=500)


def insert_ignore(db, model, **values) -> bool:
    """INSERT … ON CONFLICT DO NOTHING on PostgreSQL and SQLite. True when this call inserted the row."""
    ins = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = ins(model).values(**values).on_conflict_do_nothing().returning(*model.__table__.primary_key.columns)
    return db.execute(stmt).first() is not None  # RETURNING yields no row when the conflict skipped the insert


@router.post("/inbox/ack")
def ack(body: AckBody, ctx: Ctx = Depends(auth)):
    db = ctx.db
    envs = db.execute(select(Envelope).where(Envelope.id.in_(body.ids), Envelope.device_id == ctx.device.id)).scalars().all()
    if not envs:
        return {"acked": 0}
    msgs = {m.id: m for m in db.execute(select(Message).where(Message.id.in_({e.message_id for e in envs}))).scalars()}
    db.execute(sa_delete(Envelope).where(Envelope.id.in_([e.id for e in envs])), execution_options={"synchronize_session": False})
    receipts = list(dict.fromkeys(msgs[e.message_id] for e in envs if e.message_id in msgs and e.version == 1
                                  and msgs[e.message_id].sender_id != ctx.user.id and msgs[e.message_id].kind == "message"))
    if receipts:
        # the user's other device may acknowledge the same message at the same moment: insert-or-ignore, emit once
        ins = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        t = now()
        stmt = ins(Delivery).values([{"message_id": m.id, "user_id": ctx.user.id, "delivered_at": t} for m in receipts]) \
            .on_conflict_do_nothing().returning(Delivery.message_id)
        inserted = set(db.execute(stmt).scalars())
        for m in receipts:
            if m.id in inserted:
                emit(db, [m.sender_id], "message.delivered", {"chat_id": m.chat_id, "message_id": m.id,
                                                              "seq": m.seq, "user_id": ctx.user.id})
    db.commit()
    return {"acked": len(envs)}


def deliver_scheduled(db) -> int:
    """Server-side delivery of ciphertext prepared in advance. Rights and membership are re-checked now."""
    t = now()
    due = db.execute(select(Message).where(Message.schedule_state == "pending", Message.scheduled_for <= t)
                     .order_by(Message.scheduled_for).limit(100)).scalars().all()
    for msg in due:
        # re-read under a lock: the sender may have cancelled it (deleted) since the list was loaded
        msg = db.execute(select(Message).where(Message.id == msg.id).with_for_update()
                         .execution_options(populate_existing=True)).scalar_one_or_none()
        if not msg or msg.schedule_state != "pending" or msg.deleted_at is not None:
            db.commit()
            continue
        chat = db.execute(select(Chat).where(Chat.id == msg.chat_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
        sender_dev = db.execute(select(Device).where(Device.user_id == msg.sender_id, Device.device_no == msg.sender_device,
                                                     Device.removed_at.is_(None))).scalar_one_or_none()
        ok = chat and not chat.deleted_at and member_row(db, chat.id, msg.sender_id) and sender_dev is not None
        if ok and chat.type == "direct":
            peer = next((u for u in member_ids(db, chat.id) if u != msg.sender_id), None)
            ok = not (peer and blocked_either(db, msg.sender_id, peer)) and not (
                chat.request_state == "declined" and chat.request_from == msg.sender_id)
        if not ok:
            msg.schedule_state = "failed"
            db.query(Envelope).filter(Envelope.message_id == msg.id).delete()
            emit(db, [msg.sender_id], "message.scheduled", {"message": message_meta(msg)})
            db.commit()
            continue
        current = {d.id for ds in active_devices(db, member_ids(db, chat.id)).values() for d in ds}
        envs = db.execute(select(Envelope).where(Envelope.message_id == msg.id)).scalars().all()
        delivered = []
        for e in envs:
            if e.device_id in current:
                e.held = False
                dev = db.get(Device, e.device_id)
                delivered.append((dev, e.type, None))
            else:
                db.delete(e)  # recipient left the chat or device was removed after scheduling
        chat.seq += 1
        msg.seq, msg.created_at, msg.schedule_state = chat.seq, t, "sent"
        db.flush()
        emit(db, [msg.sender_id], "message.scheduled", {"message": message_meta(msg)})
        deliver_now(db, chat, msg, delivered)
        db.commit()
    return len(due)
