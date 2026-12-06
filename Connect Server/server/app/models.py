from datetime import datetime

from sqlalchemy import (BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, LargeBinary, String, Text,
                        UniqueConstraint, text)
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base

BigId = BigInteger().with_variant(Integer, "sqlite")


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # immutable internal id
    phone: Mapped[str] = mapped_column(String(20), unique=True)
    tag: Mapped[str | None] = mapped_column(String(32))
    tag_lower: Mapped[str | None] = mapped_column(String(32), unique=True)
    display_name: Mapped[str] = mapped_column(String(64), default="")
    bio: Mapped[str] = mapped_column(String(200), default="")
    avatar: Mapped[bytes | None] = mapped_column(LargeBinary)
    avatar_mime: Mapped[str | None] = mapped_column(String(20))
    avatar_version: Mapped[int] = mapped_column(Integer, default=0)
    banner: Mapped[bytes | None] = mapped_column(LargeBinary)
    banner_version: Mapped[int] = mapped_column(Integer, default=0)
    phone_visibility: Mapped[str] = mapped_column(String(12), default="nobody")  # everyone | nobody
    phone_discoverable: Mapped[bool] = mapped_column(Boolean, default=False)
    last_seen_visibility: Mapped[str] = mapped_column(String(12), default="everyone")
    read_receipts: Mapped[bool] = mapped_column(Boolean, default=True)
    new_chats: Mapped[str] = mapped_column(String(12), default="everyone")  # everyone | plus_only
    plus_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    role: Mapped[str] = mapped_column(String(12), default="user")  # user | moderator | admin
    event_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # focus mode (see app/focus.py): manual end, its label, weekly schedule (JSON), schedule time zone, visibility
    focus_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    focus_label: Mapped[str | None] = mapped_column(String(40))
    focus_schedule: Mapped[str | None] = mapped_column(Text)
    focus_tz: Mapped[str | None] = mapped_column(String(64), default="Europe/Moscow")
    focus_visible: Mapped[bool | None] = mapped_column(Boolean, default=True)
    focus_urgent: Mapped[bool | None] = mapped_column(Boolean, default=True)
    # profile "business card" (1.2): accent color key, emoji status with optional end, avatar frame (Plus)
    profile_color: Mapped[str | None] = mapped_column(String(16))
    status_emoji: Mapped[str | None] = mapped_column(String(32))
    status_text: Mapped[str | None] = mapped_column(String(40))
    status_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    avatar_frame: Mapped[str | None] = mapped_column(String(16))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # account deleted (row anonymised)
    # «Искры» and «Лавка» (1.4): balance (cache of spark_ledger), equipped cosmetics (owned items only), daily streak
    sparks: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    deco: Mapped[str | None] = mapped_column(String(24))  # avatar decoration
    nameplate: Mapped[str | None] = mapped_column(String(24))
    profile_fx: Mapped[str | None] = mapped_column(String(24))
    streak: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    streak_day: Mapped[str | None] = mapped_column(String(10))  # YYYY-MM-DD of the last daily reward (user's zone)


class TagChange(Base):
    __tablename__ = "tag_changes"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    old_tag: Mapped[str | None] = mapped_column(String(32))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Consent(Base):
    __tablename__ = "consents"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    version: Mapped[str] = mapped_column(String(16))
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OtpRequest(Base):
    __tablename__ = "otp_requests"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    phone: Mapped[str] = mapped_column(String(20), index=True)
    purpose: Mapped[str] = mapped_column(String(16))  # login | change_phone
    user_id: Mapped[str | None] = mapped_column(String(36))  # for change_phone
    code_hash: Mapped[str] = mapped_column(String(64))
    ip: Mapped[str] = mapped_column(String(64), default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Device(Base):
    __tablename__ = "devices"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    device_no: Mapped[int] = mapped_column(Integer)  # 1..127, Signal device id
    name: Mapped[str] = mapped_column(String(64), default="")
    platform: Mapped[str] = mapped_column(String(16), default="unknown")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_active_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registration_id: Mapped[int | None] = mapped_column(Integer)
    identity_key: Mapped[bytes | None] = mapped_column(LargeBinary)
    signed_prekey_id: Mapped[int | None] = mapped_column(Integer)
    signed_prekey: Mapped[bytes | None] = mapped_column(LargeBinary)
    signed_prekey_sig: Mapped[bytes | None] = mapped_column(LargeBinary)
    kyber_last_resort_id: Mapped[int | None] = mapped_column(Integer)
    kyber_last_resort: Mapped[bytes | None] = mapped_column(LargeBinary)
    kyber_last_resort_sig: Mapped[bytes | None] = mapped_column(LargeBinary)
    __table_args__ = (Index("ix_devices_active_no", "user_id", "device_no", unique=True,
                            sqlite_where=text("removed_at IS NULL"), postgresql_where=text("removed_at IS NULL")),)


class OneTimePreKey(Base):
    __tablename__ = "one_time_prekeys"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    key_id: Mapped[int] = mapped_column(Integer)
    public_key: Mapped[bytes] = mapped_column(LargeBinary)
    __table_args__ = (UniqueConstraint("device_id", "key_id"),)


class KyberPreKey(Base):
    __tablename__ = "kyber_prekeys"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    key_id: Mapped[int] = mapped_column(Integer)
    public_key: Mapped[bytes] = mapped_column(LargeBinary)
    signature: Mapped[bytes] = mapped_column(LargeBinary)
    __table_args__ = (UniqueConstraint("device_id", "key_id"),)


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), unique=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str] = mapped_column(String(64), default="")


