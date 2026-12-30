# SPDX-License-Identifier: GPL-3.0-only
import logging

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

logger = logging.getLogger(__name__)
from app.core.config import settings, resolve_data_path

# SQLite lives under backend/data by default, independent of the drive used to launch the BAT.
url = settings.database_url
if url.startswith("sqlite:///") and not url.startswith("sqlite:////"):
    db_path = resolve_data_path(url.replace("sqlite:///", ""))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    url = "sqlite:///" + db_path.as_posix()
connect_args = {"check_same_thread": False, "timeout": 30} if url.startswith("sqlite") else {}
engine = create_engine(url, connect_args=connect_args, future=True, pool_pre_ping=True)

if url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_connection, _connection_record):
        """Use durable, concurrent-reader-friendly SQLite settings on local disks."""
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA temp_store=MEMORY")
            # SQLite cache_size is per connection (negative values are kibibytes).
            try:
                from app.services.database_performance import load_database_settings
                cache_mb = int(load_database_settings().get("sqlite_cache_mb", 64))
                cache_mb = cache_mb if cache_mb in (32, 64, 128) else 64
                cursor.execute(f"PRAGMA cache_size={-cache_mb * 1024}")
            except Exception:
                logger.warning(
                    "Could not load SQLite cache settings; using the 64 MiB fallback.",
                    exc_info=True,
                )
                cursor.execute("PRAGMA cache_size=-65536")
            # WAL is persistent for the database; tolerate another process setting it first.
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
            except Exception:
                logger.warning(
                    "Could not enable SQLite WAL mode; retaining the current journal mode.",
                    exc_info=True,
                )
        finally:
            cursor.close()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
class Base(DeclarativeBase): pass

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
