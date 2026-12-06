from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings


class Base(DeclarativeBase):
    pass


def make_engine(url: str):
    if url.startswith("sqlite"):
        eng = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30}, pool_pre_ping=True)

        @event.listens_for(eng, "connect")
        def _pragma(conn, _):
            # SQLite has no SELECT ... FOR UPDATE: take the write lock at BEGIN so concurrent
            # requests are serialised (otherwise two senders could allocate the same chat seq).
            conn.isolation_level = None
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()

        @event.listens_for(eng, "begin")
        def _begin(conn):
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        return eng
    # prepare_threshold=None: no server-side prepared statements, so pooled endpoints (PgBouncer, Neon "-pooler") work too
    return create_engine(url, pool_pre_ping=True, pool_size=settings.db_pool_size, max_overflow=settings.db_max_overflow,
                         pool_timeout=settings.db_pool_timeout, pool_recycle=300, connect_args={"prepare_threshold": None})


engine = make_engine(settings.sqlalchemy_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def rebind(url: str):
    """Used by tests to point the app at an isolated database."""
    global engine
    engine = make_engine(url)
    SessionLocal.configure(bind=engine)
    return engine
