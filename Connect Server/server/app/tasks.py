"""Background maintenance: scheduled delivery, cleanup of codes, stale uploads and old events."""
import asyncio
import logging
from datetime import timedelta

from sqlalchemy import or_, select

from . import db as dbmod
from .config import settings
from .events import emit
from .focus import FOCUS_STATE, focus_key
from .logic import me_dict, related_users, user_public
from .models import Event, OtpRequest, Upload, User
from .routes.messages import deliver_scheduled
from .storage import store
from .util import now

log = logging.getLogger("connect.tasks")


def cleanup_once():
    with dbmod.SessionLocal() as db:
        t = now()
        db.query(OtpRequest).filter(OtpRequest.created_at < t - timedelta(days=2)).delete()
        db.query(Event).filter(Event.created_at < t - timedelta(days=settings.event_retention_days)).delete()
        stale = db.execute(select(Upload).where(Upload.expires_at.is_not(None), Upload.expires_at < t)).scalars().all()
        for up in stale:
            store().delete_upload(up.id, db)
            db.delete(up)
        db.commit()
        return len(stale)


_MISSING = object()


def focus_boundaries_once() -> int:
    """Publishes focus state changes caused by time alone (a scheduled window began, a manual focus ended)."""
    with dbmod.SessionLocal() as db:
        t = now()
        users = db.execute(select(User).where(or_(User.focus_schedule.is_not(None),
                                                  User.focus_until > t - timedelta(minutes=10))).limit(20000)).scalars().all()
        seen, changed = set(), 0
        for u in users:
            seen.add(u.id)
            key = focus_key(u, t)
            prev = FOCUS_STATE.get(u.id, _MISSING)
            FOCUS_STATE[u.id] = key
            if prev == key or (prev is _MISSING and key is None):
                continue
            emit(db, [u.id], "me.updated", {"me": me_dict(u)})
            if u.focus_visible is not False:
                for other in related_users(db, u.id) - {u.id}:
                    emit(db, [other], "user.updated", {"user": user_public(u, db.get(User, other))})
            changed += 1
        for uid in [k for k in FOCUS_STATE if k not in seen]:
            FOCUS_STATE.pop(uid, None)
        db.commit()
        return changed


def _deliver_once():
    with dbmod.SessionLocal() as db:  # opened and closed in the worker thread, never on the event loop
        deliver_scheduled(db)


async def loop():
    tick = 0
    while True:
        try:
            await asyncio.to_thread(_deliver_once)
            if tick % 12 == 0:
                await asyncio.to_thread(focus_boundaries_once)
            if tick % 120 == 0:
                await asyncio.to_thread(cleanup_once)
        except Exception as exc:
            log.warning("background task failed: %s", type(exc).__name__)
        tick += 1
        await asyncio.sleep(5)
