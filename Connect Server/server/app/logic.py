"""Shared domain helpers: access checks, serialisation with server-side privacy, device sets."""
import json

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from .focus import focus_settings, public_focus
from .config import settings
from .hub import hub
from .models import Block, Chat, ChatMember, ChatSettings, Device, Message, Pin, User
from .util import ApiError, aware, iso, is_plus, now, pretty_phone


PROFILE_COLORS = ("sun", "orange", "coral", "berry", "violet", "ocean", "sky", "mint", "forest", "graphite")
AVATAR_FRAMES = ("sunrise", "neon", "gold", "confetti", "leaf", "ring")


def active_status(u: User) -> dict | None:
    if not (u.status_emoji or u.status_text):
        return None
    if u.status_until and aware(u.status_until) <= now():
        return None
    return {"emoji": u.status_emoji, "text": u.status_text, "until": iso(u.status_until)}


def user_public(u: User, viewer: User | None) -> dict:
    if u.deleted_at:
        return {"id": u.id, "tag": None, "display_name": "Удалённый аккаунт", "bio": "", "avatar_version": 0,
                "avatar_mime": None, "avatar_animated": False, "banner_version": 0, "plus": False, "deleted": True,
                "online": None, "last_seen": None, "focus": None, "profile_color": None, "status": None,
                "avatar_frame": None, "deco": None, "nameplate": None, "profile_fx": None}
    plus = is_plus(u)
    animated = bool(u.avatar and u.avatar_mime == "image/gif")
    d = {"id": u.id, "tag": u.tag, "display_name": u.display_name, "bio": u.bio,
         "avatar_version": u.avatar_version if u.avatar else 0,
         # an animated avatar is a Plus feature: without Plus the server serves its first frame as JPEG
         "avatar_mime": ("image/gif" if plus else "image/jpeg") if animated else (u.avatar_mime if u.avatar else None),
         "avatar_animated": animated and plus,
         "banner_version": u.banner_version if (u.banner and plus) else 0, "plus": plus, "deleted": False,
         "profile_color": u.profile_color, "status": active_status(u),
         "avatar_frame": u.avatar_frame if plus else None,
         # «Лавка» (1.4): equipped cosmetics; the server only lets owners equip them (see app/shop.py)
         "deco": u.deco, "nameplate": u.nameplate, "profile_fx": u.profile_fx}
    is_self = viewer is not None and viewer.id == u.id
    if (is_self or u.phone_visibility == "everyone") and u.phone.startswith("+"):  # key-file accounts have no number
        d["phone"] = pretty_phone(u.phone)
    # Reciprocal last-seen privacy is enforced here, not in the client UI.
    if is_self or (u.last_seen_visibility == "everyone" and (viewer is None or viewer.last_seen_visibility == "everyone")):
        d["online"] = hub.online(u.id)
        d["last_seen"] = iso(u.last_seen_at)
    else:
        d["online"] = None
        d["last_seen"] = None
    d["focus"] = public_focus(u, viewer)
    return d


def broadcast_profile(db: Session, u: User) -> None:
    """Profile/Plus change: the owner's devices get me.updated, everyone sharing a chat gets user.updated."""
    from .events import emit
    emit(db, [u.id], "me.updated", {"me": me_dict(u)})
    for other in related_users(db, u.id) - {u.id}:
        emit(db, [other], "user.updated", {"user": user_public(u, db.get(User, other))})


def me_dict(u: User) -> dict:
    d = user_public(u, u)
    d.update({"phone_e164": u.phone if u.phone.startswith("+") else "", "key_account": u.phone.startswith("key:"),
              "sparks": u.sparks or 0, "phone_visibility": u.phone_visibility, "phone_discoverable": u.phone_discoverable,
              "last_seen_visibility": u.last_seen_visibility, "read_receipts": u.read_receipts, "new_chats": u.new_chats,
              # «only from Plus» works while the owner has Plus; after expiry it pauses (stored value is kept)
              "new_chats_effective": u.new_chats if (u.new_chats != "plus_only" or is_plus(u)) else "everyone",
              "plus_until": iso(u.plus_until), "role": u.role, "profile_complete": bool(u.tag and u.display_name),
              "limits": {"personal_pins": settings.personal_pins_plus if is_plus(u) else settings.personal_pins_free,
                         "chat_pins": settings.chat_pins_limit, "group_members": settings.group_limit,
                         "message_chars": 4000, "attachment_bytes": settings.max_attachment_plain,
                         "storage_quota": settings.user_storage_quota},
              "focus_settings": focus_settings(u)})
    return d


def member_row(db: Session, chat_id: int, uid: str) -> ChatMember | None:
    return db.get(ChatMember, (chat_id, uid))


def chat_for(db: Session, chat_id: int, uid: str) -> tuple[Chat, ChatMember]:
    chat = db.get(Chat, chat_id)
    m = member_row(db, chat_id, uid) if chat else None
    if not chat or chat.deleted_at or not m:
        raise ApiError(404, "not_found", "Чат не найден")
    return chat, m


def members(db: Session, chat_id: int) -> list[ChatMember]:
    return list(db.execute(select(ChatMember).where(ChatMember.chat_id == chat_id)).scalars())


def member_ids(db: Session, chat_id: int) -> list[str]:
    return [m.user_id for m in members(db, chat_id)]


def settings_row(db: Session, uid: str, chat_id: int) -> ChatSettings:
    s = db.get(ChatSettings, (uid, chat_id))
    if not s:
        s = ChatSettings(user_id=uid, chat_id=chat_id, archived=False, keep_archived=False, sound=True, preview=True,
                         mentions_only=False, last_read_seq=0)
        db.add(s)
        db.flush()
    return s


