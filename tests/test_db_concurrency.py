import sqlite3
from threading import Barrier, Event, Thread
from time import sleep

from sqlalchemy import select, text

from novel_translator import cli
from novel_translator.config import Settings
from novel_translator.db.models import Book
from novel_translator.db.session import SCHEMA_VERSION, SQLITE_BUSY_TIMEOUT_MS, session_factory


def test_file_sqlite_enables_wal_busy_timeout_synchronous_and_foreign_keys(tmp_path):
    db_path = tmp_path / "nested" / "app.db"
    factory = session_factory(f"sqlite:///{db_path.as_posix()}")
    try:
        with factory() as session:
            assert session.execute(text("PRAGMA journal_mode")).scalar().lower() == "wal"
            assert session.execute(text("PRAGMA busy_timeout")).scalar() == SQLITE_BUSY_TIMEOUT_MS
            assert session.execute(text("PRAGMA synchronous")).scalar() == 1
            assert session.execute(text("PRAGMA foreign_keys")).scalar() == 1
            assert session.execute(text("PRAGMA user_version")).scalar() == SCHEMA_VERSION
    finally:
        factory.kw["bind"].dispose()


def test_memory_sqlite_skips_wal_but_configures_pragmas_and_user_version():
    factory = session_factory("sqlite:///:memory:")
    try:
        with factory() as session:
            assert session.execute(text("PRAGMA journal_mode")).scalar().lower() == "memory"
            assert session.execute(text("PRAGMA busy_timeout")).scalar() == SQLITE_BUSY_TIMEOUT_MS
            assert session.execute(text("PRAGMA foreign_keys")).scalar() == 1
            assert session.execute(text("PRAGMA user_version")).scalar() == SCHEMA_VERSION
    finally:
        factory.kw["bind"].dispose()


def test_concurrent_reader_and_writer_do_not_hit_database_is_locked(tmp_path):
    url = f"sqlite:///{(tmp_path / 'concurrent.db').as_posix()}"
    writer_factory = session_factory(url)
    reader_factory = session_factory(url)
    try:
        with writer_factory.begin() as session:
            session.add(Book(title="Seed", source_hash="0" * 64, source_path="seed.txt"))

        writer_started = Event()
        start_barrier = Barrier(3)
        errors: list[Exception] = []
        reads: list[int] = []

        def writer_one():
            try:
                start_barrier.wait(timeout=5)
                with writer_factory.begin() as session:
                    session.add(Book(title="Held Write", source_hash="1" * 64, source_path="w1.txt"))
                    session.flush()
                    writer_started.set()
                    sleep(0.15)
                for i in range(5):
                    with writer_factory.begin() as session:
                        session.add(Book(title=f"W1-{i}", source_hash=f"{i:064d}", source_path=f"w1-{i}.txt"))
            except Exception as exc:
                errors.append(exc)

        def writer_two():
            try:
                start_barrier.wait(timeout=5)
                assert writer_started.wait(timeout=5)
                for i in range(5):
                    with reader_factory.begin() as session:
                        session.add(Book(title=f"W2-{i}", source_hash=f"{i + 100:064d}", source_path=f"w2-{i}.txt"))
            except Exception as exc:
                errors.append(exc)

        def reader():
            try:
                start_barrier.wait(timeout=5)
                assert writer_started.wait(timeout=5)
                for _ in range(10):
                    with reader_factory() as session:
                        count = len(list(session.scalars(select(Book.id))))
                        reads.append(count)
                    sleep(0.01)
            except Exception as exc:
                errors.append(exc)

        threads = [Thread(target=writer_one), Thread(target=writer_two), Thread(target=reader)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
            assert not thread.is_alive()

        assert errors == []
        assert reads and min(reads) >= 1
        with reader_factory() as session:
            assert len(list(session.scalars(select(Book.id)))) == 12
    finally:
        writer_factory.kw["bind"].dispose()
        reader_factory.kw["bind"].dispose()


def test_user_version_migration_is_idempotent_and_rollback_safe(tmp_path):
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title VARCHAR(255), "
            "source_hash VARCHAR(64), source_path TEXT)"
        )
        conn.execute("INSERT INTO books (title, source_hash, source_path) VALUES ('Legacy', 'abc', 'legacy.txt')")
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        conn.commit()

    url = f"sqlite:///{db_path.as_posix()}"
    first = session_factory(url)
    try:
        with first() as session:
            assert session.execute(text("PRAGMA user_version")).scalar() == SCHEMA_VERSION
            titles = list(session.scalars(select(Book.title)))
            assert titles == ["Legacy"]
    finally:
        first.kw["bind"].dispose()

    second = session_factory(url)
    try:
        with second() as session:
            assert session.execute(text("PRAGMA user_version")).scalar() == SCHEMA_VERSION
            assert list(session.scalars(select(Book.title))) == ["Legacy"]
            session.execute(text(f"PRAGMA user_version = {SCHEMA_VERSION + 5}"))
            session.commit()
    finally:
        second.kw["bind"].dispose()

    third = session_factory(url)
    try:
        with third() as session:
            assert session.execute(text("PRAGMA user_version")).scalar() == SCHEMA_VERSION + 5
            assert list(session.scalars(select(Book.title))) == ["Legacy"]
    finally:
        third.kw["bind"].dispose()


def test_cli_translate_constructs_session_factory_once(monkeypatch, tmp_path):
    settings = Settings(database_url=f"sqlite:///{(tmp_path / 'cli.db').as_posix()}")
    sentinel_factory = object()
    factory_calls: list[str] = []
    seen_factories: list[object] = []

    monkeypatch.setattr(cli, "services", lambda cloud_only: (settings, "cloud", None))

    def fake_session_factory(url: str):
        factory_calls.append(url)
        return sentinel_factory

    def fake_translate_book(factory, book_id, start, end, cfg, cloud, local):
        seen_factories.append(factory)
        return (2, 0)

    def fake_status_book(factory, book_id):
        seen_factories.append(factory)
        return {"book_id": book_id, "completed": 2}

    monkeypatch.setattr(cli, "session_factory", fake_session_factory)
    monkeypatch.setattr(cli, "translate_book", fake_translate_book)
    monkeypatch.setattr(cli, "status_book", fake_status_book)

    cli.translate(book_id=7, start=1, end=3, cloud_only=True)

    assert factory_calls == [settings.database_url]
    assert seen_factories == [sentinel_factory, sentinel_factory]
