import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import db as dbmod
from .config import settings
from .models import AuthSession, Device, User
from .util import ApiError, aware, now, sha256_hex


# Closing a session that is still inside a transaction means a ROLLBACK round trip: done on this small dedicated pool,
# never on the event loop and never on the request thread pool (see get_db).
_closer = ThreadPoolExecutor(max_workers=8, thread_name_prefix="db-close")


async def get_db():
    # Used with scope="function": the session (and on SQLite the write lock taken at BEGIN) is released when the
    # endpoint returns, not after the response has been sent — sending needs the event loop, which must never wait
    # for a lock held by a finished request.
    # An async dependency on purpose: a sync one would need a free request-pool thread to open and to close the
    # session. Under load every such thread can be blocked waiting for a pooled connection while the requests holding
    # the connections wait for a thread to finish — a pool/thread-pool deadlock (found by scripts/loadtest.py).
    db = dbmod.SessionLocal()
    try:
        yield db
    finally:
        if db.in_transaction():
            await asyncio.get_running_loop().run_in_executor(_closer, db.close)
        else:
            db.close()


@dataclass
class Ctx:
    db: Session
    user: User
    device: Device
    session: AuthSession


def resolve_token(db: Session, token: str | None) -> tuple[AuthSession, User, Device]:
    if not token:
        raise ApiError(401, "unauthorized", "Требуется вход")
    # one round trip for session, user and device: this runs before every authenticated request
    row = db.execute(select(AuthSession, User, Device).join(User, User.id == AuthSession.user_id)
                     .join(Device, Device.id == AuthSession.device_id)
                     .where(AuthSession.token_hash == sha256_hex(token))).first()
    t = now()
    if not row:
        raise ApiError(401, "unauthorized", "Сессия завершена, войдите снова")
    s, user, device = row
    if s.revoked_at or aware(s.expires_at) < t or device.removed_at:
        raise ApiError(401, "unauthorized", "Сессия завершена, войдите снова")
    if t - aware(s.last_used_at) > timedelta(minutes=5):
        s.last_used_at = t
        s.expires_at = t + timedelta(days=settings.session_days)
        device.last_active_at = t
        db.commit()
    return s, user, device


def bearer(request: Request) -> str | None:
    h = request.headers.get("authorization", "")
    return h[7:].strip() if h.lower().startswith("bearer ") else None


def auth(request: Request, db: Session = Depends(get_db, scope="function")) -> Ctx:
    s, user, device = resolve_token(db, bearer(request))
    if db.in_transaction():
        # give the connection (on SQLite: the write lock) back before the endpoint runs in its own thread-pool hop;
        # expire_on_commit=False keeps the loaded user/device/session usable
        db.commit()
    return Ctx(db=db, user=user, device=device, session=s)


def client_ip(request: Request) -> str:
    """Address the per-IP limits are counted by. A header set by a trusted proxy wins (CLIENT_IP_HEADER); otherwise the
    first X-Forwarded-For entry. That one can be forged by a client, so nothing relies on it alone: SMS codes also have
    per-phone limits and a server-wide hourly cap (OTP_GLOBAL_PER_HOUR)."""
    if settings.client_ip_header:
        v = request.headers.get(settings.client_ip_header)
        if v and v.strip():
            return v.split(",")[0].strip()[:64]
    fwd = request.headers.get("x-forwarded-for")
    return (fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else ""))[:64]
