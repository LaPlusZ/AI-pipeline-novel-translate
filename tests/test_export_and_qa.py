import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from novel_translator import cli
from novel_translator.config import Settings
from novel_translator.db.models import Book, Chapter, Chunk, Paragraph, TranslationRow
from novel_translator.db.session import session_factory
from novel_translator.export import txt_writer
from novel_translator.export.qa import check_export
from novel_translator.export.txt_writer import export_book, safe_book_slug
from novel_translator.memory.names import approve_name


def _seed_book(factory, title: str, chapters: list[list[tuple[str, str | None]]]) -> int:
    with factory.begin() as session:
        book = Book(title=title, source_hash="a" * 64, source_path="story.txt")
        session.add(book)
        session.flush()
        for ch_idx, paragraphs in enumerate(chapters, 1):
            chapter = Chapter(book_id=book.id, number=ch_idx, title=f"Chapter {ch_idx}")
            session.add(chapter)
            session.flush()
            chunk = Chunk(
                chapter_id=chapter.id,
                number=1,
                paragraph_ids="[]",
                source_hash="b" * 64,
                status="completed" if all(tr is not None for _, tr in paragraphs) else "pending",
            )
            session.add(chunk)
            session.flush()
            for p_idx, (src, tr) in enumerate(paragraphs, 1):
                paragraph = Paragraph(
                    chapter_id=chapter.id,
                    number=p_idx,
                    stable_id=f"b{book.id}-c{ch_idx}-p{p_idx}",
                    text=src,
                    source_hash=f"{ch_idx:032d}{p_idx:032d}",
                )
                session.add(paragraph)
                session.flush()
                if tr is not None:
                    session.add(TranslationRow(paragraph_id=paragraph.id, chunk_id=chunk.id, text=tr))
        return book.id


def test_safe_book_slug_sanitizes_windows_unsafe_and_reserved_names():
    assert safe_book_slug("Shadow Slave") == "Shadow_Slave"
    assert safe_book_slug("shadow_slave") == "shadow_slave"
    assert safe_book_slug('Book: <1> "A/B\\C"|?*') == "Book___1___A_B_C____"
    assert safe_book_slug("Title\x00With\nControl\tChars") == "Title_With_Control_Chars"
    assert safe_book_slug("Trailing dots...   ") == "Trailing_dots"
    assert safe_book_slug("CON") == "_CON"
    assert safe_book_slug("nul") == "_nul"
    assert safe_book_slug("com1.txt") == "_com1.txt"
    assert safe_book_slug("LPT9") == "_LPT9"
    assert safe_book_slug("...") == "book"
    assert safe_book_slug("   ") == "book"
    assert safe_book_slug("") == "book"


def test_export_and_qa_roundtrip_with_windows_unsafe_book_title(tmp_path):
    factory = session_factory(f"sqlite:///{(tmp_path / 'unsafe.db').as_posix()}")
    try:
        title = 'Shadow: Vol 1? <Part/2>...'
        book_id = _seed_book(factory, title, [[("Sunny smiled.", "ซันนี่ยิ้ม")]])
        out_root = tmp_path / "output"
        paths = export_book(factory, book_id, out_root)
        expected_folder = out_root / safe_book_slug(title)
        assert paths == [expected_folder / "chapter_0001.txt"]
        assert expected_folder.is_dir()
        assert check_export(factory, book_id, expected_folder) == []
    finally:
        factory.kw["bind"].dispose()


