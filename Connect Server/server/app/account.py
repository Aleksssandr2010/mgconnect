"""Account deletion (confirmed by an SMS code). The user row stays as an anonymous tombstone ("Удалённый аккаунт")
so that dialogs of other people keep a consistent peer; every personal field, key, session and file is removed."""
from sqlalchemy import or_, select

from .events import emit
from .logic import broadcast_chat, members, related_users, user_public
from .models import (Block, Chat, ChatMember, ChatSettings, Consent, Device, Envelope, Folder, Message, OtpRequest,
                     PlusGrant, PromoRedemption, TagChange, Upload, User)
from .storage import store
from .util import now


def _leave_group(db, chat: Chat, m: ChatMember) -> None:
    others = [x for x in members(db, chat.id) if x.user_id != m.user_id]
    if m.role == "owner" and others:  # ownership goes to the senior admin, otherwise to the longest member
        heir = sorted(others, key=lambda x: (0 if x.role == "admin" else 1, x.joined_at))[0]
        heir.role = "owner"
    if not others:
        chat.deleted_at = now()
    db.delete(m)
    db.query(ChatSettings).filter(ChatSettings.chat_id == chat.id, ChatSettings.user_id == m.user_id).delete()
    db.flush()
    if others:
        broadcast_chat(db, chat)


def delete_account(db, u: User) -> None:
    from .routes.auth import _revoke
    t = now()
    peers = related_users(db, u.id) - {u.id}
    for m in db.execute(select(ChatMember).where(ChatMember.user_id == u.id)).scalars().all():
        chat = db.get(Chat, m.chat_id)
        if chat.type == "group":
            _leave_group(db, chat, m)
        elif chat.type == "saved":
            chat.deleted_at = t
            db.delete(m)
        else:  # direct: the peer keeps the dialog with «Удалённый аккаунт»; nothing can be sent there any more
            db.query(ChatSettings).filter(ChatSettings.chat_id == chat.id, ChatSettings.user_id == u.id).delete()
    for dev in db.execute(select(Device).where(Device.user_id == u.id, Device.removed_at.is_(None))).scalars().all():
        _revoke(db, dev)
    dev_ids = select(Device.id).where(Device.user_id == u.id)
    db.query(Envelope).filter(Envelope.device_id.in_(dev_ids)).delete(synchronize_session=False)
    for d in db.execute(select(Device).where(Device.user_id == u.id)).scalars():
        d.identity_key = d.signed_prekey = d.signed_prekey_sig = None
        d.kyber_last_resort = d.kyber_last_resort_sig = None
    # undelivered scheduled messages are withdrawn; files uploaded by the user are erased
    for msg in db.execute(select(Message).where(Message.sender_id == u.id, Message.schedule_state == "pending")).scalars():
        msg.schedule_state = "cancelled"
        db.query(Envelope).filter(Envelope.message_id == msg.id).delete()
    for up in db.execute(select(Upload).where(Upload.owner_id == u.id)).scalars().all():
        store().delete_upload(up.id, db)
        db.delete(up)
    for model, col in ((Consent, Consent.user_id), (TagChange, TagChange.user_id), (Folder, Folder.user_id),
                       (PromoRedemption, PromoRedemption.user_id), (PlusGrant, PlusGrant.user_id)):
        db.query(model).filter(col == u.id).delete(synchronize_session=False)
    db.query(Block).filter(or_(Block.blocker_id == u.id, Block.blocked_id == u.id)).delete(synchronize_session=False)
    db.query(OtpRequest).filter(OtpRequest.phone == u.phone).delete()
    u.phone = "del:" + u.id.replace("-", "")[:16]  # frees the number: signing in again creates a new account
    u.tag = u.tag_lower = None
    u.display_name, u.bio = "Удалённый аккаунт", ""
    u.avatar = u.avatar_mime = u.banner = None
    u.avatar_version += 1
    u.banner_version += 1
    u.phone_visibility, u.phone_discoverable, u.last_seen_visibility = "nobody", False, "nobody"
    u.new_chats, u.plus_until, u.role, u.last_seen_at = "everyone", None, "user", None
    u.focus_until = u.focus_label = u.focus_schedule = None
    u.profile_color = u.status_emoji = u.status_text = u.status_until = u.avatar_frame = None
    u.deco = u.nameplate = u.profile_fx = None
    from .models import LoginKey
    for k in db.query(LoginKey).filter(LoginKey.user_id == u.id, LoginKey.revoked_at.is_(None)):
        k.revoked_at = t
    u.deleted_at = t
    db.flush()
    for other in peers:
        viewer = db.get(User, other)
        if viewer and not viewer.deleted_at:
            emit(db, [other], "user.updated", {"user": user_public(u, viewer)})
