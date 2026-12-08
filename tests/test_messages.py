from dataclasses import replace
from http.server import ThreadingHTTPServer
import json
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request

from http_helper import local_urlopen

import pytest
from sqlalchemy import select

from test_pipeline import FakeCloud, setup
from novel_translator.db.models import LLMUsage, Paragraph, TranslationRow
from novel_translator.memory.messages import list_messages, save_message
from novel_translator.pipeline.orchestrator import import_book, translate_book
from novel_translator.review_server import make_review_handler


def test_approved_messages_reuse_exact_book_scoped_text_and_do_not_rewrite_history(tmp_path):
    settings, factory = setup(tmp_path)
    settings = replace(settings, target_tokens=1000, max_tokens=1200)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\n[Your trial has begun.]\n\nChapter 2\n\n[Your trial has begun.]\n\n"
                    "The door opened.\n\n[Your second trial has begun.]", encoding="utf-8")
    book = import_book(factory, path, settings)
    translate_book(factory, book, 1, 1, settings, FakeCloud())
    with factory() as session:
        entry = list_messages(session, book)[0]
        assert entry["count"] == 2
        assert entry["variants"] == [{"thai": "ไทย [Your trial has begun.]", "count": 1}]
    data = {"source": entry["source"], "thai": "[บททดสอบของคุณเริ่มขึ้นแล้ว]", "approved": True, "version": 0}
    result = save_message(factory, book, data)
    assert result["version"] == 1
    with pytest.raises(RuntimeError):
        save_message(factory, book, data)
    with pytest.raises(LookupError):
        save_message(factory, book + 1, data)
    with pytest.raises(ValueError):
        save_message(factory, book, {**data, "thai": data["source"]})
    with pytest.raises(LookupError):
        save_message(factory, book, {**data, "source": "[Invented message.]"})

    class Cloud(FakeCloud):
        def translate(self, context):
            assert [text for _, text in context["targets"]] == ["The door opened.", "[Your second trial has begun.]"]
            return super().translate(context)

    cloud = Cloud()
    translate_book(factory, book, 2, 2, settings, cloud)
    with factory() as session:
        rows = list(session.scalars(select(TranslationRow).order_by(TranslationRow.paragraph_id)))
        assert rows[0].text == entry["variants"][0]["thai"]
        assert rows[1].text == data["thai"]
        assert len(list(session.scalars(select(LLMUsage)))) == 2
    assert cloud.calls == 1


def test_messages_local_api_approval_and_zero_provider_calls_for_cached_chapter(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\n[Trial begins.]\n\nChapter 2\n\n[Trial begins.]", encoding="utf-8")
    book = import_book(factory, path, settings)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_review_handler(factory, book))
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/api/messages"
        with local_urlopen(url) as response:
            assert json.load(response)["messages"][0]["variants"] == []
        body = json.dumps({"source": "[Trial begins.]", "thai": "[เริ่มบททดสอบ]", "approved": True, "version": 0}).encode()
        with pytest.raises(HTTPError) as error:
            local_urlopen(Request(url, body, {"Content-Type": "application/json", "Origin": "https://other.example"}))
        assert error.value.code == 403
        with local_urlopen(Request(url, body, {"Content-Type": "application/json"})) as response:
            assert json.load(response)["version"] == 1
        with pytest.raises(HTTPError) as error:
            local_urlopen(Request(url, body, {"Content-Type": "application/json"}))
        assert error.value.code == 409
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    cloud = FakeCloud()
    translate_book(factory, book, 1, 2, settings, cloud)
    assert cloud.calls == 0
    with factory() as session:
        assert all(row.text == "[เริ่มบททดสอบ]" for row in session.scalars(select(TranslationRow)))
        assert list(session.scalars(select(LLMUsage))) == []