def related_users(db: Session, uid: str) -> set[str]:
    mine = select(ChatMember.chat_id).where(ChatMember.user_id == uid)
    rows = db.execute(select(ChatMember.user_id).where(ChatMember.chat_id.in_(mine))).scalars()
    return set(rows) | {uid}


def blocked_either(db: Session, a: str, b: str) -> bool:
    return db.execute(select(Block).where(or_(and_(Block.blocker_id == a, Block.blocked_id == b),
                                              and_(Block.blocker_id == b, Block.blocked_id == a)))).first() is not None


def has_blocked(db: Session, blocker: str, blocked: str) -> bool:
    return db.get(Block, (blocker, blocked)) is not None


def active_devices(db: Session, user_ids) -> dict[str, list[Device]]:
    out: dict[str, list[Device]] = {u: [] for u in user_ids}
    if not out:
        return out
    rows = db.execute(select(Device).where(Device.user_id.in_(list(out)), Device.removed_at.is_(None),
                                           Device.identity_key.is_not(None)).order_by(Device.device_no)).scalars()
    for d in rows:
        out[d.user_id].append(d)
    return out


def device_dict(d: Device) -> dict:
    from .util import b64e
    return {"device_no": d.device_no, "name": d.name, "platform": d.platform, "identity_key": b64e(d.identity_key),
            "registration_id": d.registration_id, "created_at": iso(d.created_at)}


def chat_dict(db: Session, chat: Chat, uid: str) -> dict:
    ms = members(db, chat.id)
    me = next((m for m in ms if m.user_id == uid), None)
    s = db.get(ChatSettings, (uid, chat.id))
    viewer = db.get(User, uid)
    pins = [p.message_id for p in db.execute(select(Pin).where(Pin.chat_id == chat.id).order_by(Pin.pinned_at)).scalars()]
    others_read = 0
    if viewer and viewer.read_receipts:
        for m in ms:
            if m.user_id == uid:
                continue
            ou = db.get(User, m.user_id)
            os_ = db.get(ChatSettings, (m.user_id, chat.id))
            if ou and ou.read_receipts and os_:
                others_read = max(others_read, os_.last_read_seq)
    d = {"id": chat.id, "type": chat.type, "title": chat.title, "created_at": iso(chat.created_at), "seq": chat.seq,
         "members": [{"user_id": m.user_id, "role": m.role, "joined_seq": m.joined_seq} for m in ms],
         "my_role": me.role if me else None, "pins": pins, "others_read_seq": others_read,
         "settings": {"archived": bool(s and s.archived), "keep_archived": bool(s and s.keep_archived),
                      "muted_until": iso(s.muted_until) if s else None, "sound": s.sound if s else True,
                      "preview": s.preview if s else True, "mentions_only": bool(s and s.mentions_only),
                      "pinned": bool(s and s.pinned_at), "pinned_at": iso(s.pinned_at) if s else None,
                      "last_read_seq": s.last_read_seq if s else 0}}
    if chat.type == "direct":
        peer = next((m.user_id for m in ms if m.user_id != uid), None)
        d["peer_id"] = peer
        d["request"] = {"state": chat.request_state, "from": chat.request_from} if chat.request_state != "accepted" else None
        d["blocked"] = bool(peer and has_blocked(db, uid, peer))
    return d


def broadcast_chat(db: Session, chat: Chat, extra_users=()) -> None:
    from .events import emit
    for uid in set(member_ids(db, chat.id)) | set(extra_users):
        if member_row(db, chat.id, uid):
            emit(db, [uid], "chat.updated", {"chat": chat_dict(db, chat, uid)})


def message_meta(m: Message) -> dict:
    return {"id": m.id, "chat_id": m.chat_id, "seq": m.seq, "sender_id": m.sender_id, "sender_device": m.sender_device,
            "kind": m.kind, "reply_to": m.reply_to, "version": m.version, "created_at": iso(m.created_at),
            "edited_at": iso(m.edited_at), "deleted": m.deleted_at is not None, "client_uuid": m.client_uuid,
            "attachment_ids": json.loads(m.attachment_ids or "[]"),
            "scheduled_for": iso(m.scheduled_for), "schedule_state": m.schedule_state}


def require_profile(u: User):
    if not (u.tag and u.display_name):
        raise ApiError(403, "profile_incomplete", "Сначала заполните профиль")


def share_group(db: Session, a: str, b: str) -> bool:
    mine = select(ChatMember.chat_id).where(ChatMember.user_id == a)
    q = (select(Chat.id).join(ChatMember, ChatMember.chat_id == Chat.id)
         .where(Chat.type == "group", Chat.deleted_at.is_(None), ChatMember.user_id == b, Chat.id.in_(mine)).limit(1))
    return db.execute(q).first() is not None


def can_message_new(db: Session, sender: User, target: User) -> None:
    """«Only from Plus» (spec 26.2). Exceptions: existing dialogs (checked by the caller) and people the target
    already knows from a shared group. The mode is in effect only while the target has Plus."""
    if target.new_chats == "plus_only" and is_plus(target) and not is_plus(sender) and not share_group(db, sender.id, target.id):
        raise ApiError(403, "plus_only", "Пользователь принимает новые обращения только от Connect Plus")


def personal_pin_limit(u: User) -> int:
    return settings.personal_pins_plus if is_plus(u) else settings.personal_pins_free


def touch_now():
    return now()


def ensure_aware(dt):
    return aware(dt)
