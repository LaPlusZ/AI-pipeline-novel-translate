from pathlib import Path
import pytest
from ebooklib import epub
from sqlalchemy import select

from novel_translator.config import Settings
from novel_translator.db.models import Chapter, ChapterSummary, Chunk, Glossary, TranslationRow
from novel_translator.db.session import session_factory
from novel_translator.export.txt_writer import export_book
from novel_translator.ingestion.chunker import chunk_paragraphs
from novel_translator.ingestion.parsers import parse_document
from novel_translator.memory.context import build_context
from novel_translator.pipeline.orchestrator import import_book, resume_book, translate_book
from novel_translator.pipeline.validator import validate
from novel_translator.schemas import EntityResponse, SummaryResponse, TranslationResponse


class FakeCloud:
    model = "fake"
    usage = (10, 20)
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0
    def translate(self, context):
        self.calls += 1
        if self.fail and self.calls == 2:
            raise RuntimeError("interrupted")
        return TranslationResponse.model_validate({"paragraphs": [
            {"paragraph_id": id, "text": "ไทย " + text} for id, text in context["targets"]]})


class FakeLocal:
    def extract(self, text):
        return EntityResponse(characters=[], glossary=[{"term": "moon", "thai": "จันทร์"}])
    def summarize(self, text):
        return SummaryResponse(summary="A short summary")


def setup(tmp_path):
    settings = Settings(database_url=f"sqlite:///{(tmp_path / 'test.db').as_posix()}", target_tokens=10, max_tokens=20)
    return settings, session_factory(settings.database_url)


def test_txt_bom_and_chapters(tmp_path):
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\nHello.\n\nWorld.\n\nChapter 2\n\nGoodbye.", encoding="utf-8-sig")
    assert parse_document(path) == [("Chapter 1", ["Hello.", "World."]), ("Chapter 2", ["Goodbye."])]


def test_epub_spine_order(tmp_path):
    book = epub.EpubBook()
    book.set_identifier("sample")
    book.set_title("Sample")
    book.set_language("en")
    a = epub.EpubHtml(title="A", file_name="a.xhtml", content="<html><body><p>First.</p><p>Speech.</p></body></html>")
    b = epub.EpubHtml(title="B", file_name="b.xhtml", content="<html><body><p>Second.</p></body></html>")
    book.add_item(a); book.add_item(b); book.add_item(epub.EpubNcx())
    book.spine = [a, b]
    path = tmp_path / "sample.epub"
    epub.write_epub(str(path), book)
    assert [parts for _, parts in parse_document(path)] == [["First.", "Speech."], ["Second."]]


def test_chunk_coverage_and_long_paragraph():
    items = [(str(i), "word " * i) for i in range(1, 15)]
    chunks = chunk_paragraphs(items, 15, 20, count=lambda s: len(s.split()))
    assert [p for chunk in chunks for p in chunk] == items
    with pytest.raises(ValueError, match="exceeds"):
        chunk_paragraphs([("x", "long")], 1, 2, count=lambda _: 3)


def test_response_validation():
    targets = [("a", "A"), ("b", "B")]
    validate(TranslationResponse.model_validate({"paragraphs": [{"paragraph_id": "a", "text": "เอ"}, {"paragraph_id": "b", "text": "บี"}]}), targets)
    for ids in [["a", "a"], ["b", "a"], ["a", "x"]]:
        response = TranslationResponse.model_validate({"paragraphs": [{"paragraph_id": id, "text": "ไทย"} for id in ids]})
        with pytest.raises(ValueError):
            validate(response, targets)
    with pytest.raises(ValueError):
        TranslationResponse.model_validate_json("not json")


def test_memory_future_exclusion_and_glossary(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "book.txt"
    path.write_text("Chapter 1\n\nmoon\n\nChapter 2\n\nmoon\n\nChapter 3\n\nmoon", encoding="utf-8")
    book_id = import_book(factory, path, settings)
    with factory.begin() as session:
        session.add(Glossary(book_id=book_id, term="moon", thai="จันทร์", approved=True, source_chapter=1))
        chapters = list(session.scalars(select(Chapter).where(Chapter.book_id == book_id).order_by(Chapter.number)))
        session.add_all([ChapterSummary(chapter_id=c.id, book_id=book_id, chapter_number=c.number, summary=f"summary {c.number}") for c in chapters])
    with factory() as session:
        context = build_context(session, book_id, 2, [("p", "moon")], [], [], 1000)
    assert context["glossary"] == [("moon", "จันทร์")]
    assert context["previous_summary"] == "summary 1"
    assert "summary 3" not in str(context)


def test_resume_checkpoint_and_export(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\n" + "\n\n".join(["One sentence."] * 12) + "\n\nChapter 2\n\nLast line.", encoding="utf-8")
    book_id = import_book(factory, path, settings)
    assert import_book(factory, path, settings) == book_id
    first = FakeCloud(fail=True)
    with pytest.raises(RuntimeError, match="interrupted"):
        translate_book(factory, book_id, 1, 2, settings, first, FakeLocal())
    with factory() as session:
        statuses = list(session.scalars(select(Chunk.status).order_by(Chunk.id)))
        assert statuses[:2] == ["completed", "failed"]
        assert session.scalar(select(TranslationRow)) is not None
    second = FakeCloud()
    resume_book(factory, book_id, settings, second, FakeLocal())
    with factory() as session:
        assert set(session.scalars(select(Chunk.status))) == {"completed"}
        assert len(list(session.scalars(select(TranslationRow)))) == 13
    assert second.calls == len(statuses) - 1
    paths = export_book(factory, book_id, tmp_path / "output", combined=True)
    assert [p.name for p in paths] == ["chapter_0001.txt", "chapter_0002.txt", "complete.txt"]
    assert paths[0].read_text(encoding="utf-8").count("ไทย") == 12
    assert paths[2].read_text(encoding="utf-8").index("Chapter 1") < paths[2].read_text(encoding="utf-8").index("Chapter 2")
