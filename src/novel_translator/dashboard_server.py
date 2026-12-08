"""Local translation dashboard backed by the existing pipeline."""

import json
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Lock, Thread
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from novel_translator.config import Settings
from novel_translator.db.models import Book, Chapter, Chunk, LLMUsage, TranslationJob
from novel_translator.pipeline.orchestrator import reconcile_orphaned_jobs, resume_book, translate_book


STATIC = Path(__file__).with_name("static")


def make_dashboard_handler(factory: sessionmaker[Session], book_id: int, settings: Settings, providers):
    reconcile_orphaned_jobs(factory, book_id)
    state: dict = {"running": False, "error": "", "thread": None, "cancel": None}
    lock = Lock()

    def cancel_worker() -> None:
        with lock:
            cancel = state["cancel"]
        if cancel is not None:
            cancel.set()

    def shutdown_worker(timeout: float = 5.0) -> bool:
        with lock:
            cancel = state["cancel"]
            worker = state["thread"]
        if cancel is not None:
            cancel.set()
        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout)
        still_alive = worker is not None and worker.is_alive()
        reconcile_orphaned_jobs(factory, book_id, "Interrupted during dashboard shutdown")
        return not still_alive

    class DashboardHandler(BaseHTTPRequestHandler):
        def reply(self, status, payload, kind="application/json"):
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def local(self, write=False):
            port = self.server.server_port
            hosts = (f"127.0.0.1:{port}", f"localhost:{port}")
            origin = self.headers.get("Origin")
            return self.headers.get("Host") in hosts and (not write or origin is None or origin in
                (f"http://127.0.0.1:{port}", f"http://localhost:{port}"))

        def do_GET(self):
            if not self.local():
                return self.reply(403, {"error": "Local browser only"})
            path = urlsplit(self.path).path
            static = {"/": ("dashboard.html", "text/html"), "/dashboard.js": ("dashboard.js", "text/javascript"),
                      "/dashboard.css": ("dashboard.css", "text/css")}
            if path in static:
                name, kind = static[path]
                return self.reply(200, (STATIC / name).read_bytes(), kind)
            if path != "/api/dashboard":
                return self.reply(404, {"error": "Not found"})
            with lock:
                running, error = state["running"], state["error"]
            with factory() as session:
                book = session.get(Book, book_id)
                if book is None:
                    return self.reply(404, {"error": "Book not found"})
                chapters = list(session.scalars(select(Chapter.number).where(Chapter.book_id == book_id).order_by(Chapter.number)))
                counts = dict(session.execute(select(Chunk.status, func.count()).join(Chapter).where(
                    Chapter.book_id == book_id).group_by(Chunk.status)).all())
                failed = session.execute(select(Chapter.number, Chunk.number, Chunk.error).join(Chapter).where(
                    Chapter.book_id == book_id, Chunk.status == "failed").order_by(Chapter.number, Chunk.number)).all()
                usage = session.execute(select(func.coalesce(func.sum(LLMUsage.input_tokens), 0),
                                               func.coalesce(func.sum(LLMUsage.output_tokens), 0)).where(
                                                   LLMUsage.book_id == book_id)).one()
                latest = session.scalar(select(TranslationJob).where(TranslationJob.book_id == book_id)
                                        .order_by(TranslationJob.id.desc()))
                job_counts = dict(session.execute(select(Chunk.status, func.count()).join(Chapter).where(
                    Chapter.book_id == book_id, Chapter.number.between(latest.start_chapter, latest.end_chapter)
                ).group_by(Chunk.status)).all()) if latest else {}
            self.reply(200, {"book": book.title, "chapters": chapters, "chunks": counts,
                             "job_chunks": job_counts,
                             "failed": [{"chapter": n, "chunk": c, "error": e} for n, c, e in failed],
                             "input_tokens": usage[0], "output_tokens": usage[1],
                             "running": running, "error": error,
                             "last_job": {"start": latest.start_chapter, "end": latest.end_chapter,
                                          "status": latest.status, "cloud_only": latest.cloud_only} if latest else None})

        def do_POST(self):
            if not self.local(write=True):
                return self.reply(403, {"error": "Local browser only"})
            path = urlsplit(self.path).path
            if path not in ("/api/dashboard/start", "/api/dashboard/retry"):
                return self.reply(404, {"error": "Not found"})
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                return self.reply(415, {"error": "JSON required"})
            try:
                size = int(self.headers.get("Content-Length", ""))
                if not 0 < size <= 1000:
                    raise ValueError
                data = json.loads(self.rfile.read(size))
            except (ValueError, TypeError, UnicodeDecodeError):
                return self.reply(400, {"error": "Invalid request"})
            if not isinstance(data, dict):
                return self.reply(400, {"error": "Invalid request"})
            if path.endswith("/start"):
                start, end, cloud_only = data.get("start"), data.get("end"), data.get("cloud_only")
                if type(start) is not int or type(end) is not int or type(cloud_only) is not bool or start < 1 or end < start:
                    return self.reply(400, {"error": "Invalid chapter range"})
                with factory() as session:
                    exists = session.scalar(select(Chapter.id).where(Chapter.book_id == book_id,
                                                                      Chapter.number.between(start, end)).limit(1))
                if exists is None:
                    return self.reply(400, {"error": "No chapters in range"})
            else:
                with lock:
                    if state["running"]:
                        return self.reply(409, {"error": "A translation is already running"})
                with factory() as session:
                    latest = session.scalar(select(TranslationJob).where(TranslationJob.book_id == book_id)
                                            .order_by(TranslationJob.id.desc()))
                if latest is None or latest.status != "failed":
                    return self.reply(400, {"error": "No failed job to retry"})
                cloud_only = latest.cloud_only

            cancel = Event()

            def work():
                try:
                    cloud, local = providers(cloud_only)
                    if path.endswith("/start"):
                        translate_book(factory, book_id, start, end, settings, cloud, local, cancel_event=cancel)
                    else:
                        resume_book(factory, book_id, settings, cloud, local, cancel_event=cancel)
                except BaseException as exc:
                    with lock:
                        state["error"] = (str(exc) or type(exc).__name__)[:2000]
                finally:
                    with lock:
                        state["running"] = False
                        if state["cancel"] is cancel:
                            state["cancel"] = None
                        if state["thread"] is worker:
                            state["thread"] = None

            worker = Thread(target=work, daemon=True)
            with lock:
                if state["running"]:
                    return self.reply(409, {"error": "A translation is already running"})
                state["running"], state["error"], state["cancel"], state["thread"] = True, "", cancel, worker

            worker.start()
            self.reply(202, {"started": True})

    DashboardHandler.cancel_worker = staticmethod(cancel_worker)
    DashboardHandler.shutdown_worker = staticmethod(shutdown_worker)
    return DashboardHandler


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, server_address, RequestHandlerClass, worker_timeout: float = 5.0):
        self.worker_timeout = worker_timeout
        super().__init__(server_address, RequestHandlerClass)

    def shutdown(self):
        cancel_worker = getattr(self.RequestHandlerClass, "cancel_worker", None)
        if callable(cancel_worker):
            cancel_worker()
        super().shutdown()

    def server_close(self):
        try:
            shutdown_worker = getattr(self.RequestHandlerClass, "shutdown_worker", None)
            if callable(shutdown_worker):
                shutdown_worker(timeout=self.worker_timeout)
        finally:
            super().server_close()


def serve_dashboard(factory: sessionmaker[Session], book_id: int, settings: Settings, providers, port: int = 8767):
    with factory() as session:
        if session.get(Book, book_id) is None:
            raise ValueError(f"Unknown book ID {book_id}")
    handler = make_dashboard_handler(factory, book_id, settings, providers)
    with DashboardServer(("127.0.0.1", port), handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Translation dashboard: {url} (Ctrl+C to stop)")
        webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
