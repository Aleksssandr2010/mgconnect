"""SMS delivery providers. Codes are never logged except by the explicit local 'console' provider."""
import logging
import threading
import time
from collections import deque

import httpx

from .config import settings
from .util import ApiError

log = logging.getLogger("connect.sms")

# Local servers without an SMS provider ('console'): the last codes are kept in memory only, for the server window,
# the local panel of connect_home.py and the administrator screen in the app. Never with a real provider.
_recent: deque = deque(maxlen=50)
_recent_lock = threading.Lock()


def remember_code(phone: str, code: str, ttl: int) -> None:
    with _recent_lock:
        _recent.append({"phone": phone, "code": code, "at": time.time(), "expires": time.time() + ttl})


def recent_codes() -> list[dict]:
    """Unexpired codes of the 'console' provider, newest first."""
    t = time.time()
    with _recent_lock:
        return [dict(c, expires_in=int(c["expires"] - t)) for c in reversed(_recent) if c["expires"] > t]


def forget_code(phone: str) -> None:
    with _recent_lock:
        for c in list(_recent):
            if c["phone"] == phone:
                _recent.remove(c)


def send_code(phone: str, code: str) -> None:
    provider = settings.sms_provider
    text = f"Connect: код входа {code}. Никому его не сообщайте."
    if provider == "test":
        return  # isolated test environment: shared fixed code, nothing is sent
    if provider == "console":
        if settings.environment == "production":
            raise ApiError(503, "sms_unavailable", "SMS временно недоступны")
        remember_code(phone, code, settings.otp_ttl)
        if settings.home_mode:
            print(f"\n  >>> Код входа для {phone}: {code}  (действует {settings.otp_ttl // 60} мин)\n", flush=True)
        else:
            print(f"[DEV SMS] {phone}: {code}", flush=True)
        return
    try:
        if provider == "smsru":
            r = httpx.post("https://sms.ru/sms/send", data={"api_id": settings.sms_api_key, "to": phone.lstrip("+"),
                                                             "msg": text, "json": 1, **({"from": settings.sms_sender} if settings.sms_sender else {})}, timeout=15)
            data = r.json()
            ok = data.get("status") == "OK" and all(v.get("status") == "OK" for v in data.get("sms", {}).values())
        elif provider == "smsc":
            r = httpx.post("https://smsc.ru/sys/send.php", data={"login": settings.sms_login, "psw": settings.sms_api_key,
                                                                  "phones": phone, "mes": text, "fmt": 3, "charset": "utf-8",
                                                                  **({"sender": settings.sms_sender} if settings.sms_sender else {})}, timeout=15)
            ok = "error" not in r.json()
        else:
            raise RuntimeError("unknown SMS provider")
    except Exception as exc:  # network or provider failure; do not leak details
        log.warning("sms provider failure: %s", type(exc).__name__)
        raise ApiError(503, "sms_unavailable", "Не удалось отправить SMS, попробуйте позже")
    if not ok:
        log.warning("sms provider rejected request")
        raise ApiError(503, "sms_unavailable", "Не удалось отправить SMS, попробуйте позже")
