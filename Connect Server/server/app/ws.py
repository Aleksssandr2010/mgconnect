"""WebSocket gateway: notifications, typing, presence, and relay of call signalling / key verification messages."""
import asyncio
import json
import time

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.concurrency import run_in_threadpool
from sqlalchemy import select

from . import db as dbmod
from .deps import resolve_token
from .events import emit
from .hub import hub
from .logic import blocked_either, member_ids, member_row
from .models import Call, Chat, ChatMember, Device, User
from .util import ApiError, iso, now

router = APIRouter()
CALL_TIMEOUT = 45
calls: dict[str, dict] = {}
_typing: dict[tuple, float] = {}


def _auth(token):
    with dbmod.SessionLocal() as db:
        s, user, dev = resolve_token(db, token)
        return user.id, dev.id, dev.device_no, user.event_seq


def _presence_targets(uid: str):
    with dbmod.SessionLocal() as db:
        u = db.get(User, uid)
        if not u:
            return [], None
        if u.last_seen_visibility != "everyone":
            return [], None
        chats = select(ChatMember.chat_id).join(Chat, Chat.id == ChatMember.chat_id).where(
            ChatMember.user_id == uid, Chat.type == "direct")
        peers = set(db.execute(select(ChatMember.user_id).where(ChatMember.chat_id.in_(chats), ChatMember.user_id != uid)).scalars())
        out = [p for p in peers if (db.get(User, p) and db.get(User, p).last_seen_visibility == "everyone")]
        return out, iso(u.last_seen_at)


def _set_last_seen(uid: str):
    with dbmod.SessionLocal() as db:
        u = db.get(User, uid)
        if u:
            u.last_seen_at = now()
            db.commit()


async def _presence(uid: str, online: bool):
    if not online:
        await run_in_threadpool(_set_last_seen, uid)
    targets, last_seen = await run_in_threadpool(_presence_targets, uid)
    for p in targets:
        hub.send_user(p, {"t": "presence", "user_id": uid, "online": online, "last_seen": last_seen})


def _device_no_to_id(db, uid: str, no: int) -> int | None:
    d = db.execute(select(Device).where(Device.user_id == uid, Device.device_no == no, Device.removed_at.is_(None))).scalar_one_or_none()
    return d.id if d else None


def _call_log(call_id: str, state: str):
    c = calls.get(call_id)
    with dbmod.SessionLocal() as db:
        row = db.get(Call, call_id)
        if not row:
            return
        row.state = state
        if state == "active":
            row.answered_at = now()
        if state in ("ended", "missed", "declined", "busy", "failed"):
            row.ended_at = now()
            dur = int((row.ended_at - row.answered_at).total_seconds()) if row.answered_at else 0
            emit(db, [row.caller_id, row.callee_id], "call.log",
                 {"call_id": row.id, "chat_id": row.chat_id, "caller_id": row.caller_id, "callee_id": row.callee_id,
                  "state": state, "duration": dur, "started_at": iso(row.started_at)})
        db.commit()
    if state in ("ended", "missed", "declined", "busy", "failed") and c:
        calls.pop(call_id, None)


def _start_call(call_id, uid, dev_no, to_user, chat_id) -> str:
    with dbmod.SessionLocal() as db:
        chat = db.get(Chat, chat_id)
        if not chat or chat.type != "direct" or not member_row(db, chat_id, uid) or not member_row(db, chat_id, to_user):
            return "forbidden"
        if blocked_either(db, uid, to_user) or chat.request_state != "accepted":
            return "forbidden"
        busy = any(c["state"] in ("ringing", "active") and to_user in (c["caller"], c["callee"]) for c in calls.values())
        db.add(Call(id=call_id, chat_id=chat_id, caller_id=uid, callee_id=to_user, state="busy" if busy else "ringing",
                    started_at=now()))
        db.commit()
        return "busy" if busy else "ok"


def _payload_targets(to_user: str, payloads: dict) -> list[tuple[int, object]]:
    out = []
    with dbmod.SessionLocal() as db:
        for no, payload in list(payloads.items())[:16]:
            try:
                did = _device_no_to_id(db, to_user, int(no))
            except (TypeError, ValueError):
                continue
            if did:
                out.append((did, payload))
    return out


