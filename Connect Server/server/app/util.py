import base64
import binascii
import hashlib
import hmac
import re
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone

import phonenumbers

from .config import settings


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra):
        self.status, self.code, self.message, self.extra = status, code, message, extra


def now() -> datetime:
    return datetime.now(timezone.utc)


def aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt: datetime | None) -> str | None:
    dt = aware(dt)
    return dt.isoformat().replace("+00:00", "Z") if dt else None


def new_id() -> str:
    return str(uuid.uuid4())


def b64e(data: bytes | None) -> str | None:
    return base64.b64encode(data).decode() if data is not None else None


def b64d(value: str, field: str = "value", max_len: int = 1 << 20) -> bytes:
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError, TypeError):
        raise ApiError(400, "bad_base64", f"Некорректное поле {field}")
    if len(raw) > max_len:
        raise ApiError(413, "too_large", f"Поле {field} слишком большое")
    return raw


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def keyed_hash(*parts: str) -> str:
    return hmac.new(settings.secret_key.encode(), "\x1f".join(parts).encode(), hashlib.sha256).hexdigest()


def normalize_phone(raw: str) -> str:
    try:
        num = phonenumbers.parse(raw, "RU")
    except phonenumbers.NumberParseException:
        raise ApiError(400, "bad_phone", "Некорректный номер телефона")
    if not phonenumbers.is_valid_number(num):
        raise ApiError(400, "bad_phone", "Некорректный номер телефона")
    return phonenumbers.format_number(num, phonenumbers.PhoneNumberFormat.E164)


def pretty_phone(e164: str) -> str:
    try:
        return phonenumbers.format_number(phonenumbers.parse(e164), phonenumbers.PhoneNumberFormat.INTERNATIONAL)
    except phonenumbers.NumberParseException:
        return e164


TAG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{2,31}$")
RESERVED_TAGS = {"admin", "administrator", "connect", "support", "root", "system", "moderator", "official", "help",
                 "security", "api", "null", "undefined", "saved", "plus", "connectplus", "service", "notifications",
                 "settings", "everyone", "all", "me", "owner"}


def check_tag(tag: str) -> str:
    if not TAG_RE.match(tag or ""):
        raise ApiError(400, "bad_tag", "Тег: 3–32 символа, латиница, цифры и _, первая — буква")
    low = tag.lower()
    if low in RESERVED_TAGS or low.startswith("connect"):
        raise ApiError(400, "reserved_tag", "Этот тег зарезервирован")
    return low


def check_text(value: str, field: str, max_len: int) -> str:
    value = (value or "").strip()
    if len(value) > max_len:
        raise ApiError(400, "too_long", f"{field}: не более {max_len} символов")
    return value


class RateLimiter:
    """In-process sliding window limiter (single-instance deployment; see docs for multi-instance)."""

    def __init__(self):
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str, limit: int, window: float, cost: int = 1) -> None:
        t = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= t - window:
                q.popleft()
            if len(q) + cost > limit:
                retry = int(window - (t - q[0])) + 1 if q else int(window)
                raise ApiError(429, "rate_limited", "Слишком много запросов, попробуйте позже", retry_after=retry)
            for _ in range(cost):
                q.append(t)

    def reset(self):
        with self._lock:
            self._hits.clear()


limiter = RateLimiter()


def is_plus(user) -> bool:
    return bool(user.plus_until and aware(user.plus_until) > now())
