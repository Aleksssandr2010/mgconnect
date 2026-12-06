import json
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..config import settings
from ..deps import Ctx, auth
from ..focus import check_schedule, check_tz, check_until, remember_focus
from ..logic import AVATAR_FRAMES, PROFILE_COLORS, broadcast_profile, me_dict
from ..media import normalize_avatar, normalize_banner
from ..models import Consent, TagChange, User
from ..util import ApiError, check_tag, check_text, is_plus, iso, limiter, now

router = APIRouter(prefix="/api/v1/me", tags=["me"])


class FocusWindow(BaseModel):
    d: list[int] = Field(max_length=7)
    s: str = Field(max_length=5)
    e: str = Field(max_length=5)
    l: str | None = Field(default=None, max_length=80)


class StatusIn(BaseModel):
    emoji: str | None = Field(default=None, max_length=32)
    text: str | None = Field(default=None, max_length=80)
    until: datetime | None = None


class ProfilePatch(BaseModel):
    display_name: str | None = Field(default=None, max_length=200)
    bio: str | None = Field(default=None, max_length=1000)
    tag: str | None = Field(default=None, max_length=64)
    phone_visibility: Literal["everyone", "nobody"] | None = None
    phone_discoverable: bool | None = None
    last_seen_visibility: Literal["everyone", "nobody"] | None = None
    read_receipts: bool | None = None
    new_chats: Literal["everyone", "plus_only"] | None = None
    # focus mode; "focus_until": null switches manual focus off
    focus_until: datetime | None = None
    focus_label: str | None = Field(default=None, max_length=80)
    focus_schedule: list[FocusWindow] | None = Field(default=None, max_length=16)
    focus_tz: str | None = Field(default=None, max_length=64)
    focus_visible: bool | None = None
    focus_urgent: bool | None = None
    # profile card (1.2): "" or null clears; status null clears
    profile_color: str | None = Field(default=None, max_length=16)
    status: StatusIn | None = None
    avatar_frame: str | None = Field(default=None, max_length=16)


def _broadcast_profile(ctx: Ctx):
    broadcast_profile(ctx.db, ctx.user)


def _apply_card(u: User, body: ProfilePatch) -> None:
    given = body.model_fields_set
    if "profile_color" in given:
        if body.profile_color and body.profile_color not in PROFILE_COLORS:
            raise ApiError(400, "bad_color", "Неизвестный цвет профиля")
        u.profile_color = body.profile_color or None
    if "status" in given:
        st = body.status
        emoji = check_text(st.emoji or "", "Эмодзи статуса", 16) if st else ""
        text = check_text(st.text or "", "Статус", 40) if st else ""
        if emoji and any(ch.isalnum() for ch in emoji):
            raise ApiError(400, "bad_status", "В поле эмодзи — только эмодзи")
        until = st.until if st and (emoji or text) else None
        if until is not None:
            until = until if until.tzinfo else until.replace(tzinfo=now().tzinfo)
            if until <= now() or until > now() + timedelta(days=366):
                raise ApiError(400, "bad_until", "Срок статуса: от минуты до года")
        u.status_emoji, u.status_text, u.status_until = emoji or None, text or None, until
    if "avatar_frame" in given:
        frame = body.avatar_frame or None
        if frame and frame not in AVATAR_FRAMES:
            raise ApiError(400, "bad_frame", "Неизвестная рамка")
        if frame and not is_plus(u):
            raise ApiError(402, "plus_required", "Рамки аватара доступны с Connect Plus")
        u.avatar_frame = frame


def _apply_focus(u: User, body: ProfilePatch) -> None:
    given = body.model_fields_set
    if "focus_until" in given:
        u.focus_until = check_until(body.focus_until)
    if "focus_label" in given:
        u.focus_label = check_text(body.focus_label or "", "Подпись фокуса", 40) or None
    if body.focus_schedule is not None:
        sched = check_schedule([w.model_dump() for w in body.focus_schedule])
        u.focus_schedule = json.dumps(sched, ensure_ascii=False) if sched else None
    if body.focus_tz is not None:
        u.focus_tz = check_tz(body.focus_tz)
    if body.focus_visible is not None:
        u.focus_visible = body.focus_visible
    if body.focus_urgent is not None:
        u.focus_urgent = body.focus_urgent
    if given & {"focus_until", "focus_label", "focus_schedule", "focus_tz", "focus_visible", "focus_urgent"}:
        remember_focus(u)


@router.get("")
def get_me(ctx: Ctx = Depends(auth)):
    return {"me": me_dict(ctx.user), "device": {"id": ctx.device.id, "device_no": ctx.device.device_no}}


