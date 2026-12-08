"""Regression tests for P2-5 shared LocalHTTPHandler and local server resilience."""

from __future__ import annotations

import json
import logging
import sqlite3
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request

import pytest
from sqlalchemy.exc import OperationalError as SAOperationalError

from http_helper import local_urlopen
from novel_translator import reader_server
from novel_translator.config import Settings
from novel_translator.dashboard_server import DashboardServer, make_dashboard_handler
from novel_translator.db.models import Book, Chapter, Chunk, Paragraph, TranslationRow
from novel_translator.db.session import session_factory
from novel_translator.http_base import DB_BUSY_ERROR, LocalHTTPHandler, is_sqlite_busy_error
from novel_translator.review_server import make_review_handler


def _make_book(tmp_path: Path, name: str = "http_base.db"):
    db_url = f"sqlite:///{(tmp_path / name).as_posix()}"
    factory = session_factory(db_url)
    with factory.begin() as session:
        book = Book(title="Sample Tale", source_hash="hash-1", source_path="sample.txt")
        session.add(book)
        session.flush()
        chapter = Chapter(book_id=book.id, number=1, title="Chapter 1")
        session.add(chapter)
        session.flush()
        chunk = Chunk(
            chapter_id=chapter.id,
            number=1,
            paragraph_ids="[]",
            source_hash="chunk-1",
            status="completed",
        )
        session.add(chunk)
        session.flush()
        paragraph = Paragraph(
            chapter_id=chapter.id,
            number=1,
            stable_id="p1",
            text="A lantern flickered in the corridor.",
            source_hash="p-1",
        )
        session.add(paragraph)
        session.flush()
        session.add(TranslationRow(paragraph_id=paragraph.id, chunk_id=chunk.id, text="ตะเกียงกะพริบแสงในโถงทางเดิน"))
        book_id = book.id
        paragraph_id = paragraph.id
    return factory, book_id, paragraph_id


def test_all_local_servers_inherit_local_http_handler_with_30s_timeout(tmp_path):
    factory, book_id, _ = _make_book(tmp_path)
    settings = Settings(database_url=f"sqlite:///{(tmp_path / 'http_base.db').as_posix()}")

    dash_cls = make_dashboard_handler(factory, book_id, settings, lambda cloud_only: (None, None))
    review_cls = make_review_handler(factory, book_id)
    reader_cls = reader_server.make_handler(tmp_path)

    for cls in (dash_cls, review_cls, reader_cls):
        assert issubclass(cls, LocalHTTPHandler)
        assert cls.timeout == 30


