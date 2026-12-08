from http.server import ThreadingHTTPServer
import json
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import httpx
import pytest
from openai import APIConnectionError, APIStatusError, APITimeoutError, BadRequestError, RateLimitError
from sqlalchemy import select

from test_pipeline import FakeCloud, setup
from novel_translator.db.models import Glossary, GlossaryRule, Paragraph, TranslationRow
from novel_translator.llm.clients import CloudClient, DEFAULT_MAX_TOKENS, DEFAULT_TIMEOUT, LocalClient, _extract_json_text
from novel_translator.memory.glossary import resolve_glossary
from novel_translator.pipeline.orchestrator import import_book, translate_book
from novel_translator.pipeline.quality import check_quality
from novel_translator.pipeline.repair import translate_with_repairs
from novel_translator.pipeline.revision import RevisionProviderError, suggest_revision
from novel_translator.pipeline.scene_review import check_scene
from novel_translator.review_server import make_review_handler
from novel_translator.schemas import SceneReport, TermResolution, TranslationResponse


def _http_response(status: int, body: dict | None = None):
    request = httpx.Request("POST", "https://api.example.test/v1/chat/completions")
    return httpx.Response(status, request=request, json=body or {"error": {"message": "error"}})


def _completion(content: str, prompt_tokens: int = 11, completion_tokens: int = 7):
    return SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens),
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
    )


def test_extract_json_text_handles_fences_and_prose():
    assert _extract_json_text('```json\n{"summary": "สวัสดี"}\n```') == '{"summary": "สวัสดี"}'
    assert _extract_json_text('Here is the result:\n{"findings": []}\nThanks!') == '{"findings": []}'
    assert _extract_json_text("   not json   ") == "not json"


def test_structured_endpoints_use_json_mode_max_tokens_and_strip_fences():
    client = CloudClient("dummy", "fake", timeout=45.0, max_tokens=2048, sleep=lambda _: None)
    assert client.timeout == 45.0
    assert client.max_tokens == 2048
    assert client.client.timeout == 45.0

    calls = []
    replies = iter([
        '```json\n{"characters": [], "glossary": []}\n```',
        'Sure:\n{"decisions": [{"paragraph_id": "p1", "term": "Rain", "sense": "other", "source_quote": "Rain fell", "reason": "weather"}]}',
        '```json\n{"findings": []}\n```',
        '```\n{"findings": []}\n```',
        'Result: {"decisions": []}',
        '```json\n{"summary": "เหตุการณ์สั้น ๆ"}\n```',
        '```json\n{"paragraphs": [{"paragraph_id": "p1", "text": "ฝนตก"}]}\n```',
    ])

    def create(**kwargs):
        calls.append(kwargs)
        return _completion(next(replies))

    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    assert client.discover({"targets": [("p1", "Rain fell.")]}).characters == []
    assert client.resolve_terms({"targets": [("p1", "Rain fell.")]}).decisions[0].sense == "other"
    assert client.review({"drafts": {"p1": "ฝนตก"}}).findings == []
    assert client.review_scene({"drafts": []}).findings == []
    assert client.verify_scene({"targets": []}).decisions == []
    assert client.summarize("Rain fell all night.").summary == "เหตุการณ์สั้น ๆ"
    assert client.translate({"targets": [("p1", "Rain fell.")]}).paragraphs[0].text == "ฝนตก"

    assert len(calls) == 7
    assert all(call["response_format"] == {"type": "json_object"} for call in calls)
    assert [call["max_tokens"] for call in calls] == [2048, 2048, 2048, 2048, 2048, 1024, 2048]


