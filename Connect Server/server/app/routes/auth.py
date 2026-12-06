import secrets
from datetime import timedelta

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import sms
from ..config import settings
from ..deps import Ctx, auth, client_ip, get_db
from ..events import emit
from ..hub import hub
from ..logic import device_dict, me_dict, related_users
from ..models import AuthSession, Device, OtpRequest, User
from ..util import ApiError, aware, iso, keyed_hash, limiter, new_id, normalize_phone, now, pretty_phone, sha256_hex

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class CodeRequest(BaseModel):
    phone: str = Field(max_length=32)


class DeviceInfo(BaseModel):
    name: str = Field(default="", max_length=64)
    platform: str = Field(default="unknown", max_length=16)


class VerifyRequest(BaseModel):
    request_id: str = Field(max_length=36)
    code: str = Field(max_length=12)
    device: DeviceInfo = DeviceInfo()


def _issue_code(db: Session, phone: str, purpose: str, ip: str, user_id: str | None = None) -> dict:
    t = now()
    limiter.hit(f"otp-ip:{ip}", settings.otp_per_ip_hour, 3600)
    last = db.execute(select(OtpRequest).where(OtpRequest.phone == phone).order_by(OtpRequest.created_at.desc())).scalars().first()
    if last and (t - aware(last.created_at)).total_seconds() < settings.otp_resend:
        wait = settings.otp_resend - int((t - aware(last.created_at)).total_seconds())
        raise ApiError(429, "resend_too_early", f"Повторная отправка через {wait} с", retry_after=wait)
    day_count = db.execute(select(func.count()).select_from(OtpRequest).where(
        OtpRequest.phone == phone, OtpRequest.created_at > t - timedelta(days=1))).scalar_one()
    if day_count >= settings.otp_per_phone_day:
        raise ApiError(429, "rate_limited", "Превышен лимит запросов кода для этого номера, попробуйте завтра")
    try:  # server-wide cap: keeps the SMS budget safe even if someone rotates addresses and numbers
        limiter.hit("otp-global", settings.otp_global_hour, 3600)
    except ApiError as e:
        raise ApiError(429, "rate_limited", "Сейчас слишком много запросов кода, попробуйте через несколько минут",
                       retry_after=e.extra.get("retry_after", 60))
    code = settings.test_otp_code if settings.sms_provider == "test" else f"{secrets.randbelow(10**6):06d}"
    rid = new_id()
    req = OtpRequest(id=rid, phone=phone, purpose=purpose, user_id=user_id, code_hash=keyed_hash("otp", rid, code),
                     ip=ip, attempts=0, created_at=t, expires_at=t + timedelta(seconds=settings.otp_ttl))
    db.add(req)
    db.commit()
    try:
        sms.send_code(phone, code)
    except ApiError:
        db.delete(req)
        db.commit()
        raise
    # where the code went: SMS, the window/panel of a local server without SMS, or (testing switch) the app itself
    delivery = "sms" if settings.sms_provider not in ("console", "test") else ("test" if settings.sms_provider == "test" else "server")
    out = {"request_id": rid, "phone": pretty_phone(phone), "expires_in": settings.otp_ttl,
           "resend_after": settings.otp_resend, "code_length": len(code), "test_mode": settings.sms_provider == "test",
           "delivery": delivery}
    if settings.otp_show_in_app and settings.sms_provider == "console" and settings.environment != "production":
        out["dev_code"] = code
        out["delivery"] = "app"
    return out


def _check_code(db: Session, request_id: str, code: str, purpose: str) -> OtpRequest:
    req = db.get(OtpRequest, request_id)
    bad = ApiError(400, "bad_code", "Неверный или просроченный код")
    if not req or req.purpose != purpose or req.consumed_at or aware(req.expires_at) < now():
        raise bad
    if req.attempts >= settings.otp_attempts:
        raise ApiError(429, "too_many_attempts", "Слишком много попыток, запросите новый код")
    req.attempts += 1
    if not secrets.compare_digest(req.code_hash, keyed_hash("otp", req.id, code.strip())):
        db.commit()
        raise bad
    req.consumed_at = now()
    return req


