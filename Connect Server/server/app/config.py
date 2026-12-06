"""Server configuration. All secrets come from the environment, never from the repository."""
import os
from dataclasses import dataclass, field

try:  # optional: read a local .env file (never commit it)
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


@dataclass
class Settings:
    environment: str = field(default_factory=lambda: _env("CONNECT_ENV", "development"))  # development | test | production
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL", "sqlite:///./connect.db"))
    secret_key: str = field(default_factory=lambda: _env("SECRET_KEY", "dev-only-insecure-secret"))
    sms_provider: str = field(default_factory=lambda: _env("SMS_PROVIDER", "console"))  # console | test | smsru | smsc
    sms_api_key: str | None = field(default_factory=lambda: _env("SMS_API_KEY"))
    sms_login: str | None = field(default_factory=lambda: _env("SMS_LOGIN"))
    sms_sender: str | None = field(default_factory=lambda: _env("SMS_SENDER"))
    test_otp_code: str = field(default_factory=lambda: _env("TEST_OTP_CODE", "000000"))
    blob_backend: str = field(default_factory=lambda: _env("BLOB_BACKEND", "local"))  # local | db | s3
    blob_dir: str = field(default_factory=lambda: _env("BLOB_DIR", "./blobs"))
    s3_bucket: str | None = field(default_factory=lambda: _env("S3_BUCKET"))
    s3_endpoint: str | None = field(default_factory=lambda: _env("S3_ENDPOINT"))
    s3_region: str | None = field(default_factory=lambda: _env("S3_REGION", "auto"))
    s3_access_key: str | None = field(default_factory=lambda: _env("S3_ACCESS_KEY"))
    s3_secret_key: str | None = field(default_factory=lambda: _env("S3_SECRET_KEY"))
    metrics_token: str | None = field(default_factory=lambda: _env("METRICS_TOKEN"))
    turn_urls: str | None = field(default_factory=lambda: _env("TURN_URLS"))  # comma separated turn:/turns: URLs
    turn_secret: str | None = field(default_factory=lambda: _env("TURN_SECRET"))  # coturn use-auth-secret
    turn_username: str | None = field(default_factory=lambda: _env("TURN_USERNAME"))
    turn_password: str | None = field(default_factory=lambda: _env("TURN_PASSWORD"))
    stun_urls: str = field(default_factory=lambda: _env("STUN_URLS", "stun:stun.l.google.com:19302"))
    # Preliminary limits. Values marked "not approved" in the spec are configurable here.
    otp_ttl: int = field(default_factory=lambda: _int("OTP_TTL_SECONDS", 300))
    otp_resend: int = field(default_factory=lambda: _int("OTP_RESEND_SECONDS", 60))
    otp_attempts: int = field(default_factory=lambda: _int("OTP_MAX_ATTEMPTS", 5))
    otp_per_phone_day: int = field(default_factory=lambda: _int("OTP_PER_PHONE_DAY", 10))
    otp_per_ip_hour: int = field(default_factory=lambda: _int("OTP_PER_IP_HOUR", 30))
    otp_verify_per_ip_hour: int = field(default_factory=lambda: _int("OTP_VERIFY_PER_IP_HOUR", 60))
    # all SMS codes of the server per hour: protects the SMS budget even if per-IP limits are dodged (X-Forwarded-For is
    # client-controlled unless the proxy overwrites it) — together with the per-phone limits above
    otp_global_hour: int = field(default_factory=lambda: _int(
        "OTP_GLOBAL_PER_HOUR", 300 if _env("CONNECT_ENV", "development") == "production" else 100_000))
    # header with the client address set by a trusted proxy (e.g. cf-connecting-ip, true-client-ip, x-real-ip);
    # empty = the first X-Forwarded-For entry
    client_ip_header: str = field(default_factory=lambda: (_env("CLIENT_IP_HEADER") or "").strip().lower())
    session_days: int = field(default_factory=lambda: _int("SESSION_DAYS", 90))
    # PostgreSQL connection pool per server process (keep pool + overflow below the database's connection limit)
    db_pool_size: int = field(default_factory=lambda: _int("DB_POOL_SIZE", 10))
    db_max_overflow: int = field(default_factory=lambda: _int("DB_MAX_OVERFLOW", 20))
    db_pool_timeout: int = field(default_factory=lambda: _int("DB_POOL_TIMEOUT", 10))  # seconds, then 503 "overloaded"
    threadpool_size: int = field(default_factory=lambda: _int("THREADPOOL_SIZE", 16))  # keep ≤ DB_POOL_SIZE + DB_MAX_OVERFLOW
    max_message_envelope: int = 64_000
    max_attachment_plain: int = 4_000_000_000  # decimal 4 GB (spec 14.2)
    max_chunk: int = 8 * 1024 * 1024 + 1024
    user_storage_quota: int = field(default_factory=lambda: _int("USER_STORAGE_QUOTA", 10_000_000_000))
    user_daily_upload: int = field(default_factory=lambda: _int("USER_DAILY_UPLOAD", 20_000_000_000))
    upload_ttl_hours: int = field(default_factory=lambda: _int("UPLOAD_TTL_HOURS", 24))
    group_limit: int = 50
    chat_pins_limit: int = 30
    personal_pins_free: int = 10
    personal_pins_plus: int = 20
    event_retention_days: int = field(default_factory=lambda: _int("EVENT_RETENTION_DAYS", 30))
    min_client_build: int = field(default_factory=lambda: _int("MIN_CLIENT_BUILD", 2))
    requests_per_day: int = field(default_factory=lambda: _int("MESSAGE_REQUESTS_PER_DAY", 30))
    decline_cooldown_days: int = 30
    # Connect Plus payments (spec 26.3). Prices in kopecks; no auto-renewal: every purchase adds a fixed period.
    public_url: str | None = field(default_factory=lambda: _env("PUBLIC_URL"))  # https://… of this server, for payment pages
    payments_provider: str = field(default_factory=lambda: _env(
        "PAYMENTS_PROVIDER", "off" if _env("CONNECT_ENV", "development") == "production" else "demo"))  # demo | yookassa | off
    yookassa_shop_id: str | None = field(default_factory=lambda: _env("YOOKASSA_SHOP_ID"))
    yookassa_secret_key: str | None = field(default_factory=lambda: _env("YOOKASSA_SECRET_KEY"))
    yookassa_api: str = field(default_factory=lambda: _env("YOOKASSA_API", "https://api.yookassa.ru/v3"))
    yookassa_receipt_vat: int | None = field(default_factory=lambda: int(_env("YOOKASSA_RECEIPT_VAT")) if _env("YOOKASSA_RECEIPT_VAT") else None)
    plus_price_month: int = field(default_factory=lambda: _int("PLUS_PRICE_MONTH", 9900))
    plus_price_year: int = field(default_factory=lambda: _int("PLUS_PRICE_YEAR", 79000))
    # «Свой сервер» (1.4): a home/school server started by connect_home.py — SQLite, codes in the server window and
    # on the local panel, connection page with a QR code, key-file sign-in for the administrator
    home_mode: bool = field(default_factory=lambda: _env("CONNECT_HOME", "0") == "1")
    home_panel_token: str | None = field(default_factory=lambda: _env("CONNECT_HOME_TOKEN"))
    server_name: str = field(default_factory=lambda: (_env("SERVER_NAME", "") or "").strip()[:60])
    # folder with client installers (Connect.apk, Connect-…-windows-x64.zip) offered on the connection page
    apps_dir: str | None = field(default_factory=lambda: _env("APPS_DIR"))
    # testing only: the sign-in code is returned to the app itself (no SMS); never in production
    otp_show_in_app: bool = field(default_factory=lambda: _env("OTP_SHOW_IN_APP", "0") == "1")

    def validate(self) -> None:
        if self.environment not in ("development", "test", "production"):
            raise RuntimeError("CONNECT_ENV must be development, test or production")
        if self.blob_backend not in ("local", "db", "s3"):
            raise RuntimeError("BLOB_BACKEND must be local, db or s3")
        if self.blob_backend == "s3" and not (self.s3_bucket and self.s3_access_key and self.s3_secret_key):
            raise RuntimeError("BLOB_BACKEND=s3 requires S3_BUCKET, S3_ACCESS_KEY and S3_SECRET_KEY")
        if self.payments_provider not in ("demo", "yookassa", "off"):
            raise RuntimeError("PAYMENTS_PROVIDER must be demo, yookassa or off")
        if self.payments_provider == "yookassa" and not (self.yookassa_shop_id and self.yookassa_secret_key):
            raise RuntimeError("PAYMENTS_PROVIDER=yookassa requires YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY")
        if self.sms_provider == "test" and self.environment != "test":
            raise RuntimeError("SMS_PROVIDER=test (shared fixed code) is allowed only with CONNECT_ENV=test")
        if self.otp_show_in_app and self.environment == "production":
            raise RuntimeError("OTP_SHOW_IN_APP is a testing switch and is not allowed in production")
        if self.environment == "production":
            if self.secret_key.startswith("dev-only") or len(self.secret_key) < 32:
                raise RuntimeError("Set a strong SECRET_KEY (32+ chars) in production")
            if self.sms_provider in ("console", "test"):
                raise RuntimeError("Production requires a real SMS provider")
            if self.database_url.startswith("sqlite"):
                raise RuntimeError("Production requires PostgreSQL")

    @property
    def sqlalchemy_url(self) -> str:
        url = self.database_url
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        if url.startswith("postgresql://"):
            url = "postgresql+psycopg://" + url[len("postgresql://"):]
        return url


settings = Settings()
