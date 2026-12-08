import sqlite3

import pytest
from sqlalchemy import event, text

from novel_translator.config import Settings
from novel_translator.db.models import ApprovedMessage, Book, Chapter, Chunk, Paragraph, TranslationRow
from novel_translator.db.session import SCHEMA_VERSION, session_factory
from novel_translator.export.txt_writer import export_book
from novel_translator.memory.messages import list_messages
from novel_translator.memory.names import approve_name

EXPECTED_INDEXES = {
    "ix_chunks_status": ("chunks", ["status"]),
    "ix_translation_revisions_paragraph_id": ("translation_revisions", ["paragraph_id"]),
    "ix_chapter_summaries_book_id_chapter_number": ("chapter_summaries", ["book_id", "chapter_number"]),
    "ix_translation_jobs_book_id_status": ("translation_jobs", ["book_id", "status"]),
    "ix_llm_usage_book_id": ("llm_usage", ["book_id"]),
}


def _read_indexes(factory) -> dict[str, tuple[str, list[str]]]:
    found: dict[str, tuple[str, list[str]]] = {}
    with factory() as session:
        rows = session.execute(
            text("SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' AND name LIKE 'ix_%'")
        ).all()
        for name, table_name in rows:
            cols = [row[2] for row in session.execute(text(f"PRAGMA index_info('{name}')")).all()]
            found[name] = (table_name, cols)
    return found


def _seed_translated_book(factory, title: str, chapter_count: int, paragraphs_per_chapter: int = 2) -> int:
    with factory.begin() as session:
        book = Book(title=title, source_hash="a" * 64, source_path="story.txt")
        session.add(book)
        session.flush()
        for ch_num in range(1, chapter_count + 1):
            chapter = Chapter(book_id=book.id, number=ch_num, title=f"Chapter {ch_num}")
            session.add(chapter)
            session.flush()
            chunk = Chunk(
                chapter_id=chapter.id,
                number=1,
                paragraph_ids="[]",
                source_hash="b" * 64,
                status="completed",
            )
            session.add(chunk)
            session.flush()
            for p_num in range(1, paragraphs_per_chapter + 1):
                paragraph = Paragraph(
                    chapter_id=chapter.id,
                    number=p_num,
                    stable_id=f"b{book.id}-c{ch_num}-p{p_num}",
                    text=f"Sunny line {ch_num}-{p_num}.",
                    source_hash="c" * 64,
                )
                session.add(paragraph)
                session.flush()
                session.add(
                    TranslationRow(
                        paragraph_id=paragraph.id,
                        chunk_id=chunk.id,
                        text=f"ซันนีย์ บรรทัด {ch_num}-{p_num}",
                    )
                )
        approve_name(session, book.id, "Sunny", "ซันนี่", ["ซันนีย์"])
        return book.id


def test_fresh_db_contains_all_scaling_indexes(tmp_path):
    factory = session_factory(f"sqlite:///{(tmp_path / 'fresh.db').as_posix()}")
    try:
        indexes = _read_indexes(factory)
        for name, expected in EXPECTED_INDEXES.items():
            assert indexes.get(name) == expected
    finally:
        factory.kw["bind"].dispose()


@pytest.mark.parametrize("legacy_version", [0, 1])
def test_upgraded_db_gets_all_scaling_indexes_via_migration(tmp_path, legacy_version):
    db_path = tmp_path / f"legacy_v{legacy_version}.db"
    factory = session_factory(f"sqlite:///{db_path.as_posix()}")
    factory.kw["bind"].dispose()

    with sqlite3.connect(db_path) as conn:
        for name in EXPECTED_INDEXES:
            conn.execute(f"DROP INDEX IF EXISTS {name}")
        conn.execute(f"PRAGMA user_version = {legacy_version}")
        conn.commit()
        remaining = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'ix_%'"
            ).fetchall()
        }
        assert not remaining.intersection(EXPECTED_INDEXES)

    upgraded = session_factory(f"sqlite:///{db_path.as_posix()}")
    try:
        indexes = _read_indexes(upgraded)
        for name, expected in EXPECTED_INDEXES.items():
            assert indexes.get(name) == expected
        with upgraded() as session:
            assert session.execute(text("PRAGMA user_version")).scalar() == SCHEMA_VERSION
    finally:
        upgraded.kw["bind"].dispose()


