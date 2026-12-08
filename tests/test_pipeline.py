from pathlib import Path
from http.server import ThreadingHTTPServer
import json
import sqlite3
from threading import Thread
from time import sleep
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request

from http_helper import local_urlopen
import pytest
from ebooklib import epub
from sqlalchemy import select

from novel_translator import cli
from novel_translator.dashboard_server import make_dashboard_handler
from novel_translator.config import Settings
from novel_translator.db.models import Chapter, ChapterSummary, Character, Chunk, Glossary, Paragraph, TranslationRevision, TranslationRow
from novel_translator.db.session import session_factory
from novel_translator.export.txt_writer import export_book
from novel_translator.export.qa import check_export
from novel_translator.ingestion.chunker import chunk_paragraphs
from novel_translator.ingestion.parsers import parse_document, parse_input
from novel_translator.ingestion.shadowslave import parse_chapter, scrape_chapters
from novel_translator.llm.clients import CloudClient
from novel_translator.memory.context import build_context
from novel_translator.memory.names import approve_name, normalize_names
from novel_translator.pipeline.orchestrator import import_book, resume_book, translate_book
from novel_translator.pipeline.validator import validate
from novel_translator.reader_server import build_reader_site, chapter_index, group_chapters, make_handler
from novel_translator.review_server import backup_database, make_review_handler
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


def test_shadow_slave_chapter_extracts_story_and_preserves_existing_file(tmp_path):
    html = b'''<nav>Menu</nav><article><h2>Shadow Slave Chapter 3 - New Trial</h2>
    <div class="prose"><p>First <em>sentence</em>.</p><hr><p>Last sentence.</p>
    <div class="chapter-source-note">Read online</div></div></article><footer>More chapters</footer>'''
    assert parse_chapter(html, 3) == (
        "Chapter 3\n\nShadow Slave Chapter 3 - New Trial\n\n"
        "First sentence.\n\n* * *\n\nLast sentence.\n"
    )
    with pytest.raises(ValueError, match="did not match"):
        parse_chapter(html, 4)
    path = tmp_path / "chapter_0003.txt"
    path.write_text("existing", encoding="utf-8")
    assert scrape_chapters(3, 3, tmp_path) == (0, 1)
    assert path.read_text(encoding="utf-8") == "existing"


