# database.py — ПОЛНЫЙ ФАЙЛ
from sqlalchemy import String, cast, create_engine, event, func, text
from sqlalchemy.orm import sessionmaker
from urllib.parse import urlparse
from config import DATABASE_URL

# Определяем, sqlite ли это
def _is_sqlite(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return (parsed.scheme or "").startswith("sqlite")
    except Exception:
        return url.startswith("sqlite")

IS_SQLITE = _is_sqlite(DATABASE_URL)
POSTGRES_REVISION = "0008_festivals_postgresql"


def year_month(column):
    """Формат YYYY-MM для DATE и UTC TIMESTAMP в обоих движках."""
    return func.substr(cast(column, String), 1, 7)


def require_runtime_schema():
    """Никогда не инициализировать пустую PostgreSQL при запуске службы."""
    if IS_SQLITE:
        return
    with engine.connect() as conn:
        revision = conn.execute(text("SELECT version_num FROM public.alembic_version")).scalar_one()
        if revision != POSTGRES_REVISION:
            raise RuntimeError("Проверьте версию миграции базы festivals до запуска служб.")

# Создаём engine
# Важно: для SQLite — check_same_thread=False (бот + планировщик/потоки),
# pool_pre_ping=True — заранее проверяем соединение.
engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    connect_args={"check_same_thread": False} if IS_SQLITE else {
        "connect_timeout": 5,
        "options": "-c timezone=UTC -c datestyle=ISO,YMD -c search_path=public -c lock_timeout=5000",
    },
    hide_parameters=True,
    future=True,
    **({} if IS_SQLITE else {"pool_size": 5, "max_overflow": 5, "pool_timeout": 10}),
)

# Для SQLite — ставим полезные PRAGMA на каждом подключении
if IS_SQLITE:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys = ON;")
        # ждём блокировку до 5 сек, чтобы реже ловить "database is locked"
        cursor.execute("PRAGMA busy_timeout = 5000;")
        # журнал в WAL — меньше конфликтов чтения/записи
        cursor.execute("PRAGMA journal_mode = WAL;")
        # чуть быстрее и достаточно надёжно для бота
        cursor.execute("PRAGMA synchronous = NORMAL;")
        cursor.close()

# Фабрика сессий
# expire_on_commit=False — объекты остаются «живыми» после commit()
SessionLocal = sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
    future=True,
)

# (опционально) контекстный менеджер, если удобно использовать "with"
# from contextlib import contextmanager
# @contextmanager
# def session_scope():
#     session = SessionLocal()
#     try:
#         yield session
#         session.commit()
#     except:
#         session.rollback()
#         raise
#     finally:
#         session.close()
