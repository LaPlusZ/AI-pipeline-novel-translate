import json
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest
from sqlalchemy import event

from novel_translator import review_server
from novel_translator.db.models import (
    Book,
    Chapter,
    Character,
    Chunk,
    Glossary,
    GlossaryRule,
    Paragraph,
    TranslationRow,
)
from novel_translator.db.session import session_factory
from novel_translator.review_server import make_review_handler


def _make_book(tmp_path):
    factory = session_factory(f"sqlite:///{tmp_path / 'review_p1.db'}")
    with factory.begin() as session:
        book = Book(title="Test Book", source_hash="h0", source_path="story.txt")
        session.add(book)
        session.flush()
        book_id = book.id
    return factory, book_id


def _start_review_server(factory, book_id):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_review_handler(factory, book_id))
    thread = Thread(target=server.serve_forever)
    thread.start()
    opener = build_opener(ProxyHandler({}))
    base = f"http://127.0.0.1:{server.server_port}"

    def get_json(path):
        with opener.open(Request(base + path, headers={"Host": f"127.0.0.1:{server.server_port}"})) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def post_json(path, payload):
        req = Request(
            base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Host": f"127.0.0.1:{server.server_port}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with opener.open(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    return server, thread, get_json, post_json


def test_memory_post_enforces_create_only_and_expected_snapshot_conflicts(tmp_path):
    factory, book_id = _make_book(tmp_path)
    server, thread, get_json, post_json = _start_review_server(factory, book_id)
    try:
        # 1. create_only succeeds for a new character, then returns 409 on duplicate create.
        char_payload = {
            "kind": "character",
            "original": "Alice",
            "thai": "อลิซ",
            "aliases": ["อลิส"],
            "approved": True,
            "create_only": True,
        }
        status, body = post_json("/api/memory", char_payload)
        assert status == 200 and body == {"saved": True}

        with pytest.raises(HTTPError) as conflict:
            post_json("/api/memory", {**char_payload, "thai": "อลิซใหม่"})
        assert conflict.value.code == 409

        # 2. Updating with matching expected snapshot succeeds.
        status, body = post_json(
            "/api/memory",
            {
                "kind": "character",
                "original": "Alice",
                "thai": "อลิซา",
                "aliases": ["อลิส"],
                "approved": True,
                "expected": {"thai": "อลิซ", "approved": True, "aliases": ["อลิส"]},
                "expected_thai": "อลิซ",
                "expected_approved": True,
            },
        )
        assert status == 200 and body == {"saved": True}

        # 3. Updating with stale expected_thai / expected_approved / expected returns 409 without clobbering.
        with pytest.raises(HTTPError) as stale_thai:
            post_json(
                "/api/memory",
                {
                    "kind": "character",
                    "original": "Alice",
                    "thai": "อลิซเก่า",
                    "aliases": ["อลิส"],
                    "approved": True,
                    "expected_thai": "อลิซ",
                },
            )
        assert stale_thai.value.code == 409

        with pytest.raises(HTTPError) as stale_approved:
            post_json(
                "/api/memory",
                {
                    "kind": "character",
                    "original": "Alice",
                    "thai": "อลิซา",
                    "aliases": ["อลิส"],
                    "approved": False,
                    "expected_approved": False,
                },
            )
        assert stale_approved.value.code == 409

        # Verify DB still has "อลิซา" and approved=True.
        _, memory_state = get_json("/api/memory")
        assert memory_state["characters"][0]["thai"] == "อลิซา"
        assert memory_state["characters"][0]["approved"] is True

        # 4. Glossary create_only + expected_state conflict protection.
        glossary_payload = {
            "kind": "glossary",
            "original": "Rain",
            "thai": "เรน",
            "approved": True,
            "use_when": "Rain is a person",
            "avoid_when": "weather",
            "create_only": True,
        }
        assert post_json("/api/memory", glossary_payload) == (200, {"saved": True})
        with pytest.raises(HTTPError) as dup_glossary:
            post_json("/api/memory", glossary_payload)
        assert dup_glossary.value.code == 409

        with pytest.raises(HTTPError) as stale_rule:
            post_json(
                "/api/memory",
                {
                    "kind": "glossary",
                    "original": "Rain",
                    "thai": "เรน",
                    "approved": True,
                    "use_when": "Rain is a mage",
                    "avoid_when": "",
                    "expected": {"thai": "เรน", "approved": True, "use_when": "outdated rule", "avoid_when": "weather"},
                },
            )
        assert stale_rule.value.code == 409

        # 5. Expected snapshot for nonexistent entry returns 409.
        with pytest.raises(HTTPError) as missing_entry:
            post_json(
                "/api/memory",
                {
                    "kind": "glossary",
                    "original": "GhostTerm",
                    "thai": "คำผี",
                    "approved": True,
                    "expected_thai": "คำผีเดิม",
                },
            )
        assert missing_entry.value.code == 409

        # 6. Backward compatibility: request without guard fields still upserts cleanly.
        assert post_json(
            "/api/memory",
            {"kind": "character", "original": "Alice", "thai": "อลิซอัปเดต", "aliases": [], "approved": True},
        ) == (200, {"saved": True})
        _, updated = get_json("/api/memory")
        assert updated["characters"][0]["thai"] == "อลิซอัปเดต"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_get_memory_uses_outerjoin_without_n_plus_one_queries(tmp_path):
    factory, book_id = _make_book(tmp_path)
    with factory.begin() as session:
        for i in range(5):
            session.add(Character(book_id=book_id, name=f"Hero{i}", thai_name=f"ฮีโร่{i}", aliases="[]", approved=True, source_chapter=1))
        for i in range(25):
            g = Glossary(book_id=book_id, term=f"Term{i:02d}", thai=f"ศัพท์{i:02d}", approved=(i % 2 == 0), source_chapter=1)
            session.add(g)
            session.flush()
            if i % 2 == 0:
                session.add(GlossaryRule(glossary_id=g.id, use_when=f"Use {i}", avoid_when=f"Avoid {i}"))

    server, thread, get_json, _ = _start_review_server(factory, book_id)
    engine = factory.kw["bind"]
    executed = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        executed.append(statement)

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    try:
        status, payload = get_json("/api/memory")
        assert status == 200
        assert len(payload["characters"]) == 5
        assert len(payload["glossary"]) == 25
        assert payload["glossary"][0]["use_when"] == "Use 0"
        assert payload["glossary"][1]["use_when"] == ""
        selects = [sql for sql in executed if sql.lstrip().upper().startswith("SELECT")]
        # Only 2 SELECT queries (characters + glossary LEFT OUTER JOIN glossary_rules), never 27.
        assert len(selects) == 2
        assert any("LEFT OUTER JOIN" in sql.upper() and "GLOSSARY_RULES" in sql.upper() for sql in selects)
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)
        server.shutdown()
        server.server_close()
        thread.join()


def test_memory_preview_prefilters_in_sql_and_caps_scan_limit(tmp_path, monkeypatch):
    factory, book_id = _make_book(tmp_path)
    with factory.begin() as session:
        chapter = Chapter(book_id=book_id, number=1, title="Chapter 1")
        session.add(chapter)
        session.flush()
        chunk = Chunk(
            chapter_id=chapter.id,
            number=1,
            paragraph_ids="[]",
            source_hash="ch1",
            status="done",
        )
        session.add(chunk)
        session.flush()

        p_num = 1
        # 80 unrelated paragraphs that do NOT contain "Alice" or its alias.
        for i in range(80):
            p = Paragraph(chapter_id=chapter.id, number=p_num, stable_id=f"p{p_num}", text=f"Other {i}", source_hash=f"h{p_num}")
            session.add(p)
            session.flush()
            session.add(TranslationRow(paragraph_id=p.id, chunk_id=chunk.id, text=f"ย่อหน้าทั่วไปที่ {i}"))
            p_num += 1
        # 15 decoy paragraphs containing "xAlice" (passes substring instr, rejected by ASCII word boundary).
        for i in range(15):
            p = Paragraph(chapter_id=chapter.id, number=p_num, stable_id=f"p{p_num}", text=f"Decoy {i}", source_hash=f"h{p_num}")
            session.add(p)
            session.flush()
            session.add(TranslationRow(paragraph_id=p.id, chunk_id=chunk.id, text=f"คำหลอก xAlice หมายเลข {i}"))
            p_num += 1
        # 6 real matching paragraphs.
        for i in range(6):
            p = Paragraph(chapter_id=chapter.id, number=p_num, stable_id=f"p{p_num}", text=f"Real {i}", source_hash=f"h{p_num}")
            session.add(p)
            session.flush()
            session.add(TranslationRow(paragraph_id=p.id, chunk_id=chunk.id, text=f"ตอนนั้น Alice ยิ้มให้ครั้งที่ {i}"))
            p_num += 1

    server, thread, _, post_json = _start_review_server(factory, book_id)
    engine = factory.kw["bind"]
    executed = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        executed.append(statement)

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    normalize_calls = []
    original_normalize = review_server.normalize_names

    def spy_normalize(text, candidates):
        normalize_calls.append(text)
        return original_normalize(text, candidates)

    monkeypatch.setattr(review_server, "normalize_names", spy_normalize)

    try:
        # 1. Prefiltered query skips all 80 unrelated rows in SQL and finds 5 real matches.
        status, preview = post_json(
            "/api/memory/preview",
            {"kind": "character", "original": "Alice", "thai": "อลิซ", "aliases": [], "approved": True},
        )
        assert status == 200
        assert len(preview["examples"]) == 5
        assert all("อลิซ" in ex["after"] for ex in preview["examples"])
        # Only 15 decoys + 5 matches evaluated in Python (never the 80 unrelated rows).
        assert len(normalize_calls) == 20
        assert any("INSTR(" in sql.upper() and "LIMIT" in sql.upper() for sql in executed)

        # 2. Scan cap strictly bounds Python work even when many decoy rows match the SQL prefilter.
        normalize_calls.clear()
        monkeypatch.setattr(review_server, "PREVIEW_SCAN_LIMIT", 10)
        status, capped = post_json(
            "/api/memory/preview",
            {"kind": "character", "original": "Alice", "thai": "อลิซ", "aliases": [], "approved": True},
        )
        assert status == 200
        assert capped["examples"] == []
        assert len(normalize_calls) == 10

        # 3. Unapproved character short-circuits without scanning translations.
        executed.clear()
        normalize_calls.clear()
        status, unapproved = post_json(
            "/api/memory/preview",
            {"kind": "character", "original": "Alice", "thai": "อลิซ", "aliases": [], "approved": False},
        )
        assert status == 200
        assert unapproved["examples"] == []
        assert len(normalize_calls) == 0
        assert len(executed) == 0
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)
        server.shutdown()
        server.server_close()
        thread.join()