def test_reader_serves_exported_chapters_only(tmp_path):
    (tmp_path / "chapter_0002.txt").write_text("บทที่ 2\n\nเนื้อหา", encoding="utf-8")
    (tmp_path / "complete.txt").write_text("not a chapter", encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(tmp_path))
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with local_urlopen(base + "/api/chapters.json") as response:
            assert json.load(response) == {"book": tmp_path.name, "chapters": [2],
                                           "sections": [{"id": "unassigned", "title": "ยังไม่จัดบท", "chapters": [2]}],
                                           "titles": {}}
        with local_urlopen(base + "/api/chapter/2.txt") as response:
            assert response.read().decode("utf-8").replace("\r\n", "\n") == "บทที่ 2\n\nเนื้อหา"
        with local_urlopen(base + "/") as response:
            assert b"reader.js" in response.read()
        with pytest.raises(HTTPError) as error:
            local_urlopen(base + "/api/chapter/3.txt")
        assert error.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_review_saves_translation_without_changing_source_and_rejects_stale_edits(tmp_path):
    settings, factory = setup(tmp_path)
    source = tmp_path / "story.txt"
    source.write_text("Chapter 1\n\nA quiet morning.", encoding="utf-8")
    book_id = import_book(factory, source, settings)
    translate_book(factory, book_id, 1, 1, settings, FakeCloud(), None)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_review_handler(factory, book_id))
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with local_urlopen(base + "/api/review/1") as response:
            paragraph = json.load(response)["paragraphs"][0]
        assert paragraph["source"] == "A quiet morning."
        assert paragraph["translation"] == "ไทย A quiet morning."
        url = base + f"/api/review/1/{paragraph['id']}"
        body = json.dumps({"text": "เช้าที่เงียบสงบ", "expected": paragraph["translation"]}).encode("utf-8")
        request = Request(url, body, {"Content-Type": "application/json"}, method="POST")
        with local_urlopen(request) as response:
            assert json.load(response)["text"] == "เช้าที่เงียบสงบ"
        with local_urlopen(url) as response:
            revisions = json.load(response)["revisions"]
        assert revisions[0]["previous"] == "ไทย A quiet morning."
        backup = backup_database(factory, tmp_path / "backups")
        assert backup.is_file()
        with sqlite3.connect(backup) as snapshot:
            assert snapshot.execute("SELECT text FROM translations").fetchone()[0] == "เช้าที่เงียบสงบ"
        restored = Request(url + "/restore", json.dumps({
            "revision_id": revisions[0]["id"], "expected": "เช้าที่เงียบสงบ"}).encode(),
            {"Content-Type": "application/json"}, method="POST")
        with local_urlopen(restored) as response:
            assert json.load(response)["text"] == "ไทย A quiet morning."
        with factory() as session:
            assert session.query(TranslationRevision).count() == 2
        with local_urlopen(Request(url, json.dumps({"text": "เช้าที่เงียบสงบ", "expected": "ไทย A quiet morning."}).encode(),
                             {"Content-Type": "application/json"}, method="POST")):
            pass
        with factory() as session:
            assert session.get(Paragraph, paragraph["id"]).text == "A quiet morning."
        exported = export_book(factory, book_id, tmp_path / "out")
        assert "เช้าที่เงียบสงบ" in exported[0].read_text(encoding="utf-8")
        with pytest.raises(HTTPError) as error:
            local_urlopen(request)
        assert error.value.code == 409
        with pytest.raises(HTTPError) as error:
            local_urlopen(Request(base + f"/api/review/2/{paragraph['id']}", body,
                            {"Content-Type": "application/json"}, method="POST"))
        assert error.value.code == 404
        with pytest.raises(HTTPError) as error:
            local_urlopen(Request(url, body, {"Content-Type": "application/json", "Origin": "https://evil.example"}, method="POST"))
        assert error.value.code == 403
        with pytest.raises(HTTPError) as error:
            local_urlopen(Request(url, json.dumps({"text": "  ", "expected": "เช้าที่เงียบสงบ"}).encode(),
                            {"Content-Type": "application/json"}, method="POST"))
        assert error.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_review_memory_preview_and_approved_names_apply_on_export(tmp_path):
    settings, factory = setup(tmp_path)
    source = tmp_path / "story.txt"
    source.write_text("Chapter 1\n\nSunny spoke to Moon.", encoding="utf-8")
    book_id = import_book(factory, source, settings)
    translate_book(factory, book_id, 1, 1, settings, FakeCloud(), None)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_review_handler(factory, book_id))
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        entry = {"kind": "character", "original": "Sunny", "thai": "ซันนี่",
                 "aliases": ["ซันนีย์"], "approved": True}
        def post(path, payload):
            request = Request(base + path, json.dumps(payload).encode("utf-8"),
                              {"Content-Type": "application/json"}, method="POST")
            with local_urlopen(request) as response:
                return json.load(response)
        preview = post("/api/memory/preview", entry)
        assert preview["examples"][0]["after"] == "ไทย ซันนี่ spoke to Moon."
        assert post("/api/memory", entry) == {"saved": True}
        assert post("/api/memory", {"kind": "glossary", "original": "Moon", "thai": "จันทร์",
                                    "aliases": [], "approved": True}) == {"saved": True}
        with local_urlopen(base + "/api/memory") as response:
            saved = json.load(response)
        assert saved["characters"][0]["aliases"] == ["ซันนีย์"]
        assert saved["glossary"][0]["approved"] is True
        assert "ซันนี่" in export_book(factory, book_id, tmp_path / "out")[0].read_text(encoding="utf-8")
        with pytest.raises(HTTPError) as error:
            post("/api/memory", {**entry, "aliases": ["bad\x00alias"]})
        assert error.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_dashboard_starts_translation_and_reports_progress_without_live_provider(tmp_path):
    settings, factory = setup(tmp_path)
    source = tmp_path / "story.txt"
    source.write_text("Chapter 1\n\nHello world.", encoding="utf-8")
    book_id = import_book(factory, source, settings)
    cloud = FakeCloud()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_dashboard_handler(
        factory, book_id, settings, lambda cloud_only: (cloud, None)))
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        payload = json.dumps({"start": 1, "end": 1, "cloud_only": True}).encode()
        with pytest.raises(HTTPError) as error:
            local_urlopen(Request(base + "/api/dashboard/start", json.dumps({"start": True, "end": 1,
                "cloud_only": True}).encode(), {"Content-Type": "application/json"}, method="POST"))
        assert error.value.code == 400
        with local_urlopen(Request(base + "/api/dashboard/start", payload,
                             {"Content-Type": "application/json"}, method="POST")) as response:
            assert response.status == 202
        for _ in range(50):
            with local_urlopen(base + "/api/dashboard") as response:
                state = json.load(response)
            if not state["running"]:
                break
            sleep(0.02)
        assert state["chunks"]["completed"] == 1
        assert state["last_job"]["status"] == "completed"
        assert state["input_tokens"] == 10
        assert cloud.calls == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_dashboard_retry_resumes_failed_job(tmp_path):
    settings, factory = setup(tmp_path)
    source = tmp_path / "story.txt"
    source.write_text("Chapter 1\n\nHello world.", encoding="utf-8")
    book_id = import_book(factory, source, settings)
    class BrokenCloud(FakeCloud):
        def translate(self, context):
            raise RuntimeError("fake outage")
    use_broken = [True]
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_dashboard_handler(
        factory, book_id, settings, lambda cloud_only: (BrokenCloud() if use_broken[0] else FakeCloud(), None)))
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        def post(path, payload):
            with local_urlopen(Request(base + path, json.dumps(payload).encode(),
                                 {"Content-Type": "application/json"}, method="POST")) as response:
                assert response.status == 202
        def settled():
            for _ in range(100):
                with local_urlopen(base + "/api/dashboard") as response:
                    state = json.load(response)
                if not state["running"]:
                    return state
                sleep(0.02)
            pytest.fail("dashboard job did not finish")
        post("/api/dashboard/start", {"start": 1, "end": 1, "cloud_only": True})
        assert settled()["last_job"]["status"] == "failed"
        use_broken[0] = False
        post("/api/dashboard/retry", {})
        state = settled()
        assert state["last_job"]["status"] == "completed"
        assert state["chunks"]["completed"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_reader_sections_leave_unknown_chapters_unassigned():
    sections = group_chapters([1, 2, 3, 4, 5], [
        {"title": "บทที่ 1", "start": 1, "end": 2},
        {"title": "บทที่ 2", "start": 4, "end": 4},
    ])
    assert [(section["title"], section["chapters"]) for section in sections] == [
        ("บทที่ 1", [1, 2]), ("บทที่ 2", [4]), ("ยังไม่จัดบท", [3, 5])]
    with pytest.raises(ValueError, match="overlaps"):
        group_chapters([1, 2], [{"title": "บทที่ 1", "start": 1, "end": 2},
                               {"title": "บทที่ 2", "start": 2, "end": 3}])
    with pytest.raises(ValueError, match="numbers without quotes"):
        group_chapters([1], [{"title": "บทที่ 1", "start": "1", "end": "95"}])


def test_reader_index_extracts_exported_episode_title(tmp_path):
    (tmp_path / "chapter_0001.txt").write_text(
        "บทที่ 1\n\nทาสเงา บทที่ 1 - บทที่ 1 - 1: ฝันร้ายเริ่มต้น\n\nเนื้อเรื่อง", encoding="utf-8")
    (tmp_path / "chapter_0002.txt").write_text("บทที่ 2\n\nบทสนทนา: สวัสดี", encoding="utf-8")
    (tmp_path / "chapter_0003.txt").write_text("บทที่ 3\n\nทาสเงา บทที่ 3 — ข้ามสะพาน", encoding="utf-8")
    assert chapter_index(tmp_path)["titles"] == {
        "1": {"title": "ฝันร้ายเริ่มต้น", "line": "ทาสเงา บทที่ 1 - บทที่ 1 - 1: ฝันร้ายเริ่มต้น"},
        "3": {"title": "ข้ามสะพาน", "line": "ทาสเงา บทที่ 3 — ข้ามสะพาน"}}


def test_build_reader_site_contains_only_exported_chapters(tmp_path):
    chapters = tmp_path / "chapters"
    chapters.mkdir()
    (chapters / "chapter_0002.txt").write_text("ตอนที่ 2\n\nเนื้อหา", encoding="utf-8")
    (chapters / "complete.txt").write_text("private", encoding="utf-8")
    site = tmp_path / "site"
    assert build_reader_site(chapters, site) == 1
    assert json.loads((site / "api/chapters.json").read_text(encoding="utf-8"))["chapters"] == [2]
    assert (site / "api/chapter/2.txt").read_text(encoding="utf-8") == "ตอนที่ 2\n\nเนื้อหา"
    assert not (site / "complete.txt").exists()
    assert b"reader.js" in (site / "index.html").read_bytes()
    assert not (site / "review.html").exists()
    assert not (site / "review.js").exists()
    (chapters / "chapter_0002.txt").unlink()
    (chapters / "chapter_0003.txt").write_text("ใหม่", encoding="utf-8")
    assert build_reader_site(chapters, site) == 1
    assert not (site / "api/chapter/2.txt").exists()
    assert (site / "api/chapter/3.txt").read_text(encoding="utf-8") == "ใหม่"


def test_check_export_reports_missing_english_and_name_variants(tmp_path):
    settings, factory = setup(tmp_path)
    source = tmp_path / "serial"
    source.mkdir()
    (source / "chapter_0001.txt").write_text("Chapter 1\n\nSunny arrived.", encoding="utf-8")
    (source / "chapter_0002.txt").write_text("Chapter 2\n\nAnother day.", encoding="utf-8")
    book_id = import_book(factory, source, settings)
    with factory.begin() as session:
        approve_name(session, book_id, "Sunny", "ซันนี่", ["ซันนีย์"])
    output = tmp_path / "output" / "serial"
    output.mkdir(parents=True)
    (output / "chapter_0001.txt").write_text(
        "บทที่ 1\n\nซันนี่มองเขา\n\nซันนีย์เดินไป\n\nThe hero waited at the station and looked around.",
        encoding="utf-8")
    (output / "chapter_0003.txt").write_text("ตอนเกิน", encoding="utf-8")
    issues = check_export(factory, book_id, output)
    assert "chapter 2: missing export" in issues
    assert f"chapter 3: not in book {book_id}" in issues
    assert "chapter 1 line 5: name spelling for 'Sunny'; use 'ซันนี่'" in issues
    assert "chapter 1 line 7: English-only text (review translation)" in issues
    assert len(issues) == 4


def test_deploy_reader_exports_checks_and_deploys_existing_worker(tmp_path, monkeypatch):
    settings, factory = setup(tmp_path)
    source = tmp_path / "story.txt"
    source.write_text("Chapter 1\n\nHello world.", encoding="utf-8")
    book_id = import_book(factory, source, settings)
    translate_book(factory, book_id, 1, 1, settings, FakeCloud(), None)
    calls = []
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "npx" if name == "npx" else None)
    monkeypatch.setattr(cli.subprocess, "run", lambda args, check: calls.append((args, check)))
    site = tmp_path / "site"
    cli.deploy_reader(book_id=book_id, worker="existing-worker", output=tmp_path / "output", site=site)
    assert (site / "api/chapter/1.txt").is_file()
    assert calls[0] == (["npx", "--yes", "wrangler@4", "deployments", "list", "--name", "existing-worker"], True)
    assert calls[1][0][:7] == ["npx", "--yes", "wrangler@4", "deploy", "--name", "existing-worker", "--assets"]
    assert calls[1][0][7] == str(site.resolve())