def test_bad_request_fallback_only_for_unsupported_response_format():
    sleeps = []
    client = CloudClient("dummy", "fake", sleep=sleeps.append)
    calls = []

    def unsupported_format(**kwargs):
        calls.append(kwargs)
        if "response_format" in kwargs:
            raise BadRequestError(
                "Unsupported parameter: response_format json_object",
                response=_http_response(400),
                body={"error": {"message": "response_format is not supported"}},
            )
        return _completion('```json\n{"findings": []}\n```')

    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=unsupported_format)))
    assert client.review({"drafts": {}}).findings == []
    assert len(calls) == 2
    assert "response_format" in calls[0] and "response_format" not in calls[1]
    assert sleeps == []

    calls.clear()

    def context_overflow(**kwargs):
        calls.append(kwargs)
        raise BadRequestError(
            "This model's maximum context length is exceeded",
            response=_http_response(400),
            body={"error": {"code": "context_length_exceeded"}},
        )

    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=context_overflow)))
    with pytest.raises(BadRequestError):
        client.review({"drafts": {}})
    assert len(calls) == 1


@pytest.mark.parametrize("error_factory", [
    lambda: RateLimitError("rate limited", response=_http_response(429), body=None),
    lambda: APIStatusError("bad gateway", response=_http_response(502), body=None),
    lambda: APIConnectionError(request=httpx.Request("POST", "https://api.example.test/v1/chat/completions")),
    lambda: APITimeoutError(request=httpx.Request("POST", "https://api.example.test/v1/chat/completions")),
])
def test_structured_requests_retry_transient_errors_with_backoff(error_factory):
    sleeps = []
    client = CloudClient("dummy", "fake", sleep=sleeps.append)
    attempts = 0

    def flaky(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise error_factory()
        return _completion('{"decisions": []}')

    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=flaky)))
    assert client.resolve_terms({"targets": []}).decisions == []
    assert attempts == 3
    assert sleeps == [1, 2]


def test_structured_requests_do_not_retry_client_4xx_status():
    sleeps = []
    client = CloudClient("dummy", "fake", sleep=sleeps.append)
    attempts = 0

    def forbidden(**kwargs):
        nonlocal attempts
        attempts += 1
        raise APIStatusError("unauthorized", response=_http_response(401), body=None)

    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=forbidden)))
    with pytest.raises(APIStatusError):
        client.discover({"targets": []})
    assert attempts == 1
    assert sleeps == []


def test_ollama_and_local_clients_configure_timeout_and_num_predict():
    cloud_local = CloudClient("ollama", "qwen3:4b", "http://localhost:11434/v1/", timeout=33.0, max_tokens=1500)
    assert cloud_local.local_client._client.timeout == httpx.Timeout(33.0)
    calls = []
    cloud_local.local_client.chat = lambda **kwargs: (
        calls.append(kwargs),
        SimpleNamespace(message=SimpleNamespace(content='```json\n{"findings": []}\n```'), prompt_eval_count=4, eval_count=2),
    )[1]
    assert cloud_local.review({"drafts": {}}).findings == []
    assert calls[0]["options"] == {"num_predict": 1500}

    local = LocalClient("http://localhost:11434", "qwen3:4b", timeout=42.0, max_tokens=1000)
    assert local.client._client.timeout == httpx.Timeout(42.0)
    local_calls = []
    local.client.chat = lambda **kwargs: (
        local_calls.append(kwargs),
        SimpleNamespace(message=SimpleNamespace(content='```json\n{"summary": "สรุปสั้น"}\n```')),
    )[1]
    assert local.summarize("Chapter text").summary == "สรุปสั้น"
    assert local_calls[0]["options"] == {"num_predict": 1000}
    assert DEFAULT_TIMEOUT > 0 and DEFAULT_MAX_TOKENS > 0


