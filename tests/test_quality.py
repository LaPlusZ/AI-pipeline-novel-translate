import json
from types import SimpleNamespace
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.request import Request
from http_helper import local_urlopen
from urllib.error import HTTPError
import pytest
from sqlalchemy import select
from test_pipeline import setup, FakeCloud
from novel_translator.db.models import Paragraph, TranslationRow, TranslationRevision, LLMUsage
from novel_translator.pipeline.orchestrator import import_book, translate_book
from novel_translator.pipeline.quality import check_quality
from novel_translator.review_server import make_review_handler
from novel_translator.schemas import QualityReport
from novel_translator.llm.clients import CloudClient


def test_quality_evidence_ids_staleness_usage_and_local_api(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "story.txt"; path.write_text("Chapter 1\n\nHe did not stop.", encoding="utf-8")
    book = import_book(factory, path, settings)
    translate_book(factory, book, 1, 1, settings, FakeCloud(), None)
    with factory() as session:
        paragraph = session.scalar(select(Paragraph)); row = session.get(TranslationRow, paragraph.id)
        pid, stable, text = paragraph.id, paragraph.stable_id, row.text
    finding = {"paragraph_id": stable, "category": "negation", "confidence": "possible",
        "source_quote": "did not", "translation_quote": "ไทย", "reason": "ตรวจคำปฏิเสธ", "suggestion": "เทียบความหมายกับต้นฉบับ"}
    class Reviewer:
        model = "fake"; usage = (20, 30); calls = 0
        def review(self, context):
            self.calls += 1
            assert context["drafts"][stable] == text
            return QualityReport(findings=[finding])
    client = Reviewer()
    data = {"paragraphs": [{"id": pid, "expected": text}]}
    result = check_quality(factory, book, 1, data, lambda: client)
    assert result["findings"][0]["kind"] == "accuracy"
    assert result["findings"][0]["id"] == pid
    for key, value in (("paragraph_id", "foreign"), ("source_quote", "invented evidence"),
                       ("translation_quote", "invented Thai evidence"), ("translation_quote", "")):
        old = finding[key]; finding[key] = value
        assert check_quality(factory, book, 1, data, lambda: client)["findings"] == []
        finding[key] = old
    with pytest.raises(LookupError):
        check_quality(factory, book + 1, 1, data, lambda: client)
    with pytest.raises(ValueError):
        check_quality(factory, book, 1, {"paragraphs": data["paragraphs"] * 2}, lambda: client)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_review_handler(factory, book, lambda: client))
    thread = Thread(target=server.serve_forever); thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/api/review/1/check"
        with pytest.raises(HTTPError) as error:
            local_urlopen(Request(url, json.dumps(data).encode(), {"Content-Type": "application/json", "Origin": "https://evil.example"}))
        assert error.value.code == 403
        with local_urlopen(Request(url, json.dumps(data).encode(), {"Content-Type": "application/json"})) as response:
            assert json.load(response)["findings"][0]["source_quote"] == "did not"
        with pytest.raises(HTTPError) as error:
            local_urlopen(Request(url, json.dumps({"paragraphs": [{"id": pid, "expected": "stale"}]}).encode(), {"Content-Type": "application/json"}))
        assert error.value.code == 409
    finally:
        server.shutdown(); server.server_close(); thread.join()
    with factory() as session:
        assert session.get(TranslationRow, pid).text == text
        assert session.scalar(select(TranslationRevision)) is None
        assert len(list(session.scalars(select(LLMUsage).where(LLMUsage.chunk_id.is_(None))))) == 6


def test_quality_cloud_prompt_and_schema_without_live_calls():
    client = CloudClient("dummy", "fake")
    def create(**kwargs):
        assert "exact source_quote" in kwargs["messages"][0]["content"]
        assert json.loads(kwargs["messages"][1]["content"])["drafts"] == {"p1": "ไทย"}
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content='{"findings": []}'))])
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    assert client.review({"drafts": {"p1": "ไทย"}}).findings == []