@router.patch("")
def patch_me(body: ProfilePatch, ctx: Ctx = Depends(auth)):
    u, db = ctx.user, ctx.db
    if body.display_name is not None:
        name = check_text(body.display_name, "Имя", 64)
        if not name:
            raise ApiError(400, "empty_name", "Укажите имя")
        u.display_name = name
    if body.bio is not None:
        u.bio = check_text(body.bio, "О себе", 200)
    if body.tag is not None and body.tag.lower() != (u.tag_lower or ""):
        low = check_tag(body.tag)
        recent = db.execute(select(func.count()).select_from(TagChange).where(
            TagChange.user_id == u.id, TagChange.changed_at > now() - timedelta(days=1))).scalar_one()
        if recent >= 5:
            raise ApiError(429, "tag_change_limit", "Тег можно менять не более 5 раз в сутки")
        taken = db.execute(select(User).where(User.tag_lower == low, User.id != u.id)).scalar_one_or_none()
        if taken:
            raise ApiError(409, "tag_taken", "Этот тег уже занят")
        db.add(TagChange(user_id=u.id, old_tag=u.tag, changed_at=now()))
        u.tag, u.tag_lower = body.tag, low
    elif body.tag is not None and body.tag != u.tag:
        u.tag = body.tag  # case-only change
    for f in ("phone_visibility", "phone_discoverable", "last_seen_visibility", "read_receipts"):
        v = getattr(body, f)
        if v is not None:
            setattr(u, f, v)
    if body.new_chats is not None:
        if body.new_chats == "plus_only" and not is_plus(u):
            raise ApiError(402, "plus_required", "Режим доступен с Connect Plus")
        u.new_chats = body.new_chats
    _apply_focus(u, body)
    _apply_card(u, body)
    try:
        db.flush()
    except Exception:
        db.rollback()
        raise ApiError(409, "tag_taken", "Этот тег уже занят")
    _broadcast_profile(ctx)
    db.commit()
    return {"me": me_dict(u)}


@router.put("/avatar")
async def put_avatar(request: Request, ctx: Ctx = Depends(auth)):
    data = await request.body()
    return await run_in_threadpool(_set_avatar, ctx, data)


def _set_avatar(ctx: Ctx, data: bytes) -> dict:
    limiter.hit(f"avatar:{ctx.user.id}", 20, 3600)
    blob, mime = normalize_avatar(data, allow_animated=is_plus(ctx.user))
    ctx.user.avatar, ctx.user.avatar_mime = blob, mime
    ctx.user.avatar_version += 1
    _broadcast_profile(ctx)
    ctx.db.commit()
    return {"me": me_dict(ctx.user)}


@router.delete("/avatar")
def delete_avatar(ctx: Ctx = Depends(auth)):
    ctx.user.avatar, ctx.user.avatar_mime = None, None
    ctx.user.avatar_version += 1
    _broadcast_profile(ctx)
    ctx.db.commit()
    return {"me": me_dict(ctx.user)}


@router.put("/banner")
async def put_banner(request: Request, ctx: Ctx = Depends(auth)):
    data = await request.body()
    return await run_in_threadpool(_set_banner, ctx, data)


def _set_banner(ctx: Ctx, data: bytes) -> dict:
    if not is_plus(ctx.user):
        raise ApiError(402, "plus_required", "Баннер профиля доступен с Connect Plus")
    limiter.hit(f"banner:{ctx.user.id}", 20, 3600)
    ctx.user.banner = normalize_banner(data)
    ctx.user.banner_version += 1
    _broadcast_profile(ctx)
    ctx.db.commit()
    return {"me": me_dict(ctx.user)}


@router.delete("/banner")
def delete_banner(ctx: Ctx = Depends(auth)):
    ctx.user.banner = None
    ctx.user.banner_version += 1
    _broadcast_profile(ctx)
    ctx.db.commit()
    return {"me": me_dict(ctx.user)}


class ConsentBody(BaseModel):
    kind: Literal["terms", "privacy", "cloud_speech"]
    version: str = Field(max_length=16)


@router.post("/consents")
def add_consent(body: ConsentBody, ctx: Ctx = Depends(auth)):
    ctx.db.add(Consent(user_id=ctx.user.id, kind=body.kind, version=body.version, accepted_at=now()))
    ctx.db.commit()
    return {"ok": True}


@router.get("/consents")
def list_consents(ctx: Ctx = Depends(auth)):
    rows = ctx.db.execute(select(Consent).where(Consent.user_id == ctx.user.id).order_by(Consent.accepted_at)).scalars()
    return {"consents": [{"kind": c.kind, "version": c.version, "accepted_at": iso(c.accepted_at)} for c in rows]}


class DeleteBody(BaseModel):
    request_id: str = Field(max_length=36)
    code: str = Field(max_length=12)


@router.post("/delete/request")
def delete_request(request: Request, ctx: Ctx = Depends(auth)):
    """Step 1 of account deletion: an SMS code to the account's own number."""
    from .auth import _issue_code
    from ..deps import client_ip
    limiter.hit(f"delete:{ctx.user.id}", 5, 86400)
    if not ctx.user.phone.startswith("+") and settings.sms_provider not in ("console", "test"):
        raise ApiError(409, "no_phone", "У аккаунта нет номера телефона: удалить его может администратор сервера")
    return _issue_code(ctx.db, ctx.user.phone, "delete_account", client_ip(request), user_id=ctx.user.id)


@router.post("/delete")
def delete_me(body: DeleteBody, ctx: Ctx = Depends(auth)):
    from .auth import _check_code
    from ..account import delete_account
    req = _check_code(ctx.db, body.request_id, body.code, "delete_account")
    if req.user_id != ctx.user.id:
        ctx.db.commit()
        raise ApiError(400, "bad_code", "Неверный или просроченный код")
    delete_account(ctx.db, ctx.user)
    ctx.db.commit()
    return {"ok": True}


@router.get("/banner")
def my_banner(ctx: Ctx = Depends(auth)):
    if not ctx.user.banner:
        raise ApiError(404, "not_found", "Нет баннера")
    return Response(ctx.user.banner, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