def test_resolve_glossary_case_insensitive_and_retries_with_feedback():
    class FlakyResolver:
        model = "fake"
        usage = (0, 0)

        def __init__(self):
            self.requests = []

        def resolve_terms(self, request):
            self.requests.append(request)
            self.usage = (7, 3)
            if len(self.requests) == 1:
                raise ValueError("malformed JSON")
            if len(self.requests) == 2:
                assert "repair" in request
                return TermResolution(decisions=[])
            assert "Missing glossary decisions" in request["repair"]["reason"]
            return TermResolution(decisions=[{
                "paragraph_id": "p1",
                "term": "rain",
                "sense": "apply",
                "source_quote": "Rain smiled",
                "reason": "person name",
            }])

        def translate(self, request):
            self.usage = (10, 5)
            return TranslationResponse.model_validate({
                "paragraphs": [{"paragraph_id": "p1", "text": "เรนยิ้ม"}]
            })

    client = FlakyResolver()
    usage = []
    context = {
        "targets": [("p1", "Rain smiled.")],
        "mandatory_glossary": [],
        "conditional_glossary": [
            {"term": "Rain", "thai": "เรน", "use_when": "character", "avoid_when": "weather"}
        ],
    }
    resolved = resolve_glossary(client, context, lambda *t: usage.append(t), max_attempts=3)
    assert resolved["paragraph_glossary"] == {"p1": [("Rain", "เรน")]}
    assert resolved["term_decisions"][0]["term"] == "Rain"
    assert usage == [(7, 3), (7, 3), (7, 3)]

    client2 = FlakyResolver()
    usage2 = []
    translated = translate_with_repairs(client2, context, max_attempts=3, record_usage=lambda *t: usage2.append(t))
    assert translated.paragraphs[0].text == "เรนยิ้ม"
    assert usage2 == [(7, 3), (7, 3), (7, 3), (10, 5)]


def test_review_endpoints_map_glossary_resolution_failures_to_502(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\nRain smiled quietly.", encoding="utf-8")
    book = import_book(factory, path, settings)
    translate_book(factory, book, 1, 1, settings, FakeCloud(), None)
    with factory.begin() as session:
        paragraph = session.scalar(select(Paragraph))
        pid, stable = paragraph.id, paragraph.stable_id
        row = session.get(TranslationRow, pid)
        row.text = "เรนยิ้มเบา ๆ"
        entry = Glossary(book_id=book, term="Rain", thai="เรน", approved=True, source_chapter=1)
        session.add(entry)
        session.flush()
        session.add(GlossaryRule(glossary_id=entry.id, use_when="character", avoid_when="weather"))

    class BrokenSenseClient:
        model = "fake"
        usage = (4, 2)

        def resolve_terms(self, context):
            raise ValueError("Invalid JSON from provider")

        def review_scene(self, context):
            return SceneReport(findings=[{
                "paragraph_id": stable,
                "translation_quote": "ยิ้มเบา ๆ",
                "category": "rhythm",
                "confidence": "possible",
                "related": [],
                "reason": "จังหวะสั้น",
                "suggestion": "ปรับจังหวะ",
            }])

    client = BrokenSenseClient()
    with pytest.raises(RevisionProviderError):
        check_quality(factory, book, 1, {"paragraphs": [{"id": pid, "expected": "เรนยิ้มเบา ๆ"}]}, lambda: client)
    with pytest.raises(RevisionProviderError):
        suggest_revision(factory, book, 1, pid, {
            "mode": "polish", "draft": "เรนยิ้มเบา ๆ", "expected": "เรนยิ้มเบา ๆ", "instruction": ""
        }, lambda: client)
    with pytest.raises(RevisionProviderError):
        check_scene(factory, book, 1, {
            "scene": pid, "paragraphs": [{"id": pid, "expected": "เรนยิ้มเบา ๆ"}]
        }, lambda: client)

    server = ThreadingHTTPServer(("127.0.0.1", 0), make_review_handler(factory, book, lambda: client))
    thread = Thread(target=server.serve_forever)
    thread.start()
    opener = build_opener(ProxyHandler({}))
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        for endpoint, payload in (
            ("/api/review/1/check", {"paragraphs": [{"id": pid, "expected": "เรนยิ้มเบา ๆ"}]}),
            (f"/api/review/1/{pid}/suggest", {"mode": "polish", "draft": "เรนยิ้มเบา ๆ", "expected": "เรนยิ้มเบา ๆ", "instruction": ""}),
            ("/api/review/1/scene-check", {"scene": pid, "paragraphs": [{"id": pid, "expected": "เรนยิ้มเบา ๆ"}]}),
        ):
            req = Request(base + endpoint, json.dumps(payload).encode(), {"Content-Type": "application/json"})
            with pytest.raises(HTTPError) as err:
                opener.open(req)
            assert err.value.code == 502
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
