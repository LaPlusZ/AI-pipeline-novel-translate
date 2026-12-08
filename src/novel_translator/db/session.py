from collections.abc import Callable
from pathlib import Path

from sqlalchemy import Connection, Engine, create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from novel_translator.db.models import Base

SQLITE_TIMEOUT_SECONDS = 30
SQLITE_BUSY_TIMEOUT_MS = SQLITE_TIMEOUT_SECONDS * 1000


# Lightweight SQLite schema migrations keyed by ascending PRAGMA user_version.
# Upgrade path: Base.metadata.create_all creates any missing tables first, then
# _run_sqlite_migrations executes every registered step with version > current
# user_version inside a transaction and advances PRAGMA user_version.
# Rollback safety: migration steps must stay strictly additive and idempotent
# (e.g. CREATE INDEX IF NOT EXISTS / CREATE TABLE IF NOT EXISTS) so an older
# release remains compatible and reopening a DB with user_version >= latest is
# a safe no-op.
def _migrate_v1(_conn: Connection) -> None:
    """Record baseline schema version after initial create_all."""


def _migrate_v2(conn: Connection) -> None:
    """Add scaling indexes for existing databases (idempotent, rollback-safe)."""
    for statement in (
        "CREATE INDEX IF NOT EXISTS ix_chunks_status ON chunks (status)",
        "CREATE INDEX IF NOT EXISTS ix_translation_revisions_paragraph_id ON translation_revisions (paragraph_id)",
        "CREATE INDEX IF NOT EXISTS ix_chapter_summaries_book_id_chapter_number ON chapter_summaries (book_id, chapter_number)",
        "CREATE INDEX IF NOT EXISTS ix_translation_jobs_book_id_status ON translation_jobs (book_id, status)",
        "CREATE INDEX IF NOT EXISTS ix_llm_usage_book_id ON llm_usage (book_id)",
    ):
        conn.execute(text(statement))


SQLITE_MIGRATIONS: tuple[tuple[int, Callable[[Connection], None]], ...] = (
    (1, _migrate_v1),
    (2, _migrate_v2),
)
SCHEMA_VERSION = SQLITE_MIGRATIONS[-1][0]


def _is_memory_sqlite(url: str) -> bool:
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        return False
    db = parsed.database
    return not db or db == ":memory:" or db.startswith("file::memory:")


def _run_sqlite_migrations(engine: Engine) -> None:
    with engine.begin() as conn:
        current = int(conn.execute(text("PRAGMA user_version")).scalar() or 0)
        if current >= SCHEMA_VERSION:
            return
        for version, migrate in SQLITE_MIGRATIONS:
            if version > current:
                migrate(conn)
                conn.execute(text(f"PRAGMA user_version = {int(version)}"))


def session_factory(url: str) -> sessionmaker[Session]:
    parsed = make_url(url)
    is_sqlite = parsed.get_backend_name() == "sqlite"
    is_memory = _is_memory_sqlite(url)
    if is_sqlite and not is_memory and parsed.database:
        Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
    connect_args = {"timeout": SQLITE_TIMEOUT_SECONDS} if is_sqlite and not is_memory else {}
    engine = create_engine(url, connect_args=connect_args)
    if is_sqlite:
        @event.listens_for(engine, "connect")
        def configure_sqlite(connection, _):
            cursor = connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
                cursor.execute("PRAGMA synchronous=NORMAL")
                if not is_memory:
                    cursor.execute("PRAGMA journal_mode=WAL")
            finally:
                cursor.close()
    Base.metadata.create_all(engine)
    if is_sqlite:
        _run_sqlite_migrations(engine)
    return sessionmaker(engine, expire_on_commit=False)
