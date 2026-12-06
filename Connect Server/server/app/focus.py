"""Focus mode ("Фокус"): a user's quiet time — manual ("for 1 hour") or by weekly schedule.

The server stores the settings (so that all devices of the user agree) and publishes only the *current*
state to contacts — {"until", "label", "urgent"} — never the schedule itself. Notification suppression
happens on the recipient's own devices; the server never delays or drops messages because of focus.
"""
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .util import ApiError, aware, iso, now

DEFAULT_TZ = "Europe/Moscow"
DEFAULT_LABEL = "Фокус"
MAX_WINDOWS = 8
MAX_MANUAL = timedelta(days=7)
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _tz(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or DEFAULT_TZ)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TZ)


def check_tz(name: str) -> str:
    name = (name or "").strip()
    if not name or len(name) > 64:
        raise ApiError(400, "bad_timezone", "Неизвестный часовой пояс")
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ApiError(400, "bad_timezone", "Неизвестный часовой пояс")
    return name


def _hm(s: str) -> time:
    m = _HHMM.match(s or "")
    if not m:
        raise ApiError(400, "bad_schedule", "Время в расписании — в формате ЧЧ:ММ")
    return time(int(m.group(1)), int(m.group(2)))


def check_schedule(windows: list[dict]) -> list[dict]:
    """Validates and normalises the weekly schedule: [{"d": [1..7], "s": "HH:MM", "e": "HH:MM", "l": label}]."""
    if len(windows) > MAX_WINDOWS:
        raise ApiError(400, "bad_schedule", f"В расписании не больше {MAX_WINDOWS} интервалов")
    out = []
    for w in windows:
        days = sorted({int(d) for d in (w.get("d") or [])})
        if not days or any(d < 1 or d > 7 for d in days):
            raise ApiError(400, "bad_schedule", "Укажите дни недели (1 — понедельник … 7 — воскресенье)")
        s, e = _hm(w.get("s")), _hm(w.get("e"))
        if s == e:
            raise ApiError(400, "bad_schedule", "Начало и конец интервала совпадают")
        label = (w.get("l") or "").strip()[:40] or None
        out.append({"d": days, "s": s.strftime("%H:%M"), "e": e.strftime("%H:%M"), "l": label})
    return out


def schedule_of(u) -> list[dict]:
    if not u.focus_schedule:
        return []
    try:
        return check_schedule(json.loads(u.focus_schedule))
    except Exception:
        return []


def _window_hits(schedule: list[dict], tz: ZoneInfo, at: datetime):
    """Yields (end, label) for every schedule window containing `at` (overnight windows supported)."""
    local = at.astimezone(tz)
    for back in (0, 1):  # a window that started yesterday may still be running (e.g. 23:00–07:00)
        d: date = local.date() - timedelta(days=back)
        for w in schedule:
            if d.isoweekday() not in w["d"]:
                continue
            s, e = _hm(w["s"]), _hm(w["e"])
            start = datetime.combine(d, s, tzinfo=tz)
            end = datetime.combine(d if e > s else d + timedelta(days=1), e, tzinfo=tz)
            if start <= local < end:
                yield end, w.get("l")


def active_focus(u, at: datetime | None = None) -> dict | None:
    """Current focus of the user, or None. Manual focus wins over the schedule for the label."""
    at = at or now()
    tz = _tz(u.focus_tz)
    sched = schedule_of(u)
    until, label = None, None
    manual = aware(u.focus_until)
    if manual and manual > at:
        until, label = manual, u.focus_label or DEFAULT_LABEL
    hits = list(_window_hits(sched, tz, at))
    if hits:
        end, wl = max(hits, key=lambda h: h[0])
        if until is None:
            label = wl or DEFAULT_LABEL
        if until is None or end > until:
            until = end
    if until is None:
        return None
    # follow back-to-back windows (22:00–00:00 + 00:00–07:00) so that "until" is the real end
    for _ in range(6):
        nxt = [h[0] for h in _window_hits(sched, tz, until)]
        if not nxt or max(nxt) <= until:
            break
        until = max(nxt)
    return {"until": iso(until.astimezone(timezone.utc)), "label": label or DEFAULT_LABEL, "urgent": u.focus_urgent is not False}


def public_focus(u, viewer) -> dict | None:
    is_self = viewer is not None and viewer.id == u.id
    if not is_self and u.focus_visible is False:
        return None
    return active_focus(u)


def focus_settings(u) -> dict:
    manual = aware(u.focus_until)
    return {"until": iso(manual) if manual and manual > now() else None, "label": u.focus_label,
            "schedule": schedule_of(u), "tz": u.focus_tz or DEFAULT_TZ,
            "visible": u.focus_visible is not False, "urgent": u.focus_urgent is not False}


def check_until(v: datetime | None) -> datetime | None:
    if v is None:
        return None
    v = aware(v)
    t = now()
    if v <= t:
        return None
    if v > t + MAX_MANUAL + timedelta(minutes=5):
        raise ApiError(400, "focus_too_long", "Фокус можно включить не больше чем на 7 дней")
    return v


# Last published focus state per user ("until|label" or None). Lets the background task notice when a
# scheduled window starts or a manual focus ends. In-process memory: one server process is assumed
# (as for the rate limiter); several processes would only send duplicate, idempotent user.updated events.
FOCUS_STATE: dict[str, str | None] = {}


def focus_key(u, at: datetime | None = None) -> str | None:
    f = active_focus(u, at)
    return f"{f['until']}|{f['label']}|{int(f['urgent'])}" if f else None


def remember_focus(u) -> None:
    FOCUS_STATE[u.id] = focus_key(u)
