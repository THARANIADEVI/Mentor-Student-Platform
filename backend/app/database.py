from urllib.parse import quote, unquote

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings


class Base(DeclarativeBase):
    pass


def _normalize_database_url(raw: str) -> str:
    """Normalize Postgres URLs and safely encode credentials.

    Handles Supabase/Render URLs where the password contains raw special
    characters (for example ``@``), which otherwise get misparsed as part of
    the hostname.
    """
    url = (raw or "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        rest = url[len("postgresql://") :]
        if "@" in rest:
            userinfo, hostinfo = rest.rsplit("@", 1)
            if ":" in userinfo:
                user, password = userinfo.split(":", 1)
            else:
                user, password = userinfo, ""
            user = quote(unquote(user), safe="")
            password = quote(unquote(password), safe="")
            url = f"postgresql+psycopg://{user}:{password}@{hostinfo}"
        else:
            url = "postgresql+psycopg://" + rest
    return url


database_url = _normalize_database_url(settings.database_url)
is_sqlite = database_url.startswith("sqlite")

def _pool_setting(name: str, sqlite_default: int, postgres_default: int) -> int:
    # SQLite connections are cheap; Postgres connections are bounded by the
    # server's max_connections/PgBouncer limits, so use smaller defaults there.
    if name in settings.model_fields_set:
        return int(getattr(settings, name))
    return sqlite_default if is_sqlite else postgres_default


pool_kwargs = {
    "pool_size": max(1, _pool_setting("db_pool_size", 40, 10)),
    "max_overflow": max(0, _pool_setting("db_max_overflow", 100, 20)),
    "pool_timeout": max(1, settings.db_pool_timeout),
}

if is_sqlite:
    # Longer busy timeout so concurrent writers wait instead of failing with
    # "database is locked" under load.
    connect_args = {"check_same_thread": False, "timeout": 30}
    engine_kwargs: dict = {**pool_kwargs}
elif database_url.startswith("postgresql+psycopg://"):
    # prepare_threshold=None is required for PgBouncer/Supabase transaction pooling.
    connect_args = {"prepare_threshold": None}
    engine_kwargs = {**pool_kwargs, "pool_recycle": 1800}
else:
    connect_args = {}
    engine_kwargs = {}

engine = create_engine(
    database_url, pool_pre_ping=True, connect_args=connect_args, **engine_kwargs
)

if is_sqlite:

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        try:
            # journal_mode=WAL is persistent for the database file. Setting it
            # on every new connection serializes on a write lock under load,
            # so it is applied once below instead.
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
        finally:
            cursor.close()

    with engine.connect() as _conn:
        _conn.exec_driver_sql("PRAGMA journal_mode=WAL")


DBSession = sessionmaker(bind=engine, expire_on_commit=False)


def get_db():
    db = DBSession()
    try:
        yield db
    finally:
        db.close()