def test_export_book_uses_constant_query_count_and_streams_combined(tmp_path):
    settings = Settings(database_url=f"sqlite:///{(tmp_path / 'export.db').as_posix()}")
    factory = session_factory(settings.database_url)
    try:
        small_book = _seed_translated_book(factory, "Small Book", chapter_count=2)
        large_book = _seed_translated_book(factory, "Large Book", chapter_count=20)
        engine = factory.kw["bind"]

        def run_counted_export(book_id: int, out_dir):
            queries: list[str] = []

            def before_execute(_conn, _cursor, statement, _params, _context, _executemany):
                if statement.lstrip().upper().startswith("SELECT"):
                    queries.append(statement)

            event.listen(engine, "before_cursor_execute", before_execute)
            try:
                paths = export_book(factory, book_id, out_dir, combined=True)
            finally:
                event.remove(engine, "before_cursor_execute", before_execute)
            return paths, queries

        small_paths, small_queries = run_counted_export(small_book, tmp_path / "out_small")
        large_paths, large_queries = run_counted_export(large_book, tmp_path / "out_large")

        assert len(small_queries) == len(large_queries)
        assert len(large_queries) <= 4
        assert len(large_paths) == 21
        assert large_paths[-1].name == "complete.txt"

        expected_combined = "\n\n".join(p.read_text(encoding="utf-8") for p in large_paths[:-1])
        assert large_paths[-1].read_text(encoding="utf-8") == expected_combined
        assert "ซันนี่ บรรทัด 1-1" in large_paths[0].read_text(encoding="utf-8")
        assert "ซันนีย์" not in large_paths[-1].read_text(encoding="utf-8")
    finally:
        factory.kw["bind"].dispose()


def test_list_messages_filters_in_sql_and_matches_expected_results(tmp_path):
    factory = session_factory(f"sqlite:///{(tmp_path / 'messages.db').as_posix()}")
    try:
        with factory.begin() as session:
            book = Book(title="Messages", source_hash="d" * 64, source_path="msg.txt")
            session.add(book)
            session.flush()
            chapter = Chapter(book_id=book.id, number=1, title="Chapter 1")
            session.add(chapter)
            session.flush()
            chunk = Chunk(chapter_id=chapter.id, number=1, paragraph_ids="[]", source_hash="e" * 64, status="completed")
            session.add(chunk)
            session.flush()
            samples = [
                ("Regular prose paragraph.", "ย่อหน้าทั่วไป"),
                ("[You have slain a beast.]", "[คุณสังหารอสูรแล้ว]"),
                ("[You have slain a beast.]", "[เจ้าสังหารอสูรแล้ว]"),
                ("[You have slain a beast.]", "[คุณสังหารอสูรแล้ว]"),
                ("[Single unsaved.]", "[ครั้งเดียว]"),
                ("[Single saved.]", "[บันทึกไว้]"),
                ("[]", "[]"),
                ("[No closing bracket", "ไม่ปิดวงเล็บ"),
                ("No opening bracket]", "ไม่เปิดวงเล็บ"),
            ]
            for idx, (src, thai) in enumerate(samples, 1):
                paragraph = Paragraph(
                    chapter_id=chapter.id,
                    number=idx,
                    stable_id=f"m-{idx}",
                    text=src,
                    source_hash=f"{idx:064d}",
                )
                session.add(paragraph)
                session.flush()
                session.add(TranslationRow(paragraph_id=paragraph.id, chunk_id=chunk.id, text=thai))
            session.add(
                ApprovedMessage(
                    book_id=book.id,
                    source="[Single saved.]",
                    thai="[ข้อความที่อนุมัติ]",
                    approved=True,
                    version=2,
                )
            )
            book_id = book.id

        engine = factory.kw["bind"]
        executed_sql: list[str] = []

        def capture_sql(_conn, _cursor, statement, _params, _context, _executemany):
            executed_sql.append(statement)

        event.listen(engine, "before_cursor_execute", capture_sql)
        try:
            with factory() as session:
                result = list_messages(session, book_id)
        finally:
            event.remove(engine, "before_cursor_execute", capture_sql)

        assert any("LIKE" in sql.upper() and "paragraphs.text" in sql for sql in executed_sql)
        assert result == [
            {
                "source": "[You have slain a beast.]",
                "count": 3,
                "variants": [
                    {"thai": "[คุณสังหารอสูรแล้ว]", "count": 2},
                    {"thai": "[เจ้าสังหารอสูรแล้ว]", "count": 1},
                ],
                "thai": "",
                "approved": False,
                "version": 0,
            },
            {
                "source": "[Single saved.]",
                "count": 1,
                "variants": [{"thai": "[บันทึกไว้]", "count": 1}],
                "thai": "[ข้อความที่อนุมัติ]",
                "approved": True,
                "version": 2,
            },
        ]
    finally:
        factory.kw["bind"].dispose()
