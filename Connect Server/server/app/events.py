"""Per-user versioned event log. Every state change a client must converge on is recorded here."""
import json
from collections import Counter

from sqlalchemy import event as sa_event, insert
from sqlalchemy.orm import Session

from .hub import hub
from .models import Event, User
from .util import iso, now


def emit(db: Session, user_ids, type_: str, payload: dict) -> None:
    """Queue an event for every user; sequence numbers are allocated when the transaction commits (see _allocate)."""
    ts = now()
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str)
    queue = db.info.setdefault("emit_queue", [])
    for uid in dict.fromkeys(user_ids):
        queue.append((uid, type_, payload, body, ts))


@sa_event.listens_for(Session, "before_commit")
def _allocate(db: Session):
    # Allocating a sequence number locks the user's row until commit. Doing it here, at the very end of the
    # transaction and in one global order (sorted user ids), means two concurrent transactions touching overlapping
    # users (a group message and a direct one, delivery receipts from several senders…) can never deadlock — on
    # PostgreSQL the load test hit "deadlock detected" when the rows were locked in member order. One UPDATE per user.
    queue = db.info.pop("emit_queue", None)
    if not queue:
        return
    counts = Counter(uid for uid, *_ in queue)
    nxt = {}
    users = User.__table__
    for uid in sorted(counts):  # Core statements: the ORM bulk-update machinery was a tenth of the CPU under load
        last = db.execute(users.update().where(users.c.id == uid).values(event_seq=users.c.event_seq + counts[uid])
                          .returning(users.c.event_seq)).scalar_one()
        nxt[uid] = last - counts[uid] + 1
    pending = db.info.setdefault("notify_events", [])
    rows = []
    for uid, type_, payload, body, ts in queue:
        seq = nxt[uid]
        nxt[uid] = seq + 1
        rows.append({"user_id": uid, "seq": seq, "type": type_, "payload": body, "created_at": ts})
        pending.append((uid, {"seq": seq, "type": type_, "payload": payload, "ts": iso(ts)}))
    db.execute(insert(Event.__table__), rows)


def notify_inbox(db: Session, user_id: str, device_id: int) -> None:
    db.info.setdefault("notify_inbox", set()).add((user_id, device_id))


@sa_event.listens_for(Session, "after_commit")
def _after_commit(db: Session):
    events = db.info.pop("notify_events", [])
    inbox = db.info.pop("notify_inbox", set())
    grouped: dict[str, list] = {}
    for uid, ev in events:
        grouped.setdefault(uid, []).append(ev)
    for uid, evs in grouped.items():
        hub.send_user(uid, {"t": "events", "events": json.loads(json.dumps(evs, default=str))})
    for uid, dev in inbox:
        hub.send_device(uid, dev, {"t": "inbox"})


@sa_event.listens_for(Session, "after_rollback")
def _after_rollback(db: Session):
    db.info.pop("emit_queue", None)
    db.info.pop("notify_events", None)
    db.info.pop("notify_inbox", None)
