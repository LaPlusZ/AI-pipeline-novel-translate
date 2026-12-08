"""Local-only editor for comparing source paragraphs with saved translations."""

import json
import re
import sqlite3
import webbrowser
from threading import BoundedSemaphore
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from novel_translator.db.models import Book, Chapter, Character, Glossary, GlossaryRule, Paragraph, TranslationRevision, TranslationRow
from novel_translator.memory.names import normalize_names
from novel_translator.memory.style import get_style, save_style
from novel_translator.memory.voice import read_voice, write_voice
from novel_translator.memory.messages import list_messages, save_message
from novel_translator.pipeline.revision import suggest_revision
from novel_translator.pipeline.quality import check_quality
from novel_translator.pipeline.scene_review import check_scene, scene_groups


STATIC = Path(__file__).with_name("static")
CHAPTER_PATH = re.compile(r"/api/review/(\d+)")
SAVE_PATH = re.compile(r"/api/review/(\d+)/(\d+)")
RESTORE_PATH = re.compile(r"/api/review/(\d+)/(\d+)/restore")
SUGGEST_PATH = re.compile(r"/api/review/(\d+)/(\d+)/suggest")
CHECK_PATH = re.compile(r"/api/review/(\d+)/check")
SCENE_PATH = re.compile(r"/api/review/(\d+)/scene-check")
PREVIEW_SCAN_LIMIT = 200


def backup_database(factory: sessionmaker[Session], output: Path = Path("data/backups")) -> Path:
    url = factory.kw["bind"].url
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        raise ValueError("Automatic review backups require a file-based SQLite database")
    output.mkdir(parents=True, exist_ok=True)
    path = output / f"{Path(url.database).stem}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S-%f}.sqlite3"
    with sqlite3.connect(url.database) as source, sqlite3.connect(path) as target:
        source.backup(target)
    return path


