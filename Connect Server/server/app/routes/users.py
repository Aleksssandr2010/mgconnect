from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..deps import Ctx, auth
from ..logic import active_devices, device_dict, related_users, user_public
from ..models import User
from ..util import ApiError, is_plus, limiter, normalize_phone

router = APIRouter(prefix="/api/v1/users", tags=["users"])


def _visible(ctx: Ctx, uid: str) -> User:
    u = ctx.db.get(User, uid)
    if not u or not (u.tag or uid in related_users(ctx.db, ctx.user.id)):
        raise ApiError(404, "not_found", "Пользователь не найден")
    return u


@router.get("/search")
def search(q: str = Query(min_length=1, max_length=40), ctx: Ctx = Depends(auth)):
    limiter.hit(f"search:{ctx.user.id}", 120, 60)
    q = q.strip().lstrip("@")
    results: list[User] = []
    if q and (q[0] == "+" or q.replace(" ", "").replace("-", "").isdigit()):
        try:
            phone = normalize_phone(q)
        except ApiError:
            phone = None
        if phone:
            u = ctx.db.execute(select(User).where(User.phone == phone)).scalar_one_or_none()
            # A hidden number is never revealed: the same empty answer as "not registered".
            if u and u.phone_discoverable and u.tag:
                results.append(u)
    elif len(q) >= 2:
        low = q.lower().replace("\\", "").replace("%", "").replace("_", "\\_")
        results = list(ctx.db.execute(select(User).where(User.tag_lower.like(low + "%", escape="\\")).order_by(
            User.tag_lower).limit(20)).scalars())
    return {"users": [user_public(u, ctx.user) for u in results]}


class Batch(BaseModel):
    ids: list[str] = Field(max_length=200)


@router.post("/batch")
def batch(body: Batch, ctx: Ctx = Depends(auth)):
    rel = related_users(ctx.db, ctx.user.id)
    out = []
    for uid in dict.fromkeys(body.ids):
        u = ctx.db.get(User, uid)
        if u and (u.tag or uid in rel):
            out.append(user_public(u, ctx.user))
    return {"users": out}


@router.post("/devices")
def devices(body: Batch, ctx: Ctx = Depends(auth)):
    rel = related_users(ctx.db, ctx.user.id)
    ids = [i for i in dict.fromkeys(body.ids) if i in rel or (ctx.db.get(User, i) and ctx.db.get(User, i).tag)]
    devs = active_devices(ctx.db, ids)
    return {"devices": {uid: [device_dict(d) for d in ds] for uid, ds in devs.items()}}


@router.get("/{uid}")
def get_user(uid: str, ctx: Ctx = Depends(auth)):
    return {"user": user_public(_visible(ctx, uid), ctx.user)}


@router.get("/{uid}/avatar")
def avatar(uid: str, ctx: Ctx = Depends(auth)):
    u = _visible(ctx, uid)
    if not u.avatar:
        raise ApiError(404, "not_found", "Нет аватарки")
    if u.avatar_mime == "image/gif" and not is_plus(u):  # animated avatars are Plus: otherwise the first frame
        from ..media import first_frame_jpeg
        return Response(first_frame_jpeg(u.avatar), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})
    return Response(u.avatar, media_type=u.avatar_mime or "image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/{uid}/banner")
def banner(uid: str, ctx: Ctx = Depends(auth)):
    u = _visible(ctx, uid)
    if not u.banner or not is_plus(u):
        raise ApiError(404, "not_found", "Нет баннера")
    return Response(u.banner, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