def test_export_validates_all_chapters_before_writing_any_files(tmp_path):
    factory = session_factory(f"sqlite:///{(tmp_path / 'atomic.db').as_posix()}")
    try:
        book_id = _seed_book(
            factory,
            "Atomic Book",
            [
                [("First chapter.", "บทแรกใหม่")],
                [("Second chapter.", None)],
            ],
        )
        fresh_root = tmp_path / "fresh_out"
        with pytest.raises(ValueError, match="Chapter 2 incomplete"):
            export_book(factory, book_id, fresh_root, combined=True, allow_incomplete=False)
        assert not (fresh_root / "Atomic_Book").exists()

        existing_root = tmp_path / "existing_out"
        existing_folder = existing_root / "Atomic_Book"
        existing_folder.mkdir(parents=True)
        ch1 = existing_folder / "chapter_0001.txt"
        combined_file = existing_folder / "complete.txt"
        ch1.write_text("PREVIOUS CHAPTER 1", encoding="utf-8")
        combined_file.write_text("PREVIOUS COMPLETE", encoding="utf-8")

        with pytest.raises(ValueError, match="Chapter 2 incomplete"):
            export_book(factory, book_id, existing_root, combined=True, allow_incomplete=False)

        assert ch1.read_text(encoding="utf-8") == "PREVIOUS CHAPTER 1"
        assert combined_file.read_text(encoding="utf-8") == "PREVIOUS COMPLETE"
        assert not (existing_folder / "chapter_0002.txt").exists()
        assert list(existing_folder.glob("*.tmp")) == []
    finally:
        factory.kw["bind"].dispose()


def test_export_writes_files_atomically_with_os_replace_and_cleans_up_on_error(tmp_path, monkeypatch):
    factory = session_factory(f"sqlite:///{(tmp_path / 'replace.db').as_posix()}")
    try:
        book_id = _seed_book(
            factory,
            "Replace Book",
            [
                [("One.", "หนึ่ง")],
                [("Two.", "สอง")],
            ],
        )
        replaced_targets: list[str] = []
        real_replace = os.replace

        def spy_replace(src, dst):
            assert Path(src).suffix == ".tmp"
            replaced_targets.append(Path(dst).name)
            return real_replace(src, dst)

        monkeypatch.setattr(txt_writer.os, "replace", spy_replace)
        out_root = tmp_path / "out"
        paths = export_book(factory, book_id, out_root, combined=True)
        folder = out_root / "Replace_Book"
        assert replaced_targets == ["chapter_0001.txt", "chapter_0002.txt", "complete.txt"]
        assert len(paths) == 3
        assert list(folder.glob("*.tmp")) == []

        (folder / "chapter_0001.txt").write_text("KEEP ME", encoding="utf-8")

        def failing_replace(src, dst):
            raise OSError("simulated disk replace failure")

        monkeypatch.setattr(txt_writer.os, "replace", failing_replace)
        with pytest.raises(OSError, match="simulated disk replace failure"):
            export_book(factory, book_id, out_root, combined=True)
        assert (folder / "chapter_0001.txt").read_text(encoding="utf-8") == "KEEP ME"
        assert list(folder.glob("*.tmp")) == []
    finally:
        factory.kw["bind"].dispose()


