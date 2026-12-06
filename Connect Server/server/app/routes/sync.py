import json

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select

from ..deps import Ctx, auth
from ..logic import active_devices, chat_dict, device_dict, me_dict, related_users, user_public
from ..models import Block, Chat, ChatMember, Event, Folder, User
from ..util import iso

router = APIRouter(prefix="/api/v1", tags=["sync"])


@router.get("/sync")
def sync(since: int = Query(ge=0), limit: int = Query(default=500, le=1000), ctx: Ctx = Depends(auth)):
    db = ctx.db
    # read now, not from the authentication step: events are written together with the counter, so everything up to
    # `current` is visible below and the answer never mixes in half of a newer transaction
    current = db.execute(select(User.event_seq).where(User.id == ctx.user.id)).scalar_one()
    oldest = db.execute(select(func.min(Event.seq)).where(Event.user_id == ctx.user.id)).scalar()
    # If the cursor points before retained history, a full snapshot is required (a single "after id" is not enough).
    if since > current or (since < current and (oldest is None or since < oldest - 1)):
        return {"resync_required": True, "seq": current, "events": [], "has_more": False}
    rows = db.execute(select(Event).where(Event.user_id == ctx.user.id, Event.seq > since, Event.seq <= current)
                      .order_by(Event.seq).limit(limit)).scalars().all()
    return {"resync_required": False, "seq": current, "has_more": len(rows) == limit and rows[-1].seq < current,
            "events": [{"seq": e.seq, "type": e.type, "payload": json.loads(e.payload), "ts": iso(e.created_at)} for e in rows]}


@router.get("/state")
def state(ctx: Ctx = Depends(auth)):
    db, uid = ctx.db, ctx.user.id
    seq = ctx.user.event_seq
    chats = db.execute(select(Chat).join(ChatMember, ChatMember.chat_id == Chat.id).where(
        ChatMember.user_id == uid, Chat.deleted_at.is_(None))).scalars().all()
    rel = related_users(db, uid)
    users = [user_public(u, ctx.user) for u in db.execute(select(User).where(User.id.in_(rel))).scalars()]
    devs = active_devices(db, list(rel))
    folders = db.execute(select(Folder).where(Folder.user_id == uid).order_by(Folder.position)).scalars()
    blocks = db.execute(select(Block.blocked_id).where(Block.blocker_id == uid)).scalars()
    return {"seq": seq, "me": me_dict(ctx.user), "chats": [chat_dict(db, c, uid) for c in chats], "users": users,
            "devices": {u: [device_dict(d) for d in ds] for u, ds in devs.items()},
            "folders": [{"id": f.id, "name": f.name, "chat_ids": json.loads(f.chat_ids)} for f in folders],
            "blocks": list(blocks), "device": {"id": ctx.device.id, "device_no": ctx.device.device_no}}
