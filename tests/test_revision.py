import json
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.request import Request
from http_helper import local_urlopen
from urllib.error import HTTPError
import pytest
from types import SimpleNamespace
from sqlalchemy import select
from novel_translator.config import Settings
from novel_translator.db.session import session_factory
from novel_translator.db.models import Paragraph, TranslationRow, LLMUsage, TranslationRevision
from novel_translator.memory.style import save_style
from novel_translator.pipeline.orchestrator import import_book, translate_book
from novel_translator.pipeline.revision import suggest_revision
from novel_translator.review_server import make_review_handler
from novel_translator.schemas import TranslationResponse
from novel_translator.llm.clients import CloudClient


class Fake:
    model = "fake"
    usage = (12, 15)
    calls = 0
    wrong_id = False
    def translate(self, context):
        self.calls += 1
        if "revision" in context:
            assert context["style"]["guide"] == "กระชับ"
            assert context["revision"]["draft"] == "คำแปลเดิม"
        return TranslationResponse.model_validate({"paragraphs": [
            {"paragraph_id": "wrong" if self.wrong_id else id, "text": "คำแปลใหม่"}
            for id, text in context["targets"]]})


def test_revision_instruction_and_draft_reach_provider_without_live_call():
    client = CloudClient("dummy", "fake")
    context = {"targets": [("p1", "He paused.")], "revision": {
        "mode": "dialogue", "draft": "เขาหยุด", "instruction": "กระชับ"}}
    def create(**kwargs):
        assert "dialogue means" in kwargs["messages"][0]["content"]
        assert json.loads(kwargs["messages"][1]["content"])["revision"] == context["revision"]
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
            "paragraphs": [{"paragraph_id": "p1", "text": "เขาชะงัก"}]})))])
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    assert client.translate(context).paragraphs[0].text == "เขาชะงัก"


def test_suggestion_is_preview_only_and_save_keeps_history(tmp_path):
    settings = Settings(database_url=f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    factory = session_factory(settings.database_url)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\nHe paused.", encoding="utf-8")
    book = import_book(factory, path, settings)
    fake = Fake()
    translate_book(factory, book, 1, 1, settings, fake, None)
    with factory.begin() as session:
        paragraph = session.scalar(select(Paragraph))
        pid = paragraph.id
        session.get(TranslationRow, pid).text = "คำแปลเดิม"
    save_style(factory, book, {"guide": "กระชับ", "examples": [], "version": 0})
    data = {"mode": "polish", "draft": "คำแปลเดิม", "expected": "คำแปลเดิม", "instruction": "ลดคำซ้ำ"}
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_review_handler(factory, book, lambda: fake))
    thread = Thread(target=server.serve_forever); thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}/api/review/1/{pid}"
        def post(url, body, **headers):
            return local_urlopen(Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", **headers}))
        with pytest.raises(HTTPError) as err:
            post(base + "/suggest", data, Origin="https://evil.example")
        assert err.value.code == 403
        with post(base + "/suggest", data) as response:
            assert json.load(response)["text"] == "คำแปลใหม่"
        with factory() as session:
            assert session.get(TranslationRow, pid).text == "คำแปลเดิม"
            assert session.scalar(select(LLMUsage).where(LLMUsage.chunk_id.is_(None))).input_tokens == 12
            assert session.scalar(select(TranslationRevision)) is None
        calls = fake.calls
        for invalid, code in (({**data, "expected": "stale"}, 409), ({**data, "mode": "bad"}, 400)):
            with pytest.raises(HTTPError) as err:
                post(base + "/suggest", invalid)
            assert err.value.code == code
        with pytest.raises(LookupError):
            suggest_revision(factory, book + 1, 1, pid, data, lambda: fake)
        assert fake.calls == calls
        fake.wrong_id = True
        with pytest.raises(HTTPError) as err:
            post(base + "/suggest", data)
        assert err.value.code == 400
        with factory() as session:
            assert session.get(TranslationRow, pid).text == "คำแปลเดิม"
        fake.wrong_id = False
        original_translate = fake.translate
        def failed(context):
            raise RuntimeError("private provider detail")
        fake.translate = failed
        with pytest.raises(HTTPError) as err:
            post(base + "/suggest", data)
        assert err.value.code == 502
        assert "private provider detail" not in err.value.read().decode()
        fake.translate = original_translate
        with post(base, {"text": "คำแปลใหม่", "expected": "คำแปลเดิม"}):
            pass
        with factory() as session:
            assert session.scalar(select(TranslationRevision)).previous_text == "คำแปลเดิม"
    finally:
        server.shutdown(); server.server_close(); thread.join()