def test_local_http_handler_sets_socket_timeout_and_nosniff_and_local_guards():
    observed_timeouts: list[float | None] = []

    class ProbeHandler(LocalHTTPHandler):
        def do_GET(self):
            observed_timeouts.append(self.connection.gettimeout())
            if not self.is_local_request():
                return self.send_json(403, {"error": "Local browser only"})
            self.send_json(200, {"ok": True})

        def do_POST(self):
            if not self.is_local_request(write=True):
                return self.send_json(403, {"error": "Local browser only"})
            self.send_json(200, {"written": True})

    server = ThreadingHTTPServer(("127.0.0.1", 0), ProbeHandler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        port = server.server_port
        base = f"http://127.0.0.1:{port}"

        with local_urlopen(Request(base + "/probe", headers={"Host": f"localhost:{port}"})) as resp:
            assert resp.status == 200
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"
            assert resp.headers.get("Cache-Control") == "no-store"
            assert json.load(resp) == {"ok": True}

        assert observed_timeouts == [30.0]

        # Reject foreign Origin on write requests.
        with pytest.raises(HTTPError) as bad_origin:
            local_urlopen(
                Request(
                    base + "/probe",
                    data=b"{}",
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Origin": "https://evil.example",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
            )
        assert bad_origin.value.code == 403
        assert bad_origin.value.headers.get("X-Content-Type-Options") == "nosniff"

        # Allow localhost Origin on write requests.
        with local_urlopen(
            Request(
                base + "/probe",
                data=b"{}",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": f"http://localhost:{port}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
        ) as resp:
            assert resp.status == 200
            assert json.load(resp) == {"written": True}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_safe_write_and_flush_headers_suppress_disconnect_errors():
    class DisconnectingWriter:
        def __init__(self, exc_type):
            self.exc_type = exc_type
            self.calls = 0

        def write(self, data):
            self.calls += 1
            raise self.exc_type("client disconnected")

    for exc_type in (BrokenPipeError, ConnectionResetError):
        handler = LocalHTTPHandler.__new__(LocalHTTPHandler)
        handler.wfile = DisconnectingWriter(exc_type)
        handler._headers_buffer = [b"HTTP/1.0 200 OK\r\n", b"\r\n"]

        assert handler.safe_write(b"hello") is False
        assert handler.wfile.calls == 1

        # flush_headers / end_headers should also swallow disconnect errors cleanly.
        handler.flush_headers()
        assert handler.wfile.calls == 2


def test_is_sqlite_busy_error_distinguishes_lock_from_other_operational_errors():
    locked_raw = sqlite3.OperationalError("database is locked")
    busy_raw = sqlite3.OperationalError("database is busy")
    locked_sa = SAOperationalError("SELECT 1", {}, sqlite3.OperationalError("database table is locked"))
    other_sa = SAOperationalError("SELECT 1", {}, sqlite3.OperationalError("no such table: missing"))

    assert is_sqlite_busy_error(locked_raw) is True
    assert is_sqlite_busy_error(busy_raw) is True
    assert is_sqlite_busy_error(locked_sa) is True
    assert is_sqlite_busy_error(other_sa) is False
    assert is_sqlite_busy_error(RuntimeError("database is locked")) is False


def test_dashboard_returns_503_json_when_sqlite_is_locked(tmp_path):
    factory, book_id, _ = _make_book(tmp_path, "dash_lock.db")
    settings = Settings(database_url=f"sqlite:///{(tmp_path / 'dash_lock.db').as_posix()}")

    class FlakyFactory:
        def __init__(self):
            self.locked = False

        def __call__(self):
            if self.locked:
                raise SAOperationalError("SELECT 1", {}, sqlite3.OperationalError("database is locked"))
            return factory()

        def begin(self):
            if self.locked:
                raise SAOperationalError("BEGIN", {}, sqlite3.OperationalError("database is locked"))
            return factory.begin()

    flaky = FlakyFactory()
    handler = make_dashboard_handler(flaky, book_id, settings, lambda cloud_only: (None, None))
    flaky.locked = True

    server = DashboardServer(("127.0.0.1", 0), handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with pytest.raises(HTTPError) as err:
            local_urlopen(base + "/api/dashboard")
        assert err.value.code == 503
        assert err.value.headers.get("X-Content-Type-Options") == "nosniff"
        assert json.loads(err.value.read().decode("utf-8")) == {"error": DB_BUSY_ERROR}

        req = Request(
            base + "/api/dashboard/start",
            data=json.dumps({"start": 1, "end": 1, "cloud_only": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(HTTPError) as post_err:
            local_urlopen(req)
        assert post_err.value.code == 503
        assert json.loads(post_err.value.read().decode("utf-8")) == {"error": DB_BUSY_ERROR}
    finally:
        flaky.locked = False
        server.shutdown()
        server.server_close()
        thread.join()


def test_review_returns_503_json_when_sqlite_is_busy_including_provider_endpoints(tmp_path, monkeypatch):
    factory, book_id, _ = _make_book(tmp_path, "review_lock.db")

    def busy_factory():
        raise SAOperationalError("SELECT 1", {}, sqlite3.OperationalError("database is busy"))

    def locked_quality(*args, **kwargs):
        raise SAOperationalError("SELECT 1", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr("novel_translator.review_server.check_quality", locked_quality)

    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        make_review_handler(busy_factory, book_id, client_factory=lambda: object()),
    )
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"

        with pytest.raises(HTTPError) as get_err:
            local_urlopen(base + "/api/review.json")
        assert get_err.value.code == 503
        assert json.loads(get_err.value.read().decode("utf-8")) == {"error": DB_BUSY_ERROR}

        req = Request(
            base + "/api/review/1/check",
            data=json.dumps({"paragraph_ids": [1]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(HTTPError) as post_err:
            local_urlopen(req)
        assert post_err.value.code == 503
        assert json.loads(post_err.value.read().decode("utf-8")) == {"error": DB_BUSY_ERROR}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_review_502_logs_unexpected_provider_exception(tmp_path, monkeypatch, caplog):
    factory, book_id, paragraph_id = _make_book(tmp_path, "review_502.db")

    def exploding_suggest(*args, **kwargs):
        raise ConnectionError("upstream provider exploded")

    monkeypatch.setattr("novel_translator.review_server.suggest_revision", exploding_suggest)

    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        make_review_handler(factory, book_id, client_factory=lambda: object()),
    )
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        req = Request(
            f"{base}/api/review/1/{paragraph_id}/suggest",
            data=json.dumps({"instruction": "polish", "expected": "ตะเกียงกะพริบแสงในโถงทางเดิน"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with caplog.at_level(logging.ERROR, logger="novel_translator.review_server"):
            with pytest.raises(HTTPError) as err:
                local_urlopen(req)
        assert err.value.code == 502
        assert err.value.headers.get("X-Content-Type-Options") == "nosniff"
        body = json.loads(err.value.read().decode("utf-8"))
        assert "error" in body

        error_records = [r for r in caplog.records if r.name == "novel_translator.review_server" and r.levelno >= logging.ERROR]
        assert len(error_records) == 1
        assert error_records[0].exc_info is not None
        assert "upstream provider exploded" in str(error_records[0].exc_info[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_reader_sections_fallback_works_outside_repo_root(tmp_path, monkeypatch):
    # Verify default fallback path points to <repo>/config/reader_sections.json.
    expected_repo_sections = Path(reader_server.__file__).resolve().parents[2] / "config" / "reader_sections.json"
    assert reader_server._PACKAGE_SECTIONS == expected_repo_sections

    # Create a fake package-level fallback config and a separate CWD without config/reader_sections.json.
    fallback_dir = tmp_path / "repo_cfg"
    fallback_dir.mkdir()
    fallback_sections = fallback_dir / "reader_sections.json"
    fallback_sections.write_text(
        json.dumps({"sample_chronicle": [{"title": "ภาคปฐมบท", "start": 1, "end": 2}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(reader_server, "_PACKAGE_SECTIONS", fallback_sections)

    export_folder = tmp_path / "exports" / "sample_chronicle"
    export_folder.mkdir(parents=True)
    (export_folder / "chapter_0001.txt").write_text("บทที่ 1: เริ่มต้น\n\nเนื้อหาทดสอบตอนที่หนึ่ง", encoding="utf-8")
    (export_folder / "chapter_0002.txt").write_text("บทที่ 2: เดินทาง\n\nเนื้อหาทดสอบตอนที่สอง", encoding="utf-8")

    outside_cwd = tmp_path / "elsewhere"
    outside_cwd.mkdir()
    monkeypatch.chdir(outside_cwd)

    assert reader_server.resolve_sections_path() == fallback_sections

    server = ThreadingHTTPServer(("127.0.0.1", 0), reader_server.make_handler(export_folder))
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with local_urlopen(base + "/api/chapters.json") as resp:
            assert resp.status == 200
            data = json.load(resp)
        assert data["sections"] == [{"id": "1-2", "title": "ภาคปฐมบท", "chapters": [1, 2]}]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    # CWD-relative config/reader_sections.json takes precedence when present.
    local_cfg = outside_cwd / "config" / "reader_sections.json"
    local_cfg.parent.mkdir(parents=True)
    local_cfg.write_text(
        json.dumps({"sample_chronicle": [{"title": "ภาคในพื้นที่ทำงาน", "start": 1, "end": 1}]}),
        encoding="utf-8",
    )
    assert reader_server.resolve_sections_path() == reader_server.SECTIONS
    index = reader_server.chapter_index(export_folder)
    assert index["sections"][0] == {"id": "1-1", "title": "ภาคในพื้นที่ทำงาน", "chapters": [1]}

    # An explicit missing custom path does NOT silently fall back to package config.
    missing_custom = tmp_path / "custom_missing.json"
    assert reader_server.resolve_sections_path(missing_custom) == missing_custom
