"""«Лавка» и «Искры» (1.4): catalog, rewards, purchases and gifts, equipping. See app/shop.py."""
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from .. import shop
from ..deps import Ctx, auth
from ..logic import blocked_either, me_dict
from ..models import User
from ..util import ApiError, limiter

router = APIRouter(prefix="/api/v1/shop", tags=["shop"])


@router.get("")
def get_shop(ctx: Ctx = Depends(auth)):
    return shop.catalog(ctx.db, ctx.user)


class ClaimBody(BaseModel):
    quest: str = Field(max_length=24)


@router.post("/claim")
def claim(body: ClaimBody, ctx: Ctx = Depends(auth)):
    limiter.hit(f"shop-claim:{ctx.user.id}", 60, 3600)
    r = shop.claim(ctx.db, ctx.user, body.quest)
    ctx.db.commit()
    return {**r, **shop.catalog(ctx.db, ctx.user)}


class BuyBody(BaseModel):
    product: str = Field(max_length=24)
    gift_to: str | None = Field(default=None, max_length=36)


@router.post("/buy")
def buy(body: BuyBody, ctx: Ctx = Depends(auth)):
    limiter.hit(f"shop-buy:{ctx.user.id}", 60, 3600)
    recipient = None
    if body.gift_to and body.gift_to != ctx.user.id:
        recipient = ctx.db.get(User, body.gift_to)
        if not recipient or recipient.deleted_at or not recipient.tag:
            raise ApiError(404, "not_found", "Пользователь не найден")
        if blocked_either(ctx.db, ctx.user.id, recipient.id):
            raise ApiError(403, "blocked", "Нельзя отправить подарок этому пользователю")
    r = shop.buy(ctx.db, ctx.user, body.product, recipient)
    ctx.db.commit()
    return {**r, **shop.catalog(ctx.db, ctx.user)}


class EquipBody(BaseModel):
    slot: Literal["deco", "nameplate", "profile_fx"]
    item: str | None = Field(default=None, max_length=24)


@router.post("/equip")
def equip(body: EquipBody, ctx: Ctx = Depends(auth)):
    shop.equip(ctx.db, ctx.user, body.slot, body.item)
    ctx.db.commit()
    return {"me": me_dict(ctx.user), "equipped": {"deco": ctx.user.deco, "nameplate": ctx.user.nameplate,
                                                  "profile_fx": ctx.user.profile_fx}}


@router.get("/history")
def history(ctx: Ctx = Depends(auth)):
    return {"sparks": ctx.user.sparks or 0, "history": shop.history(ctx.db, ctx.user)}