def test_deploy_reader_sync_config_migrates_before_deploy(tmp_path, monkeypatch):
    settings, factory = setup(tmp_path)
    source = tmp_path / "story.txt"
    source.write_text("Chapter 1\n\nHello world.", encoding="utf-8")
    book_id = import_book(factory, source, settings)
    translate_book(factory, book_id, 1, 1, settings, FakeCloud(), None)
    calls = []
    captured_configs = []
    config_paths = []
    def fake_run(args, check):
        calls.append(args)
        if "--config" in args:
            cfg_path = Path(args[args.index("--config") + 1])
            config_paths.append(cfg_path)
            captured_configs.append(json.loads(cfg_path.read_text(encoding="utf-8")))
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "npx")
    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    output = tmp_path / "output"
    cli.deploy_reader(book_id=book_id, worker="existing-worker", output=output, site=tmp_path / "site",
                      sync_database_id="12345678-1234-1234-1234-123456789abc")
    assert captured_configs
    config = captured_configs[0]
    assert config["d1_databases"][0]["binding"] == "PROGRESS"
    assert config["assets"]["binding"] == "ASSETS"
    assert calls[1][3:5] == ["d1", "execute"]
    assert calls[2][3] == "deploy"
    assert not (output / "reader-sync-wrangler.json").exists()
    assert not (output / "reader-sync-migrations.sql").exists()
    assert all(not path.exists() for path in config_paths)