def make_review_handler(factory: sessionmaker[Session], book_id: int, client_factory=None, context_budget=1600):
    suggestion_lock = BoundedSemaphore(1)
    class ReviewHandler(BaseHTTPRequestHandler):
        def respond(self, status: int, payload: dict | bytes, content_type: str = "application/json"):
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.headers.get("Host") not in (f"127.0.0.1:{self.server.server_port}",
                                                f"localhost:{self.server.server_port}"):
                return self.respond(403, {"error": "Local browser only"})
            path = urlsplit(self.path).path
            static = {"/": ("review.html", "text/html"), "/review.css": ("review.css", "text/css"),
                      "/review.js": ("review.js", "text/javascript"), "/memory.js": ("memory.js", "text/javascript"),
                      "/style.js": ("style.js", "text/javascript")}
            static["/revision.js"] = ("revision.js", "text/javascript")
            static["/quality.js"] = ("quality.js", "text/javascript")
            static["/messages.js"] = ("messages.js", "text/javascript")
            static["/scene.js"] = ("scene.js", "text/javascript")
            if path in static:
                name, kind = static[path]
                return self.respond(200, (STATIC / name).read_bytes(), kind)
            with factory() as session:
                if path == "/api/messages":
                    try:
                        return self.respond(200, {"messages": list_messages(session, book_id)})
                    except LookupError as exc:
                        return self.respond(404, {"error": str(exc)})
                if path == "/api/style":
                    if session.get(Book, book_id) is None:
                        return self.respond(404, {"error": "Book not found"})
                    return self.respond(200, get_style(session, book_id))
                if path == "/api/review.json":
                    book = session.get(Book, book_id)
                    if book is None:
                        return self.respond(404, {"error": "Book not found"})
                    chapters = list(session.scalars(select(Chapter.number).where(Chapter.book_id == book_id)
                                                    .order_by(Chapter.number)))
                    return self.respond(200, {"book": book.title, "chapters": chapters})
                if path == "/api/memory":
                    characters = list(session.scalars(select(Character).where(Character.book_id == book_id).order_by(Character.name)))
                    glossary_rows = session.execute(
                        select(Glossary, GlossaryRule)
                        .outerjoin(GlossaryRule, GlossaryRule.glossary_id == Glossary.id)
                        .where(Glossary.book_id == book_id)
                        .order_by(Glossary.term)
                    ).all()
                    return self.respond(200, {"characters": [
                        {"name": c.name, "thai": c.thai_name, "aliases": json.loads(c.aliases), "approved": c.approved,
                         "voice": read_voice(c.speech_notes)[0], "voice_rules": read_voice(c.speech_notes)[1],
                         "source_chapter": c.source_chapter}
                        for c in characters], "glossary": [
                        {"term": g.term, "thai": g.thai, "approved": g.approved,
                         "use_when": rule.use_when if rule else "",
                         "avoid_when": rule.avoid_when if rule else "",
                         "source_chapter": g.source_chapter} for g, rule in glossary_rows]})
                if match := CHAPTER_PATH.fullmatch(path):
                    number = int(match.group(1))
                    chapter = session.scalar(select(Chapter).where(Chapter.book_id == book_id, Chapter.number == number))
                    if chapter is None:
                        return self.respond(404, {"error": "Chapter not found"})
                    rows = session.execute(select(Paragraph, TranslationRow)
                                           .outerjoin(TranslationRow, TranslationRow.paragraph_id == Paragraph.id)
                                           .where(Paragraph.chapter_id == chapter.id).order_by(Paragraph.number)).all()
                    return self.respond(200, {"number": number, "scenes": [
                        {"id": group[0].id, "paragraph_ids": [p.id for p in group]}
                        for group in scene_groups([p for p, _ in rows])], "paragraphs": [
                        {"id": paragraph.id, "source": paragraph.text,
                         "translation": translation.text if translation else None}
                        for paragraph, translation in rows]})
                if match := SAVE_PATH.fullmatch(path):
                    number, paragraph_id = map(int, match.groups())
                    exists = session.scalar(select(Paragraph.id).join(Chapter).where(
                        Chapter.book_id == book_id, Chapter.number == number, Paragraph.id == paragraph_id))
                    if exists is None:
                        return self.respond(404, {"error": "Paragraph not found"})
                    revisions = list(session.scalars(select(TranslationRevision).where(
                        TranslationRevision.paragraph_id == paragraph_id).order_by(TranslationRevision.id.desc())))
                    return self.respond(200, {"revisions": [
                        {"id": revision.id, "previous": revision.previous_text,
                         "new": revision.new_text, "at": revision.created_at} for revision in revisions]})
            self.respond(404, {"error": "Not found"})

        def do_POST(self):
            path = urlsplit(self.path).path
            restore = RESTORE_PATH.fullmatch(path)
            suggestion = SUGGEST_PATH.fullmatch(path)
            quality = CHECK_PATH.fullmatch(path)
            scene = SCENE_PATH.fullmatch(path)
            match = scene or quality or suggestion or restore or SAVE_PATH.fullmatch(path)
            if match is None and path not in ("/api/style", "/api/messages", "/api/memory", "/api/memory/preview"):
                return self.respond(404, {"error": "Not found"})
            origin = self.headers.get("Origin")
            host = self.headers.get("Host")
            if host not in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}") or (
                origin is not None and origin not in (f"http://127.0.0.1:{self.server.server_port}",
                                                     f"http://localhost:{self.server.server_port}")
            ):
                return self.respond(403, {"error": "Local browser only"})
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                return self.respond(415, {"error": "JSON required"})
            try:
                size = int(self.headers.get("Content-Length", ""))
                if not 0 < size <= 100_000:
                    raise ValueError
                data = json.loads(self.rfile.read(size))
            except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
                return self.respond(400, {"error": "Invalid request"})
            if suggestion or quality or scene:
                if client_factory is None:
                    return self.respond(503, {"error": "Revision provider is not configured"})
                if not suggestion_lock.acquire(blocking=False):
                    return self.respond(429, {"error": "รอคำแนะนำปัจจุบันให้เสร็จก่อน"})
                try:
                    if scene:
                        result = check_scene(factory, book_id, int(scene.group(1)), data, client_factory, context_budget)
                    elif quality:
                        result = check_quality(factory, book_id, int(quality.group(1)), data, client_factory, context_budget)
                    else:
                        result = suggest_revision(factory, book_id, *map(int, suggestion.groups()), data,
                                                  client_factory, context_budget)
                    return self.respond(200, result)
                except ValueError as exc:
                    return self.respond(400, {"error": str(exc)})
                except LookupError as exc:
                    return self.respond(404, {"error": str(exc)})
                except RuntimeError as exc:
                    return self.respond(409, {"error": str(exc)})
                except Exception:
                    return self.respond(502, {"error": "เรียกโมเดลไม่สำเร็จ ตรวจการตั้งค่า provider และลองใหม่"})
                finally:
                    suggestion_lock.release()
            if path in ("/api/style", "/api/messages"):
                try:
                    save = save_style if path == "/api/style" else save_message
                    return self.respond(200, save(factory, book_id, data))
                except ValueError as exc:
                    return self.respond(400, {"error": str(exc)})
                except LookupError as exc:
                    return self.respond(404, {"error": str(exc)})
                except RuntimeError as exc:
                    return self.respond(409, {"error": str(exc)})
            if path in ("/api/memory", "/api/memory/preview"):
                return self.memory_request(path, data)
            if not isinstance(data, dict) or not isinstance(data.get("expected"), str) or (
                restore is None and not isinstance(data.get("text"), str)
            ):
                return self.respond(400, {"error": "Text and expected translation required"})
            with factory.begin() as session:
                row = session.execute(select(TranslationRow).join(Paragraph)
                                      .join(Chapter, Paragraph.chapter_id == Chapter.id)
                                      .where(Chapter.book_id == book_id, Chapter.number == int(match.group(1)),
                                             Paragraph.id == int(match.group(2)))).scalar_one_or_none()
                if row is None:
                    return self.respond(404, {"error": "Translated paragraph not found"})
                if row.text != data["expected"]:
                    return self.respond(409, {"error": "Translation changed elsewhere; reload this chapter"})
                if restore:
                    revision_id = data.get("revision_id")
                    if type(revision_id) is not int:
                        return self.respond(400, {"error": "Revision ID required"})
                    revision = session.scalar(select(TranslationRevision).where(
                        TranslationRevision.id == revision_id, TranslationRevision.paragraph_id == row.paragraph_id))
                    if revision is None:
                        return self.respond(404, {"error": "Revision not found"})
                    text = revision.previous_text
                else:
                    text = data["text"].strip()
                if not text or len(text) > 50_000 or "\x00" in text:
                    return self.respond(400, {"error": "Translation must contain 1–50,000 characters"})
                if text != row.text:
                    session.add(TranslationRevision(paragraph_id=row.paragraph_id, previous_text=row.text,
                                                    new_text=text, created_at=datetime.now(timezone.utc).isoformat()))
                    row.text = text
            self.respond(200, {"text": text})

        def memory_request(self, path: str, data: dict):
            if not isinstance(data, dict):
                return self.respond(400, {"error": "Invalid entry"})
            kind = data.get("kind")
            original = data.get("original")
            thai = data.get("thai")
            aliases = data.get("aliases", [])
            approved = data.get("approved")
            if (kind not in ("character", "glossary") or not isinstance(original, str)
                    or not isinstance(thai, str) or type(approved) is not bool
                    or not 0 < len(original.strip()) <= 255 or not 0 < len(thai.strip()) <= 255
                    or "\x00" in original + thai or not isinstance(aliases, list)
                    or any(not isinstance(a, str) or not a.strip() or len(a) > 255 or "\x00" in a for a in aliases)
                    or len(aliases) > 30 or (kind == "glossary" and aliases)):
                return self.respond(400, {"error": "Check name, Thai spelling, and aliases"})
            original, thai = original.strip(), thai.strip()
            scope = None
            if kind == "glossary" and ("use_when" in data or "avoid_when" in data):
                scope = (data.get("use_when", ""), data.get("avoid_when", ""))
                if any(not isinstance(value, str) or len(value) > 1000 or "\x00" in value for value in scope):
                    return self.respond(400, {"error": "Meaning conditions must be at most 1,000 characters each"})
                scope = tuple(value.strip() for value in scope)
                if scope[1] and not scope[0]:
                    return self.respond(400, {"error": "Describe when the special meaning applies"})
            voice_notes = None
            if kind == "character" and ("voice" in data or "voice_rules" in data):
                try:
                    voice_notes = write_voice(data.get("voice", ""), data.get("voice_rules", []))
                except ValueError as exc:
                    return self.respond(400, {"error": str(exc)})
            aliases = list(dict.fromkeys(a.strip() for a in aliases))
            create_only = data.get("create_only", False)
            if "create_only" in data and type(create_only) is not bool:
                return self.respond(400, {"error": "Invalid create_only flag"})
            expected_state = data.get("expected")
            if "expected" in data and not isinstance(expected_state, dict):
                return self.respond(400, {"error": "Invalid expected snapshot"})
            if "expected_thai" in data and not isinstance(data.get("expected_thai"), str):
                return self.respond(400, {"error": "Invalid expected_thai"})
            if "expected_approved" in data and type(data.get("expected_approved")) is not bool:
                return self.respond(400, {"error": "Invalid expected_approved"})
            has_expected_guard = any(key in data for key in ("expected", "expected_thai", "expected_approved"))
            if path == "/api/memory/preview":
                if kind == "glossary":
                    return self.respond(200, {"examples": [], "note": "ศัพท์เฉพาะมีผลกับการแปลครั้งถัดไป ไม่เปลี่ยนไฟล์ที่ส่งออกแล้ว"})
                candidate = Character(name=original, thai_name=thai, aliases=json.dumps(aliases, ensure_ascii=False),
                                      approved=approved, book_id=book_id, source_chapter=1)
                examples = []
                variants = [variant for variant in (original, *aliases) if variant and variant != thai]
                if approved and variants:
                    prefilter = or_(*(func.instr(TranslationRow.text, variant) > 0 for variant in variants))
                    with factory() as session:
                        rows = session.scalars(
                            select(TranslationRow.text)
                            .join(Paragraph)
                            .join(Chapter)
                            .where(Chapter.book_id == book_id, prefilter)
                            .order_by(Chapter.number, Paragraph.number)
                            .limit(PREVIEW_SCAN_LIMIT)
                        )
                        for before in rows:
                            after = normalize_names(before, [candidate])
                            if before != after:
                                examples.append({"before": before[:300], "after": after[:300]})
                                if len(examples) == 5:
                                    break
                return self.respond(200, {"examples": examples,
                                          "note": "ตัวอย่างไม่เกิน 5 ย่อหน้า; การ export จะใช้กฎเดียวกัน"})
            with factory.begin() as session:
                if kind == "character":
                    row = session.scalar(select(Character).where(Character.book_id == book_id, Character.name == original))
                    if create_only and row is not None:
                        return self.respond(409, {"error": "รายการนี้มีอยู่แล้ว กรุณาโหลดข้อมูลใหม่ก่อนแก้ไข"})
                    if has_expected_guard:
                        if row is None:
                            return self.respond(409, {"error": "รายการนี้ถูกลบหรือเปลี่ยนชื่อแล้ว กรุณาโหลดข้อมูลใหม่"})
                        current_voice, current_rules = read_voice(row.speech_notes)
                        current_snapshot = {
                            "thai": row.thai_name,
                            "approved": bool(row.approved),
                            "aliases": json.loads(row.aliases) if row.aliases else [],
                            "voice": current_voice,
                            "voice_rules": current_rules,
                        }
                        if isinstance(expected_state, dict):
                            for key in ("thai", "approved", "aliases", "voice", "voice_rules"):
                                if key in expected_state and expected_state[key] != current_snapshot[key]:
                                    return self.respond(409, {"error": "รายการนี้ถูกแก้ไขจากที่อื่นแล้ว กรุณาโหลดข้อมูลใหม่"})
                        if "expected_thai" in data and data["expected_thai"] != current_snapshot["thai"]:
                            return self.respond(409, {"error": "รายการนี้ถูกแก้ไขจากที่อื่นแล้ว กรุณาโหลดข้อมูลใหม่"})
                        if "expected_approved" in data and data["expected_approved"] != current_snapshot["approved"]:
                            return self.respond(409, {"error": "รายการนี้ถูกแก้ไขจากที่อื่นแล้ว กรุณาโหลดข้อมูลใหม่"})
                    if row is None:
                        row = Character(book_id=book_id, name=original, source_chapter=1)
                        session.add(row)
                    row.thai_name, row.aliases, row.approved = thai, json.dumps(aliases, ensure_ascii=False), approved
                    if voice_notes is not None:
                        row.speech_notes = voice_notes
                else:
                    row = session.scalar(select(Glossary).where(Glossary.book_id == book_id, Glossary.term == original))
                    if create_only and row is not None:
                        return self.respond(409, {"error": "รายการนี้มีอยู่แล้ว กรุณาโหลดข้อมูลใหม่ก่อนแก้ไข"})
                    existing_rule = session.get(GlossaryRule, row.id) if row is not None else None
                    if has_expected_guard:
                        if row is None:
                            return self.respond(409, {"error": "รายการนี้ถูกลบหรือเปลี่ยนชื่อแล้ว กรุณาโหลดข้อมูลใหม่"})
                        current_snapshot = {
                            "thai": row.thai,
                            "approved": bool(row.approved),
                            "use_when": existing_rule.use_when if existing_rule else "",
                            "avoid_when": existing_rule.avoid_when if existing_rule else "",
                        }
                        if isinstance(expected_state, dict):
                            for key in ("thai", "approved", "use_when", "avoid_when"):
                                if key in expected_state and expected_state[key] != current_snapshot[key]:
                                    return self.respond(409, {"error": "รายการนี้ถูกแก้ไขจากที่อื่นแล้ว กรุณาโหลดข้อมูลใหม่"})
                        if "expected_thai" in data and data["expected_thai"] != current_snapshot["thai"]:
                            return self.respond(409, {"error": "รายการนี้ถูกแก้ไขจากที่อื่นแล้ว กรุณาโหลดข้อมูลใหม่"})
                        if "expected_approved" in data and data["expected_approved"] != current_snapshot["approved"]:
                            return self.respond(409, {"error": "รายการนี้ถูกแก้ไขจากที่อื่นแล้ว กรุณาโหลดข้อมูลใหม่"})
                    if row is None:
                        row = Glossary(book_id=book_id, term=original, source_chapter=1)
                        session.add(row)
                    row.thai, row.approved = thai, approved
                    if scope is not None:
                        session.flush()
                        rule = existing_rule if existing_rule is not None else session.get(GlossaryRule, row.id)
                        if scope[0]:
                            if rule is None:
                                rule = GlossaryRule(glossary_id=row.id)
                                session.add(rule)
                            rule.use_when, rule.avoid_when = scope
                        elif rule is not None:
                            session.delete(rule)
            self.respond(200, {"saved": True})

    return ReviewHandler


def serve_review(factory: sessionmaker[Session], book_id: int, port: int = 8766):
    from novel_translator.config import load_settings
    from novel_translator.llm.clients import CloudClient
    settings = load_settings()
    with factory() as session:
        if session.get(Book, book_id) is None:
            raise ValueError(f"Unknown book ID {book_id}")
    backup = backup_database(factory)
    print(f"Database backup: {backup}")
    client_factory = lambda: CloudClient(settings.cloud_api_key, settings.cloud_model, settings.cloud_base_url)
    with ThreadingHTTPServer(("127.0.0.1", port), make_review_handler(factory, book_id, client_factory,
                                                                  settings.context_tokens)) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Translation review: {url} (Ctrl+C to stop)")
        webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