def allocate_device_no(db: Session, user_id: str) -> int:
    used_active = set(db.execute(select(Device.device_no).where(Device.user_id == user_id, Device.removed_at.is_(None))).scalars())
    ever = db.execute(select(func.max(Device.device_no)).where(Device.user_id == user_id)).scalar() or 0
    if ever < 127:
        return ever + 1
    for n in range(1, 128):
        if n not in used_active:
            return n
    raise ApiError(409, "too_many_devices", "Достигнут предел устройств, завершите неиспользуемые сессии")


@router.post("/request-code")
def request_code(body: CodeRequest, request: Request, db: Session = Depends(get_db, scope="function")):
    phone = normalize_phone(body.phone)
    return _issue_code(db, phone, "login", client_ip(request))


@router.post("/verify-code")
def verify_code(body: VerifyRequest, request: Request, db: Session = Depends(get_db, scope="function")):
    limiter.hit(f"verify-ip:{client_ip(request)}", settings.otp_verify_per_ip_hour, 3600)
    req = _check_code(db, body.request_id, body.code, "login")
    sms.forget_code(req.phone)
    user = db.execute(select(User).where(User.phone == req.phone)).scalar_one_or_none()
    is_new = user is None
    if is_new:
        user = User(id=new_id(), phone=req.phone, created_at=now(), display_name="", bio="", event_seq=0)
        db.add(user)
        db.flush()
    return sign_in(db, user, body.device, request, is_new)


def sign_in(db: Session, user: User, device: DeviceInfo, request: Request, is_new: bool) -> dict:
    """New device + session for a verified user (SMS code or key file)."""
    t = now()
    platform = device.platform if device.platform in ("android", "windows", "linux", "macos", "web") else "unknown"
    dev = Device(user_id=user.id, device_no=allocate_device_no(db, user.id), name=device.name.strip()[:64] or platform,
                 platform=platform, created_at=t, last_active_at=t)
    db.add(dev)
    db.flush()
    token = secrets.token_urlsafe(32)
    db.add(AuthSession(user_id=user.id, device_id=dev.id, token_hash=sha256_hex(token), created_at=t, last_used_at=t,
                       expires_at=t + timedelta(days=settings.session_days), ip=client_ip(request)))
    if not is_new:
        others = [d for d in db.execute(select(Device).where(Device.user_id == user.id, Device.removed_at.is_(None),
                                                              Device.id != dev.id)).scalars()]
        if others:
            emit(db, [user.id], "session.new", {"device": {"id": dev.id, "device_no": dev.device_no, "name": dev.name,
                                                           "platform": dev.platform, "created_at": iso(t)}})
    db.commit()
    return {"token": token, "is_new": is_new, "device": {"id": dev.id, "device_no": dev.device_no}, "me": me_dict(user)}


# ---------- sign-in with a key file (see app/loginkeys.py) ----------
class KeyChallengeBody(BaseModel):
    key_id: str = Field(min_length=4, max_length=24)


class KeyLoginBody(BaseModel):
    key_id: str = Field(min_length=4, max_length=24)
    challenge: str = Field(max_length=200)
    proof: str = Field(max_length=128)
    device: DeviceInfo = DeviceInfo()


@router.post("/key/challenge")
def key_challenge(body: KeyChallengeBody, request: Request):
    from .. import loginkeys
    limiter.hit(f"key-ch-ip:{client_ip(request)}", 60, 3600)
    return {"challenge": loginkeys.new_challenge(body.key_id), "expires_in": loginkeys.CHALLENGE_TTL}


@router.post("/key/login")
def key_login(body: KeyLoginBody, request: Request, db: Session = Depends(get_db, scope="function")):
    from .. import loginkeys
    limiter.hit(f"key-login-ip:{client_ip(request)}", 30, 3600)
    key, user = loginkeys.verify(db, body.key_id, body.challenge, body.proof)
    from .misc import audit
    audit(db, user.id, "key.login", key.id)
    first = db.execute(select(Device.id).where(Device.user_id == user.id).limit(1)).first() is None
    return sign_in(db, user, body.device, request, is_new=first)