class Chat(Base):
    __tablename__ = "chats"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(String(8))  # direct | group | saved
    title: Mapped[str] = mapped_column(String(128), default="")
    pair_key: Mapped[str | None] = mapped_column(String(80), unique=True)  # one dialog per pair / one saved per user
    created_by: Mapped[str] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    seq: Mapped[int] = mapped_column(BigInteger, default=0)
    request_from: Mapped[str | None] = mapped_column(String(36))  # direct: initiator while recipient has not accepted
    request_state: Mapped[str] = mapped_column(String(10), default="accepted")  # accepted | pending | declined
    declined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChatMember(Base):
    __tablename__ = "chat_members"
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True)
    role: Mapped[str] = mapped_column(String(8), default="member")  # owner | admin | member
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    joined_seq: Mapped[int] = mapped_column(BigInteger, default=0)


class ChatSettings(Base):
    __tablename__ = "chat_settings"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    keep_archived: Mapped[bool] = mapped_column(Boolean, default=False)
    muted_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sound: Mapped[bool] = mapped_column(Boolean, default=True)
    preview: Mapped[bool] = mapped_column(Boolean, default=True)
    mentions_only: Mapped[bool] = mapped_column(Boolean, default=False)
    pinned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_read_seq: Mapped[int] = mapped_column(BigInteger, default=0)


class Folder(Base):
    __tablename__ = "folders"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(32))
    position: Mapped[int] = mapped_column(Integer, default=0)
    chat_ids: Mapped[str] = mapped_column(Text, default="[]")


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"))
    seq: Mapped[int | None] = mapped_column(BigInteger)  # assigned on delivery (null while scheduled)
    sender_id: Mapped[str] = mapped_column(String(36))
    sender_device: Mapped[int] = mapped_column(Integer)
    client_uuid: Mapped[str] = mapped_column(String(36))
    payload_hash: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(8), default="message")  # message | control
    reply_to: Mapped[int | None] = mapped_column(BigInteger)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_by: Mapped[str | None] = mapped_column(String(36))
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    schedule_state: Mapped[str | None] = mapped_column(String(10))  # pending | sent | failed | cancelled
    attachment_ids: Mapped[str] = mapped_column(Text, default="[]")
    __table_args__ = (UniqueConstraint("sender_id", "client_uuid"), UniqueConstraint("chat_id", "seq"),
                      Index("ix_messages_chat_seq", "chat_id", "seq"))


class Envelope(Base):
    __tablename__ = "envelopes"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"))
    type: Mapped[int] = mapped_column(Integer)
    body: Mapped[bytes] = mapped_column(LargeBinary)
    held: Mapped[bool] = mapped_column(Boolean, default=False)
    __table_args__ = (Index("ix_envelopes_device", "device_id", "held", "id"),)


class Delivery(Base):
    __tablename__ = "deliveries"
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    delivered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Pin(Base):
    __tablename__ = "pins"
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True)
    pinned_by: Mapped[str] = mapped_column(String(36))
    pinned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Block(Base):
    __tablename__ = "blocks"
    blocker_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    blocked_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Upload(Base):
    __tablename__ = "uploads"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    size: Mapped[int] = mapped_column(BigInteger)  # encrypted bytes
    chunk_size: Mapped[int] = mapped_column(Integer)
    chunk_count: Mapped[int] = mapped_column(Integer)
    received_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class UploadChunk(Base):
    __tablename__ = "upload_chunks"
    upload_id: Mapped[str] = mapped_column(ForeignKey("uploads.id", ondelete="CASCADE"), primary_key=True)
    idx: Mapped[int] = mapped_column(Integer, primary_key=True)
    size: Mapped[int] = mapped_column(Integer)


class BlobData(Base):
    """Encrypted attachment chunks when BLOB_BACKEND=db (free hosting without persistent disk / object storage)."""
    __tablename__ = "blob_data"
    upload_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    idx: Mapped[int] = mapped_column(Integer, primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)


class ChatAttachment(Base):
    __tablename__ = "chat_attachments"
    attachment_id: Mapped[str] = mapped_column(ForeignKey("uploads.id", ondelete="CASCADE"), primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True)
    chat_id: Mapped[int] = mapped_column(Integer, index=True)