async def _handle_call(uid: str, dev_no: int, msg: dict):
    action, call_id = msg.get("action"), str(msg.get("call_id", ""))[:36]
    if not call_id:
        return
    c = calls.get(call_id)
    out = {"t": "call", "action": action, "call_id": call_id, "from_user": uid, "from_device": dev_no}
    if action == "offer" and c is None:
        to_user, chat_id = str(msg.get("to_user", "")), int(msg.get("chat_id", 0))
        res = await run_in_threadpool(_start_call, call_id, uid, dev_no, to_user, chat_id)
        if res != "ok":
            hub.send_user(uid, {"t": "call", "action": "busy" if res == "busy" else "rejected", "call_id": call_id})
            if res == "busy":
                await run_in_threadpool(_call_log, call_id, "busy")
            return
        calls[call_id] = {"caller": uid, "caller_dev": dev_no, "callee": to_user, "callee_dev": None, "chat_id": chat_id,
                          "state": "ringing", "started": time.monotonic()}
        payloads = msg.get("payloads") if isinstance(msg.get("payloads"), dict) else {}
        online = hub.online_devices(to_user)
        if not online:
            hub.send_user(uid, {"t": "call", "action": "unavailable", "call_id": call_id})
            await run_in_threadpool(_call_log, call_id, "missed")
            return
        for did, payload in await run_in_threadpool(_payload_targets, to_user, payloads):
            hub.send_device(to_user, did, {**out, "chat_id": chat_id, "payload": payload})
        asyncio.get_running_loop().call_later(CALL_TIMEOUT, lambda: asyncio.ensure_future(_timeout(call_id)))
        return
    if not c or uid not in (c["caller"], c["callee"]):
        return
    peer = c["callee"] if uid == c["caller"] else c["caller"]
    if action in ("ringing",) and uid == c["callee"]:
        hub.send_user(peer, {**out, "payload": msg.get("payload")})
    elif action == "answer" and uid == c["callee"] and c["state"] == "ringing":
        c["state"], c["callee_dev"] = "active", dev_no
        await run_in_threadpool(_call_log, call_id, "active")
        hub.send_user(peer, {**out, "payload": msg.get("payload")})
        hub.send_user(uid, {"t": "call", "action": "answered_elsewhere", "call_id": call_id}, exclude_device=None)
    elif action == "ice":
        hub.send_user(peer, {**out, "payload": msg.get("payload")})
    elif action in ("hangup", "decline"):
        state = "declined" if action == "decline" else ("ended" if c["state"] == "active" else "missed")
        hub.send_user(peer, out)
        hub.send_user(uid, {"t": "call", "action": "ended", "call_id": call_id})
        await run_in_threadpool(_call_log, call_id, state)


async def _timeout(call_id):
    c = calls.get(call_id)
    if c and c["state"] == "ringing":
        for u in (c["caller"], c["callee"]):
            hub.send_user(u, {"t": "call", "action": "timeout", "call_id": call_id})
        await run_in_threadpool(_call_log, call_id, "missed")


def _members(chat_id, uid):
    with dbmod.SessionLocal() as db:
        if not member_row(db, chat_id, uid):
            return []
        return member_ids(db, chat_id)


def _resolve_device(uid, no):
    with dbmod.SessionLocal() as db:
        return _device_no_to_id(db, uid, no)


def _shares_chat(a, b):
    with dbmod.SessionLocal() as db:
        mine = select(ChatMember.chat_id).where(ChatMember.user_id == a)
        return db.execute(select(ChatMember).where(ChatMember.chat_id.in_(mine), ChatMember.user_id == b)).first() is not None


@router.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    origin = ws.headers.get("origin")
    if origin:  # native clients never send Origin; reject browser cross-site connections
        await ws.close(code=4003)
        return
    token = ws.headers.get("authorization", "")[7:].strip() if ws.headers.get("authorization", "").lower().startswith("bearer ") else None
    try:
        uid, dev_id, dev_no, seq = await run_in_threadpool(_auth, token)
    except ApiError:
        await ws.close(code=4001)
        return
    await ws.accept()
    first = hub.add(uid, dev_id, ws)
    await ws.send_text(json.dumps({"t": "hello", "seq": seq, "device_id": dev_id, "device_no": dev_no}))
    if first:
        await _presence(uid, True)
    try:
        while True:
            raw = await ws.receive_text()
            if len(raw) > 200_000:
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            t = msg.get("t")
            if t == "ping":
                await ws.send_text('{"t":"pong"}')
            elif t == "typing":
                chat_id = int(msg.get("chat_id", 0))
                key = (uid, chat_id)
                if time.monotonic() - _typing.get(key, 0) < 2:
                    continue
                _typing[key] = time.monotonic()
                for m in await run_in_threadpool(_members, chat_id, uid):
                    if m != uid:
                        hub.send_user(m, {"t": "typing", "chat_id": chat_id, "user_id": uid, "kind": msg.get("kind", "text")})
            elif t == "call":
                await _handle_call(uid, dev_no, msg)
            elif t in ("verify", "transfer"):
                to_user = str(msg.get("to_user", uid))
                if t == "transfer" and to_user != uid:
                    continue
                if to_user != uid and not await run_in_threadpool(_shares_chat, uid, to_user):
                    continue
                target = await run_in_threadpool(_resolve_device, to_user, int(msg.get("to_device", 0)))
                if target:
                    delivered = hub.send_device(to_user, target, {"t": t, "from_user": uid, "from_device": dev_no,
                                                                  "payload": msg.get("payload")})
                    if not delivered:
                        await ws.send_text(json.dumps({"t": t, "error": "offline", "to_user": to_user,
                                                       "payload": {"txn": (msg.get("payload") or {}).get("txn")}}))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        last = hub.remove(uid, dev_id, ws)
        if last:
            await _presence(uid, False)
