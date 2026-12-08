"""Tests for interrupt/cancel cleanup, orphan job recovery, and dashboard retry selection."""

import json
from threading import Event, Thread
from time import sleep
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest
from sqlalchemy import select

from novel_translator.config import Settings
from novel_translator.dashboard_server import DashboardServer, make_dashboard_handler
from novel_translator.db.models import Chunk, TranslationJob, TranslationRow
from novel_translator.db.session import session_factory
from novel_translator.pipeline.orchestrator import (
    TranslationCancelled,
    import_book,
    resume_book,
    translate_book,
)
from novel_translator.schemas import TranslationResponse

LOCAL_OPENER = build_opener(ProxyHandler({}))


def _setup_book(tmp_path, chapters_text: str):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'recovery.db').as_posix()}",
        target_tokens=5,
        max_tokens=15,
        continuity_summaries=False,
        entity_discovery=False,
    )
    factory = session_factory(settings.database_url)
    source = tmp_path / "story.txt"
    source.write_text(chapters_text, encoding="utf-8")
    book_id = import_book(factory, source, settings)
    return settings, factory, book_id


class OkCloud:
    model = "fake"
    usage = (4, 6)

    def __init__(self):
        self.calls = 0

    def translate(self, context):
        self.calls += 1
        return TranslationResponse.model_validate({
            "paragraphs": [{"paragraph_id": pid, "text": "ไทย " + text} for pid, text in context["targets"]]
        })


def _get_json(url: str) -> dict:
    with LOCAL_OPENER.open(url) as response:
        return json.load(response)


def _post_json(url: str, payload: dict) -> tuple[int, dict]:
    request = Request(
        url,
        json.dumps(payload).encode("utf-8"),
        {"Content-Type": "application/json"},
        method="POST",
    )
    with LOCAL_OPENER.open(request) as response:
        return response.status, json.load(response)


def test_keyboard_interrupt_marks_chunk_and_job_failed_and_allows_resume(tmp_path):
    settings, factory, book_id = _setup_book(
        tmp_path,
        "Chapter 1\n\nFirst sentence here.\n\nSecond sentence here.\n\nThird sentence here.",
    )

    class InterruptCloud(OkCloud):
        def translate(self, context):
            if self.calls == 1:
                self.calls += 1
                raise KeyboardInterrupt()
            return super().translate(context)

    with pytest.raises(KeyboardInterrupt):
        translate_book(factory, book_id, 1, 1, settings, InterruptCloud(), None)

    with factory() as session:
        jobs = list(session.scalars(select(TranslationJob).order_by(TranslationJob.id)))
        chunks = list(session.scalars(select(Chunk).order_by(Chunk.id)))
    assert [job.status for job in jobs] == ["failed"]
    assert all(chunk.status != "running" for chunk in chunks)
    assert any(chunk.status == "failed" and chunk.error == "KeyboardInterrupt" for chunk in chunks)

    completed, failed = resume_book(factory, book_id, settings, OkCloud(), None)
    assert failed == 0 and completed == len(chunks)
    with factory() as session:
        latest = session.scalar(select(TranslationJob).order_by(TranslationJob.id.desc()))
        assert latest.status == "completed"
        assert set(session.scalars(select(Chunk.status))) == {"completed"}


def test_cooperative_cancel_event_stops_between_chunks_cleanly(tmp_path):
    settings, factory, book_id = _setup_book(
        tmp_path,
        "Chapter 1\n\nOne sentence here.\n\nTwo sentence here.\n\nThree sentence here.",
    )
    cancel = Event()

    class CancelAfterFirstCloud(OkCloud):
        def translate(self, context):
            result = super().translate(context)
            cancel.set()
            return result

    cloud = CancelAfterFirstCloud()
    with pytest.raises(TranslationCancelled):
        translate_book(factory, book_id, 1, 1, settings, cloud, None, cancel_event=cancel)

    assert cloud.calls == 1
    with factory() as session:
        latest = session.scalar(select(TranslationJob).order_by(TranslationJob.id.desc()))
        statuses = list(session.scalars(select(Chunk.status).order_by(Chunk.id)))
    assert latest.status == "failed"
    assert statuses[0] == "completed"
    assert "running" not in statuses
    assert "pending" in statuses


