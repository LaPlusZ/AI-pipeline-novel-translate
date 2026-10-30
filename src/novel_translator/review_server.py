"""Local-only editor for comparing source paragraphs with saved translations."""

import json
import re
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from novel_translator.db.models import Book, Chapter, Paragraph, TranslationRow


STATIC = Path(__file__).with_name("static")
CHAPTER_PATH = re.compile(r"/api/review/(\d+)")
SAVE_PATH = re.compile(r"/api/review/(\d+)/(\d+)")


def make_review_handler(factory: sessionmaker[Session], book_id: int):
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
                      "/review.js": ("review.js", "text/javascript")}
            if path in static:
                name, kind = static[path]
                return self.respond(200, (STATIC / name).read_bytes(), kind)
            with factory() as session:
                if path == "/api/review.json":
                    book = session.get(Book, book_id)
                    if book is None:
                        return self.respond(404, {"error": "Book not found"})
                    chapters = list(session.scalars(select(Chapter.number).where(Chapter.book_id == book_id)
                                                    .order_by(Chapter.number)))
                    return self.respond(200, {"book": book.title, "chapters": chapters})
                if match := CHAPTER_PATH.fullmatch(path):
                    number = int(match.group(1))
                    chapter = session.scalar(select(Chapter).where(Chapter.book_id == book_id, Chapter.number == number))
                    if chapter is None:
                        return self.respond(404, {"error": "Chapter not found"})
                    rows = session.execute(select(Paragraph, TranslationRow)
                                           .outerjoin(TranslationRow, TranslationRow.paragraph_id == Paragraph.id)
                                           .where(Paragraph.chapter_id == chapter.id).order_by(Paragraph.number)).all()
                    return self.respond(200, {"number": number, "paragraphs": [
                        {"id": paragraph.id, "source": paragraph.text,
                         "translation": translation.text if translation else None}
                        for paragraph, translation in rows]})
            self.respond(404, {"error": "Not found"})

        def do_POST(self):
            path = urlsplit(self.path).path
            match = SAVE_PATH.fullmatch(path)
            if match is None:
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
            if not isinstance(data, dict) or not isinstance(data.get("text"), str) or not isinstance(data.get("expected"), str):
                return self.respond(400, {"error": "Text and expected translation required"})
            text = data["text"].strip()
            if not text or len(text) > 50_000 or "\x00" in text:
                return self.respond(400, {"error": "Translation must contain 1–50,000 characters"})
            with factory.begin() as session:
                row = session.execute(select(TranslationRow).join(Paragraph)
                                      .join(Chapter, Paragraph.chapter_id == Chapter.id)
                                      .where(Chapter.book_id == book_id, Chapter.number == int(match.group(1)),
                                             Paragraph.id == int(match.group(2)))).scalar_one_or_none()
                if row is None:
                    return self.respond(404, {"error": "Translated paragraph not found"})
                if row.text != data["expected"]:
                    return self.respond(409, {"error": "Translation changed elsewhere; reload this chapter"})
                row.text = text
            self.respond(200, {"text": text})

    return ReviewHandler


def serve_review(factory: sessionmaker[Session], book_id: int, port: int = 8766):
    with factory() as session:
        if session.get(Book, book_id) is None:
            raise ValueError(f"Unknown book ID {book_id}")
    with ThreadingHTTPServer(("127.0.0.1", port), make_review_handler(factory, book_id)) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Translation review: {url} (Ctrl+C to stop)")
        webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