def test_check_export_flags_dominant_english_cjk_and_empty_chapters_without_false_positives(tmp_path):
    factory = session_factory(f"sqlite:///{(tmp_path / 'qa.db').as_posix()}")
    try:
        book_id = _seed_book(
            factory,
            "QA Novel",
            [
                [("Line 1", "ข้อความ")],
                [("Line 2", "ข้อความ")],
                [("Line 3", "ข้อความ")],
                [("Line 4", "ข้อความ")],
                [("Line 5", "ข้อความ")],
            ],
        )
        with factory.begin() as session:
            approve_name(session, book_id, "Sunny", "ซันนี่")

        folder = tmp_path / "QA_Novel"
        folder.mkdir()
        (folder / "chapter_0001.txt").write_text(
            "บทที่ 1\n\nซันนี่ walked slowly down the cold dark stone corridor.\n",
            encoding="utf-8",
        )
        (folder / "chapter_0002.txt").write_text(
            "บทที่ 2\n\nซันนี่หันกลับไปมอง 阴影 ในความมืด\n",
            encoding="utf-8",
        )
        (folder / "chapter_0003.txt").write_text("", encoding="utf-8")
        (folder / "chapter_0004.txt").write_text("บทที่ 4\n\n   \n", encoding="utf-8")
        (folder / "chapter_0005.txt").write_text(
            "บทที่ 5\n\n"
            "ซันนี่ถือดาบ Midnight Shard ไว้แน่น\n\n"
            "ซันนี่จ้องมองข้อความระบบที่ปรากฏขึ้นตรงหน้าว่า [Echo of the First Night] ด้วยความตกใจอย่างยิ่งในห้องหินอันเงียบงัน\n",
            encoding="utf-8",
        )

        issues = check_export(factory, book_id, folder)
        assert "chapter 1 line 3: dominant English text (review translation)" in issues
        assert "chapter 2 line 3: unexpected CJK characters (review translation)" in issues
        assert "chapter 3: empty export" in issues
        assert "chapter 4: empty export" in issues
        assert not any(issue.startswith("chapter 5") for issue in issues)
        assert len(issues) == 4
    finally:
        factory.kw["bind"].dispose()


def test_cli_reader_commands_support_book_id_and_backward_compatible_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = Settings(database_url=f"sqlite:///{(tmp_path / 'cli_reader.db').as_posix()}")
    factory = session_factory(settings.database_url)
    try:
        title = "Chronicles: Part 1?"
        book_id = _seed_book(factory, title, [[("Hello.", "สวัสดี")]])
        exported = export_book(factory, book_id, Path("data/output"))
        expected_folder = Path("data/output") / safe_book_slug(title)
        assert exported == [expected_folder / "chapter_0001.txt"]

        monkeypatch.setattr(cli, "load_settings", lambda: settings)
        served: list[tuple[Path, int]] = []
        monkeypatch.setattr(cli, "serve_reader", lambda folder, port: served.append((folder, port)))

        runner = CliRunner()

        res = runner.invoke(cli.app, ["read", "--book-id", str(book_id), "--port", "9001"])
        assert res.exit_code == 0, res.output
        assert served[-1] == (expected_folder, 9001)

        res = runner.invoke(cli.app, ["read"])
        assert res.exit_code == 0, res.output
        assert served[-1] == (Path("data/output/shadow_slave"), 8765)

        res = runner.invoke(cli.app, ["read", "--path", "custom/chapters"])
        assert res.exit_code == 0, res.output
        assert served[-1] == (Path("custom/chapters"), 8765)

        site_dir = tmp_path / "site_out"
        res = runner.invoke(cli.app, ["build-reader", "--book-id", str(book_id), "--output", str(site_dir)])
        assert res.exit_code == 0, res.output
        assert (site_dir / "api/chapter/1.txt").is_file()

        build_calls: list[tuple[Path, Path]] = []
        monkeypatch.setattr(cli, "build_reader_site", lambda folder, out: (build_calls.append((folder, out)), 1)[1])
        res = runner.invoke(cli.app, ["build-reader"])
        assert res.exit_code == 0, res.output
        assert build_calls[-1] == (Path("data/output/shadow_slave"), Path("data/output/reader_site"))

        res = runner.invoke(cli.app, ["check-reader", "--book-id", str(book_id)])
        assert res.exit_code == 0, res.output
        assert "Reader check: 0 issue(s)" in res.output

        res = runner.invoke(cli.app, ["check-reader", "--book-id", str(book_id), "--path", str(expected_folder)])
        assert res.exit_code == 0, res.output
        assert "Reader check: 0 issue(s)" in res.output

        (expected_folder / "chapter_0001.txt").write_text("บทที่ 1\n\n", encoding="utf-8")
        res = runner.invoke(cli.app, ["check-reader", "--book-id", str(book_id)])
        assert res.exit_code == 1
        assert "chapter 1: empty export" in res.output
    finally:
        factory.kw["bind"].dispose()