def test_resume_book_recovers_orphaned_running_job_and_rejects_after_completed(tmp_path):
    settings, factory, book_id = _setup_book(
        tmp_path,
        "Chapter 1\n\nAlpha paragraph.\n\nChapter 2\n\nBeta paragraph.",
    )
    with factory.begin() as session:
        session.add(TranslationJob(book_id=book_id, start_chapter=1, end_chapter=2, cloud_only=True, status="running"))
        first_chunk = session.scalar(select(Chunk).order_by(Chunk.id))
        first_chunk.status = "running"

    resume_book(factory, book_id, settings, OkCloud(), None)
    with factory() as session:
        jobs = list(session.scalars(select(TranslationJob).order_by(TranslationJob.id)))
        rows = list(session.scalars(select(TranslationRow)))
    assert [job.status for job in jobs] == ["failed", "completed"]
    assert len(rows) == 2

    # Even though job #1 is failed, latest job #2 is completed -> resume_book must refuse.
    with pytest.raises(ValueError, match="No failed job to resume"):
        resume_book(factory, book_id, settings, OkCloud(), None)


def test_dashboard_startup_reconciles_orphaned_running_job_for_retry(tmp_path):
    settings, factory, book_id = _setup_book(tmp_path, "Chapter 1\n\nHello world.")
    with factory.begin() as session:
        session.add(TranslationJob(book_id=book_id, start_chapter=1, end_chapter=1, cloud_only=True, status="running"))
        chunk = session.scalar(select(Chunk).order_by(Chunk.id))
        chunk.status = "running"

    handler = make_dashboard_handler(factory, book_id, settings, lambda cloud_only: (OkCloud(), None))
    server = DashboardServer(("127.0.0.1", 0), handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        state = _get_json(base + "/api/dashboard")
        assert state["running"] is False
        assert state["last_job"]["status"] == "failed"
        assert state["chunks"].get("running", 0) == 0
        assert state["chunks"].get("failed", 0) == 1

        status, body = _post_json(base + "/api/dashboard/retry", {})
        assert status == 202 and body == {"started": True}

        for _ in range(100):
            state = _get_json(base + "/api/dashboard")
            if not state["running"]:
                break
            sleep(0.02)
        assert state["last_job"]["status"] == "completed"
        assert state["chunks"]["completed"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_dashboard_shutdown_cancels_worker_and_leaves_no_running_job(tmp_path):
    settings, factory, book_id = _setup_book(
        tmp_path,
        "Chapter 1\n\nFirst line here.\n\nSecond line here.\n\nThird line here.",
    )
    entered_first = Event()
    release_first = Event()

    class GatedCloud(OkCloud):
        def translate(self, context):
            if self.calls == 0:
                entered_first.set()
                release_first.wait(timeout=3.0)
            return super().translate(context)

    cloud = GatedCloud()
    handler = make_dashboard_handler(factory, book_id, settings, lambda cloud_only: (cloud, None))
    server = DashboardServer(("127.0.0.1", 0), handler, worker_timeout=3.0)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        status, _ = _post_json(base + "/api/dashboard/start", {"start": 1, "end": 1, "cloud_only": True})
        assert status == 202
        assert entered_first.wait(timeout=3.0)

        # Concurrent retry while running must return 409 Conflict, not 400.
        with pytest.raises(HTTPError) as conflict:
            _post_json(base + "/api/dashboard/retry", {})
        assert conflict.value.code == 409
    finally:
        server.shutdown()
        release_first.set()
        server.server_close()
        thread.join()

    assert cloud.calls == 1
    with factory() as session:
        jobs = list(session.scalars(select(TranslationJob).order_by(TranslationJob.id)))
        chunks = list(session.scalars(select(Chunk).order_by(Chunk.id)))
    assert [job.status for job in jobs] == ["failed"]
    assert all(chunk.status != "running" for chunk in chunks)
    assert chunks[0].status == "completed"


def test_dashboard_retry_rejects_when_newer_job_completed(tmp_path):
    settings, factory, book_id = _setup_book(
        tmp_path,
        "Chapter 1\n\nFirst chapter.\n\nChapter 2\n\nSecond chapter.",
    )
    with factory.begin() as session:
        session.add(TranslationJob(book_id=book_id, start_chapter=1, end_chapter=1, cloud_only=True, status="failed"))
        session.add(TranslationJob(book_id=book_id, start_chapter=2, end_chapter=2, cloud_only=True, status="completed"))

    cloud = OkCloud()
    handler = make_dashboard_handler(factory, book_id, settings, lambda cloud_only: (cloud, None))
    server = DashboardServer(("127.0.0.1", 0), handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        state = _get_json(base + "/api/dashboard")
        assert state["last_job"]["status"] == "completed"
        with pytest.raises(HTTPError) as error:
            _post_json(base + "/api/dashboard/retry", {})
        assert error.value.code == 400
        assert cloud.calls == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