def _revoke(db: Session, dev: Device):
    t = now()
    dev.removed_at = t
    for s in db.execute(select(AuthSession).where(AuthSession.device_id == dev.id)).scalars():
        s.revoked_at = t
    from ..models import Envelope, KyberPreKey, OneTimePreKey
    db.query(Envelope).filter(Envelope.device_id == dev.id).delete()
    db.query(OneTimePreKey).filter(OneTimePreKey.device_id == dev.id).delete()
    db.query(KyberPreKey).filter(KyberPreKey.device_id == dev.id).delete()
    db.flush()
    notify_devices_changed(db, dev.user_id)
    hub.close_device(dev.user_id, dev.id, 4001)


def notify_devices_changed(db: Session, user_id: str):
    from ..logic import active_devices
    devs = [device_dict(d) for d in active_devices(db, [user_id])[user_id]]
    emit(db, related_users(db, user_id), "devices.updated", {"user_id": user_id, "devices": devs})


@router.post("/logout")
def logout(ctx: Ctx = Depends(auth)):
    _revoke(ctx.db, ctx.device)
    ctx.db.commit()
    return {"ok": True}


@router.get("/sessions")
def sessions(ctx: Ctx = Depends(auth)):
    rows = ctx.db.execute(select(Device, AuthSession).join(AuthSession, AuthSession.device_id == Device.id).where(
        Device.user_id == ctx.user.id, Device.removed_at.is_(None), AuthSession.revoked_at.is_(None))).all()
    return {"sessions": [{"device_id": d.id, "device_no": d.device_no, "name": d.name, "platform": d.platform,
                          "created_at": iso(d.created_at), "last_active_at": iso(d.last_active_at),
                          "expires_at": iso(s.expires_at), "current": d.id == ctx.device.id,
                          "online": d.id in hub.online_devices(ctx.user.id)} for d, s in rows]}


@router.delete("/sessions/{device_id}")
def end_session(device_id: int, ctx: Ctx = Depends(auth)):
    dev = ctx.db.get(Device, device_id)
    if not dev or dev.user_id != ctx.user.id or dev.removed_at:
        raise ApiError(404, "not_found", "Сессия не найдена")
    _revoke(ctx.db, dev)
    ctx.db.commit()
    return {"ok": True}


@router.post("/sessions/terminate-others")
def end_others(ctx: Ctx = Depends(auth)):
    n = 0
    for dev in ctx.db.execute(select(Device).where(Device.user_id == ctx.user.id, Device.removed_at.is_(None),
                                                    Device.id != ctx.device.id)).scalars().all():
        _revoke(ctx.db, dev)
        n += 1
    ctx.db.commit()
    return {"ok": True, "terminated": n}


class ChangePhone(BaseModel):
    phone: str = Field(max_length=32)


class ChangePhoneVerify(BaseModel):
    request_id: str
    code: str


@router.post("/change-phone/request")
def change_phone_request(body: ChangePhone, request: Request, ctx: Ctx = Depends(auth)):
    phone = normalize_phone(body.phone)
    limiter.hit(f"chphone:{ctx.user.id}", 5, 86400)
    if phone == ctx.user.phone:
        raise ApiError(400, "same_phone", "Это ваш текущий номер")
    return _issue_code(ctx.db, phone, "change_phone", client_ip(request), user_id=ctx.user.id)


@router.post("/change-phone/verify")
def change_phone_verify(body: ChangePhoneVerify, ctx: Ctx = Depends(auth)):
    req = _check_code(ctx.db, body.request_id, body.code, "change_phone")
    if req.user_id != ctx.user.id:
        raise ApiError(400, "bad_code", "Неверный или просроченный код")
    if ctx.db.execute(select(User).where(User.phone == req.phone)).scalar_one_or_none():
        ctx.db.commit()
        raise ApiError(409, "phone_taken", "Номер уже используется другим аккаунтом")
    ctx.user.phone = req.phone
    emit(ctx.db, [ctx.user.id], "me.updated", {"me": me_dict(ctx.user)})
    ctx.db.commit()
    return {"me": me_dict(ctx.user)}
