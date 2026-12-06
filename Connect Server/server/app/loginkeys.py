"""Sign-in with a key file (1.4) — «как SSH-ключ», but for the app.

File (text, UTF-8):
    # comments
    server=http://192.168.1.5:8000        (one or more; the app tries them in order)
    key=ck1.<key id>.<secret>

The server stores verifier = SHA-256("connect-key|" + secret) only. Sign-in is a challenge-response:
the app gets a short-lived challenge signed by the server (stateless, 2 minutes) and answers with
HMAC-SHA256(key = verifier bytes, "connect-key-login|" + challenge). The secret itself never leaves the device.
"""
import hashlib
import hmac
import re
import secrets
import threading
import time
from datetime import timedelta

from sqlalchemy import select

from .config import settings
from .models import LoginKey, User
from .util import ApiError, aware, keyed_hash, new_id, now

KEY_RE = re.compile(r"^ck1\.(k[0-9a-f]{16})\.([A-Za-z0-9_-]{32,64})$")
CHALLENGE_TTL = 120
_used: dict[str, float] = {}  # challenge -> expiry: a challenge works once (per server process)
_used_lock = threading.Lock()


def verifier_of(secret: str) -> str:
    return hashlib.sha256(("connect-key|" + secret).encode()).hexdigest()


def proof_of(verifier_hex: str, challenge: str) -> str:
    return hmac.new(bytes.fromhex(verifier_hex), ("connect-key-login|" + challenge).encode(), hashlib.sha256).hexdigest()


def create_key(db, user: User, name: str = "", created_by: str | None = None, ttl_minutes: int | None = None,
               one_time: bool = False) -> tuple[LoginKey, str]:
    """Returns the row and the secret token `ck1.<id>.<secret>` (shown/written once, never stored)."""
    kid = "k" + secrets.token_hex(8)
    secret = secrets.token_urlsafe(32)
    t = now()
    key = LoginKey(id=kid, user_id=user.id, verifier=verifier_of(secret), name=(name or "")[:64], created_by=created_by,
                   created_at=t, expires_at=t + timedelta(minutes=ttl_minutes) if ttl_minutes else None,
                   one_time=one_time)
    db.add(key)
    db.flush()
    return key, f"ck1.{kid}.{secret}"


def key_file_text(token: str, servers: list[str], user: User, note: str = "") -> str:
    who = (user.display_name or "") + (f" (@{user.tag})" if user.tag else "")
    lines = ["# Connect — файл ключа для входа без SMS",
             f"# Аккаунт: {who.strip() or user.id}",
             "# Храните файл в секрете: с ним можно войти в этот аккаунт. Не пересылайте его в чаты.",
             "# Вход: Connect → «Войти по ключу» → выберите этот файл (или вставьте его текст).",
             "# Отозвать ключ: Профиль → Администрирование → Ключи входа."]
    if note:
        lines.append("# " + note)
    lines += [f"server={s}" for s in dict.fromkeys(s for s in servers if s)]  # in order, without repeats
    lines.append(f"key={token}")
    return "\n".join(lines) + "\n"


def key_dict(k: LoginKey) -> dict:
    from .util import iso
    return {"id": k.id, "user_id": k.user_id, "name": k.name, "created_at": iso(k.created_at),
            "last_used_at": iso(k.last_used_at), "expires_at": iso(k.expires_at), "one_time": bool(k.one_time),
            "revoked": k.revoked_at is not None}


def new_challenge(key_id: str) -> str:
    payload = f"{key_id}.{int(time.time())}.{secrets.token_urlsafe(18)}"
    return payload + "." + keyed_hash("key-challenge", payload)[:32]


def check_challenge(key_id: str, challenge: str) -> None:
    bad = ApiError(401, "bad_key", "Ключ не подошёл. Проверьте файл ключа или получите новый у администратора")
    parts = challenge.split(".")
    if len(parts) != 4 or parts[0] != key_id or not parts[1].isdigit():
        raise bad
    payload = ".".join(parts[:3])
    if not hmac.compare_digest(parts[3], keyed_hash("key-challenge", payload)[:32]):
        raise bad
    age = time.time() - int(parts[1])
    if age < -5 or age > CHALLENGE_TTL:
        raise ApiError(401, "challenge_expired", "Время ожидания истекло, попробуйте ещё раз")
    t = time.time()
    with _used_lock:
        for c, exp in list(_used.items()):
            if exp < t:
                del _used[c]
        if challenge in _used:
            raise bad
        _used[challenge] = t + CHALLENGE_TTL + 10


def verify(db, key_id: str, challenge: str, proof: str) -> tuple[LoginKey, User]:
    check_challenge(key_id, challenge)
    bad = ApiError(401, "bad_key", "Ключ не подошёл. Проверьте файл ключа или получите новый у администратора")
    key = db.get(LoginKey, key_id)
    if not key or key.revoked_at or (key.expires_at and aware(key.expires_at) < now()):
        raise bad
    if not hmac.compare_digest(proof_of(key.verifier, challenge), (proof or "").lower()):
        raise bad
    user = db.get(User, key.user_id)
    if not user or user.deleted_at:
        raise bad
    t = now()
    key.last_used_at = t
    if key.one_time:
        key.revoked_at = t
    return key, user


def ensure_admin(db, servers: list[str]) -> tuple[User, str | None]:
    """Home server first start: an administrator account that signs in with a key (no phone number needed).
    Returns the admin and the key file text when a new key was created (None if an active key already exists)."""
    admin = db.execute(select(User).where(User.role == "admin", User.deleted_at.is_(None))
                       .order_by(User.created_at)).scalars().first()
    if admin is None:
        t = now()
        tag = "admin"
        if db.execute(select(User).where(User.tag_lower == tag)).scalar_one_or_none():
            tag = "admin_" + secrets.token_hex(2)
        admin = User(id=new_id(), phone="key:" + secrets.token_hex(8), tag=tag, tag_lower=tag.lower(),
                     display_name="Администратор", bio="", role="admin", created_at=t, event_seq=0)
        db.add(admin)
        db.flush()
    has_key = db.execute(select(LoginKey.id).where(LoginKey.user_id == admin.id, LoginKey.revoked_at.is_(None),
                                                   LoginKey.one_time.is_(False))).first()
    if has_key:
        return admin, None
    _, token = create_key(db, admin, "Файл ключа администратора")
    return admin, key_file_text(token, servers, admin)


def is_key_account(u: User) -> bool:
    return (u.phone or "").startswith("key:")
