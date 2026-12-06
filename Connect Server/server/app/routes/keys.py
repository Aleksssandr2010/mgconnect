"""Public key material for libsignal (PQXDH): identity, signed prekey, Kyber prekeys, one-time prekeys."""
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..deps import Ctx, auth
from ..logic import related_users
from ..models import Device, KyberPreKey, OneTimePreKey, User
from ..util import ApiError, b64d, b64e, limiter
from .auth import notify_devices_changed

router = APIRouter(prefix="/api/v1/keys", tags=["keys"])


class SignedKey(BaseModel):
    id: int = Field(ge=0, le=0xFFFFFF)
    public_key: str = Field(max_length=4096)
    signature: str = Field(max_length=512)


class OneTimeKey(BaseModel):
    id: int = Field(ge=0, le=0xFFFFFF)
    public_key: str = Field(max_length=128)


class KeyUpload(BaseModel):
    registration_id: int | None = Field(default=None, ge=1, le=16380)
    identity_key: str | None = Field(default=None, max_length=128)
    signed_prekey: SignedKey | None = None
    kyber_last_resort: SignedKey | None = None
    one_time_prekeys: list[OneTimeKey] = Field(default=[], max_length=200)
    kyber_prekeys: list[SignedKey] = Field(default=[], max_length=200)


@router.put("")
def upload(body: KeyUpload, ctx: Ctx = Depends(auth)):
    d, db = ctx.device, ctx.db
    first = d.identity_key is None
    if body.identity_key is not None:
        ik = b64d(body.identity_key, "identity_key", 64)
        if d.identity_key is not None and d.identity_key != ik:
            # A device identity never changes silently; a new identity means a new device registration.
            raise ApiError(409, "identity_immutable", "Ключ устройства нельзя заменить, выполните новый вход")
        d.identity_key = ik
    if d.identity_key is None:
        raise ApiError(400, "identity_required", "Сначала загрузите ключ устройства")
    if body.registration_id is not None:
        d.registration_id = body.registration_id
    if body.signed_prekey:
        d.signed_prekey_id = body.signed_prekey.id
        d.signed_prekey = b64d(body.signed_prekey.public_key, "signed_prekey", 64)
        d.signed_prekey_sig = b64d(body.signed_prekey.signature, "signature", 128)
    if body.kyber_last_resort:
        d.kyber_last_resort_id = body.kyber_last_resort.id
        d.kyber_last_resort = b64d(body.kyber_last_resort.public_key, "kyber", 2048)
        d.kyber_last_resort_sig = b64d(body.kyber_last_resort.signature, "signature", 128)
    existing = set(db.execute(select(OneTimePreKey.key_id).where(OneTimePreKey.device_id == d.id)).scalars())
    for k in body.one_time_prekeys:
        if k.id not in existing:
            db.add(OneTimePreKey(device_id=d.id, key_id=k.id, public_key=b64d(k.public_key, "prekey", 64)))
    existing_k = set(db.execute(select(KyberPreKey.key_id).where(KyberPreKey.device_id == d.id)).scalars())
    for k in body.kyber_prekeys:
        if k.id not in existing_k:
            db.add(KyberPreKey(device_id=d.id, key_id=k.id, public_key=b64d(k.public_key, "kyber", 2048),
                               signature=b64d(k.signature, "signature", 128)))
    if d.registration_id is None or d.signed_prekey is None or d.kyber_last_resort is None:
        raise ApiError(400, "incomplete_keys", "Не хватает ключей устройства")
    db.flush()
    if first:
        notify_devices_changed(db, ctx.user.id)
    db.commit()
    return counts(ctx)


@router.get("/count")
def counts(ctx: Ctx = Depends(auth)):
    db = ctx.db
    return {"one_time": db.execute(select(func.count()).select_from(OneTimePreKey).where(OneTimePreKey.device_id == ctx.device.id)).scalar_one(),
            "kyber": db.execute(select(func.count()).select_from(KyberPreKey).where(KyberPreKey.device_id == ctx.device.id)).scalar_one(),
            "signed_prekey_id": ctx.device.signed_prekey_id}


@router.get("/bundle/{user_id}/{device_no}")
def bundle(user_id: str, device_no: int, ctx: Ctx = Depends(auth)):
    db = ctx.db
    limiter.hit(f"bundle:{ctx.user.id}", 600, 3600)
    target = db.get(User, user_id)
    if not target or not (target.tag or user_id in related_users(db, ctx.user.id)):
        raise ApiError(404, "not_found", "Устройство не найдено")
    d = db.execute(select(Device).where(Device.user_id == user_id, Device.device_no == device_no,
                                        Device.removed_at.is_(None))).scalar_one_or_none()
    if not d or d.identity_key is None:
        raise ApiError(404, "not_found", "Устройство не найдено")
    otk = db.execute(select(OneTimePreKey).where(OneTimePreKey.device_id == d.id).order_by(OneTimePreKey.id).limit(1)
                     .with_for_update(skip_locked=True)).scalar_one_or_none()
    kpk = db.execute(select(KyberPreKey).where(KyberPreKey.device_id == d.id).order_by(KyberPreKey.id).limit(1)
                     .with_for_update(skip_locked=True)).scalar_one_or_none()
    out = {"user_id": user_id, "device_no": d.device_no, "registration_id": d.registration_id,
           "identity_key": b64e(d.identity_key),
           "signed_prekey": {"id": d.signed_prekey_id, "public_key": b64e(d.signed_prekey), "signature": b64e(d.signed_prekey_sig)},
           "prekey": {"id": otk.key_id, "public_key": b64e(otk.public_key)} if otk else None}
    if kpk:
        out["kyber_prekey"] = {"id": kpk.key_id, "public_key": b64e(kpk.public_key), "signature": b64e(kpk.signature)}
        db.delete(kpk)
    else:
        out["kyber_prekey"] = {"id": d.kyber_last_resort_id, "public_key": b64e(d.kyber_last_resort),
                               "signature": b64e(d.kyber_last_resort_sig)}
    if otk:
        db.delete(otk)
    db.commit()
    return out