class Invite(Base):
    __tablename__ = "invites"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), index=True)
    token: Mapped[str] = mapped_column(String(32), unique=True)
    created_by: Mapped[str] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    max_uses: Mapped[int | None] = mapped_column(Integer)
    uses: Mapped[int] = mapped_column(Integer, default=0)
    requires_approval: Mapped[bool] = mapped_column(Boolean, default=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JoinRequest(Base):
    __tablename__ = "join_requests"
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    invite_id: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Report(Base):
    __tablename__ = "reports"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    reporter_id: Mapped[str] = mapped_column(String(36), index=True)
    chat_id: Mapped[int] = mapped_column(Integer)
    reported_user_id: Mapped[str | None] = mapped_column(String(36))
    reason: Mapped[str] = mapped_column(String(32))
    comment: Mapped[str] = mapped_column(String(1000), default="")
    disclosed: Mapped[str] = mapped_column(Text)  # JSON chosen by reporter, explicitly confirmed
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(12), default="open")
    resolution: Mapped[str] = mapped_column(String(500), default="")
    handled_by: Mapped[str | None] = mapped_column(String(36))
    handled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    actor_id: Mapped[str | None] = mapped_column(String(36))
    action: Mapped[str] = mapped_column(String(64))
    target: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PlusGrant(Base):
    """A period of Connect Plus. plus_until is always recomputed from the non-revoked grants (app/plus.py)."""
    __tablename__ = "plus_grants"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    source: Mapped[str] = mapped_column(String(16))  # admin | payment | gift | promo
    external_id: Mapped[str] = mapped_column(String(64), unique=True)  # idempotency for payment notifications
    days: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payment_id: Mapped[str | None] = mapped_column(String(36), index=True)
    from_user_id: Mapped[str | None] = mapped_column(String(36))  # gift giver
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # refund / admin revocation


class Payment(Base):
    """One checkout. The server changes status only after verifying it with the provider (never from the client)."""
    __tablename__ = "payments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), index=True)  # payer
    recipient_id: Mapped[str] = mapped_column(String(36))  # payer or gift recipient
    client_key: Mapped[str] = mapped_column(String(64))  # client idempotency key: retries do not create a 2nd payment
    plan: Mapped[str] = mapped_column(String(8))  # month | year
    days: Mapped[int] = mapped_column(Integer)
    amount: Mapped[int] = mapped_column(Integer)  # kopecks
    currency: Mapped[str] = mapped_column(String(3), default="RUB")
    provider: Mapped[str] = mapped_column(String(12))  # demo | yookassa
    provider_payment_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(12), default="pending")  # pending | succeeded | canceled | refunded
    confirmation_url: Mapped[str] = mapped_column(String(600), default="")
    secret_hash: Mapped[str | None] = mapped_column(String(64))  # demo checkout page token (hash)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("user_id", "client_key"),)


class PromoCode(Base):
    __tablename__ = "promo_codes"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), unique=True)  # stored upper-case
    days: Mapped[int] = mapped_column(Integer)  # Plus days (0 = none)
    sparks: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # «Искры» (1.4)
    max_uses: Mapped[int | None] = mapped_column(Integer)
    uses: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str] = mapped_column(String(100), default="")
    created_by: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PromoRedemption(Base):
    __tablename__ = "promo_redemptions"
    promo_id: Mapped[int] = mapped_column(ForeignKey("promo_codes.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Call(Base):
    __tablename__ = "calls"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    chat_id: Mapped[int] = mapped_column(Integer, index=True)
    caller_id: Mapped[str] = mapped_column(String(36))
    callee_id: Mapped[str] = mapped_column(String(36))
    state: Mapped[str] = mapped_column(String(12))  # ringing | active | ended | missed | declined | busy | failed
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(BigInteger)
    type: Mapped[str] = mapped_column(String(32))
    payload: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    __table_args__ = (UniqueConstraint("user_id", "seq"),)


class LoginKey(Base):
    """Sign-in with a key file (1.4, «как SSH-ключ»): the file holds a random secret; the server keeps only
    verifier = SHA-256("connect-key|" + secret), the HMAC key of a challenge-response — the secret never travels."""
    __tablename__ = "login_keys"
    id: Mapped[str] = mapped_column(String(24), primary_key=True)  # public key id (written in the file)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    verifier: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(64), default="")
    created_by: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # one-time keys (QR on the local panel of a home server): valid until expires_at, revoked by the first sign-in
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    one_time: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class SparkTx(Base):
    """«Искры» ledger. users.sparks is its running sum; (user, reason, ref) is unique, so rewards, purchases and
    grants cannot be applied twice (a repeated request changes nothing)."""
    __tablename__ = "spark_ledger"
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    delta: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(16))  # quest | streak | buy | gift | admin | promo
    ref: Mapped[str] = mapped_column(String(80))
    note: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("user_id", "reason", "ref"),)


class UserItem(Base):
    """A cosmetic item from «Лавка» owned by a user (bought, gifted or granted)."""
    __tablename__ = "user_items"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[str] = mapped_column(String(24), primary_key=True)
    source: Mapped[str] = mapped_column(String(12))  # buy | gift | admin | promo
    from_user_id: Mapped[str | None] = mapped_column(String(36))
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