def test_episode_folder_import_and_append(tmp_path):
    settings, factory = setup(tmp_path)
    folder = tmp_path / "serial"
    folder.mkdir()
    (folder / "chapter_0002.txt").write_text("Chapter 2\n\nSecond episode.", encoding="utf-8")
    (folder / "chapter_0001.txt").write_text("Chapter 1\n\nFirst episode.", encoding="utf-8-sig")
    book_id = import_book(factory, folder, settings)
    with factory() as session:
        old = list(session.scalars(select(Paragraph.stable_id).order_by(Paragraph.id)))
        assert [c.number for c in session.scalars(select(Chapter).order_by(Chapter.number))] == [1, 2]
    (folder / "chapter_0003.txt").write_text("Third episode.", encoding="utf-8")
    assert import_book(factory, folder, settings) == book_id
    with factory() as session:
        assert list(session.scalars(select(Paragraph.stable_id).order_by(Paragraph.id)))[:2] == old
        assert [c.number for c in session.scalars(select(Chapter).order_by(Chapter.number))] == [1, 2, 3]
    (folder / "chapter_0001.txt").write_text("Changed first episode.", encoding="utf-8")
    with pytest.raises(ValueError, match="changed"):
        import_book(factory, folder, settings)


def test_episode_folder_rejects_gaps_and_unknown_files(tmp_path):
    folder = tmp_path / "serial"
    folder.mkdir()
    (folder / "chapter_0001.txt").write_text("First.", encoding="utf-8")
    (folder / "chapter_0003.txt").write_text("Third.", encoding="utf-8")
    with pytest.raises(ValueError, match="consecutive"):
        parse_input(folder)
    (folder / "notes.pdf").write_text("not a chapter", encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported"):
        parse_input(folder)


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
    with pytest.raises(ValueError, match="no Thai"):
        validate(TranslationResponse.model_validate({"paragraphs": [{"paragraph_id": "a", "text": "The same English sentence."}]}),
                 [("a", "The original English sentence.")])
    with pytest.raises(ValueError, match="Chinese"):
        validate(TranslationResponse.model_validate({"paragraphs": [{"paragraph_id": "a", "text": "ภาษาไทย 他"}]}),
                 [("a", "A source sentence.")])


def test_local_translation_requests_schema_without_thinking():
    client = CloudClient("ollama", "qwen3:4b", "http://localhost:11434/v1/")
    calls = []
    def fake_chat(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(message=SimpleNamespace(content='{"paragraphs":[{"paragraph_id":"p1","text":"สวัสดี"}]}'),
                               prompt_eval_count=20, eval_count=8)
    client.local_client.chat = fake_chat
    result = client.translate({"targets": [["p1", "Hello"]], "reference_before": [], "reference_after": [], "glossary": []})
    assert result.paragraphs[0].text == "สวัสดี"
    assert "/no_think" in calls[0]["messages"][0]["content"]
    assert calls[0]["format"]["required"] == ["paragraphs"]
    assert calls[0]["format"]["properties"]["paragraphs"]["prefixItems"][0]["properties"]["paragraph_id"]["const"] == "p1"
    assert client.usage == (20, 8)


def test_local_translation_batches_preserve_ids():
    client = CloudClient("ollama", "qwen3:4b", "http://localhost:11434/v1/")
    calls = []
    def fake_chat(**kwargs):
        calls.append(kwargs)
        ids = [item["properties"]["paragraph_id"]["const"] for item in kwargs["format"]["properties"]["paragraphs"]["prefixItems"]]
        return SimpleNamespace(message=SimpleNamespace(content=json.dumps({"paragraphs": [
            {"paragraph_id": id, "text": "ภาษาไทย"} for id in ids]})), prompt_eval_count=5, eval_count=5)
    client.local_client.chat = fake_chat
    targets = [(f"p{i}", "An English sentence.") for i in range(6)]
    response = client.translate({"targets": targets, "reference_before": [], "reference_after": [], "glossary": []})
    assert [p.paragraph_id for p in response.paragraphs] == [id for id, _ in targets]
    assert len(calls) == 2
    assert client.usage == (10, 10)


def test_translategemma_assigns_ids_without_json():
    client = CloudClient("ollama", "translategemma:4b", "http://localhost:11434/v1/")
    calls = []
    def fake_chat(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(message=SimpleNamespace(content="คำแปลภาษาไทย"),
                               prompt_eval_count=10, eval_count=4)
    client.local_client.chat = fake_chat
    context = {"targets": [("p1", "A sentence."), ("p2", "Another sentence.")],
               "glossary": [("Sunny", "ซันนี่")], "characters": []}
    response = client.translate(context)
    assert [p.paragraph_id for p in response.paragraphs] == ["p1", "p2"]
    assert len(calls) == 2 and all("format" not in call for call in calls)
    assert "Sunny = ซันนี่" in calls[0]["messages"][0]["content"]
    assert "\n\n\nA sentence." in calls[0]["messages"][0]["content"]
    assert client.usage == (20, 8)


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


def test_approved_names_are_consistent_and_suggestions_not_mandatory(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "names.txt"
    path.write_text("Chapter 1\n\nSunny spoke.\n\nSunless listened.", encoding="utf-8")
    book_id = import_book(factory, path, settings)
    with factory.begin() as session:
        session.add(Character(book_id=book_id, name="Sunless", thai_name="ซันเลส", aliases="[]",
                              approved=False, source_chapter=1))
    with factory() as session:
        context = build_context(session, book_id, 1, [("p", "Sunless listened.")], [], [], 1000)
        assert context["characters"] == []
    with factory.begin() as session:
        approve_name(session, book_id, "Sunny", "ซันนี่", ["ซันนีย์", "ซันนี"])
    with factory() as session:
        names = list(session.scalars(select(Character).where(Character.book_id == book_id)))
        context = build_context(session, book_id, 1, [("p", "Sunny spoke.")], [], [], 1000)
        assert [c["thai_name"] for c in context["characters"]] == ["ซันนี่"]
        assert ("Sunny", "ซันนี่") in context["glossary"]
        assert normalize_names("Sunny พบซันนีย์และซันนี แต่ซันนี่อยู่แล้ว", names) == "ซันนี่ พบซันนี่และซันนี่ แต่ซันนี่อยู่แล้ว"


def test_character_rain_does_not_capture_weather_rain(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "weather.txt"
    path.write_text("Chapter 1\n\nIt began to rain. Rain arrived.", encoding="utf-8")
    book_id = import_book(factory, path, settings)
    with factory.begin() as session:
        approve_name(session, book_id, "Rain", "เรน")
    with factory() as session:
        weather = build_context(session, book_id, 1, [("p", "It began to rain.")], [], [], 1000)
        character = build_context(session, book_id, 1, [("p", "Rain arrived.")], [], [], 1000)
        names = list(session.scalars(select(Character).where(Character.book_id == book_id)))
    assert weather["characters"] == []
    assert ("Rain", "เรน") in character["glossary"]
    assert character["mandatory_glossary"] == []
    assert normalize_names("rain fell; Rain arrived.", names) == "rain fell; เรน arrived."
    validate(TranslationResponse.model_validate({"paragraphs": [{"paragraph_id": "p", "text": "อาคม: [สายฝนแห่งโลหิต]"}]}),
             [("p", "Memory Enchantments: [Rain of Blood].")], character["mandatory_glossary"])
    validate(TranslationResponse.model_validate({"paragraphs": [{"paragraph_id": "p", "text": "ฝนเริ่มตก"}]}),
             [("p", "It began to rain.")], [("Rain", "เรน")])
    validate(TranslationResponse.model_validate({"paragraphs": [{"paragraph_id": "p", "text": "เขาฟังเสียงฝนตกและรู้สึกหงุดหงิด ฝนทำให้เขาอารมณ์เสียเสมอ"}]}),
             [("p", "He listened to the rain. Rain always put him in a bad mood.")], [("Rain", "เรน")])
    with pytest.raises(ValueError, match="Approved term missing"):
        validate(TranslationResponse.model_validate({"paragraphs": [{"paragraph_id": "p", "text": "เธอมาถึง"}]}),
                 [("p", "Rain arrived.")], [("Rain", "เรน")])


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
    assert paths[2].read_text(encoding="utf-8").index("บทที่ 1") < paths[2].read_text(encoding="utf-8").index("บทที่ 2")
