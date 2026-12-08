from copy import deepcopy
from dataclasses import replace
from http.server import ThreadingHTTPServer
import json
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request

from http_helper import local_urlopen

import pytest
from sqlalchemy import select

from test_pipeline import setup
from novel_translator.db.models import LLMUsage, TranslationRow
from novel_translator.llm.clients import CloudClient
from novel_translator.memory.glossary import resolve_glossary
from novel_translator.pipeline.orchestrator import import_book, translate_book
from novel_translator.review_server import make_review_handler
from novel_translator.schemas import TermResolution, TranslationResponse


def decision(pid, quote, sense):
    return {"paragraph_id": pid, "term": "Rain", "source_quote": quote,
            "sense": sense, "reason": "Check the contextual sense"}


def test_scoped_glossary_api_and_shared_prompt_validation(tmp_path):
    settings, factory = setup(tmp_path)
    settings = replace(settings, target_tokens=1000, max_tokens=1200, continuity_summaries=False)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\nRain fell all night.\n\nRain smiled.", encoding="utf-8")
    book = import_book(factory, path, settings)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_review_handler(factory, book))
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/api/memory"
        data = {"kind": "glossary", "original": "Rain", "thai": "เรน", "approved": True,
                "use_when": "Rain is a person's name", "avoid_when": "weather, including sentence-initial Rain"}
        with local_urlopen(Request(url, json.dumps(data).encode(), {"Content-Type": "application/json"})):
            pass
        with local_urlopen(url) as response:
            assert json.load(response)["glossary"][0]["use_when"] == data["use_when"]
        with pytest.raises(HTTPError) as error:
            local_urlopen(Request(url, json.dumps({**data, "use_when": ""}).encode(), {"Content-Type": "application/json"}))
        assert error.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    class Cloud:
        model = "fake"
        usage = (3, 4)

        def __init__(self):
            self.requests = []
            self.resolutions = 0

        def resolve_terms(self, context):
            self.resolutions += 1
            assert len(context["candidates"]) == 2
            self.usage = (3, 4)
            return TermResolution(decisions=[decision(f"b{book}-c1-p1", "Rain fell", "other"),
                                             decision(f"b{book}-c1-p2", "Rain smiled", "apply")])

        def translate(self, context):
            self.requests.append(deepcopy(context))
            self.usage = (5, 6)
            assert ("Rain", "เรน") not in context["glossary"]
            return TranslationResponse.model_validate({"paragraphs": [
                {"paragraph_id": pid, "text": "ฝนตกตลอดคืน" if "fell" in text else
                 ("เธอยิ้ม" if len(self.requests) == 1 else "เรนยิ้ม")}
                for pid, text in context["targets"]]})

    cloud = Cloud()
    translate_book(factory, book, 1, 1, settings, cloud)
    assert cloud.resolutions == 1
    assert len(cloud.requests[1]["targets"]) == 1
    assert cloud.requests[0]["paragraph_glossary"] == {f"b{book}-c1-p2": [("Rain", "เรน")]}
    with factory() as session:
        assert [t.text for t in session.scalars(select(TranslationRow).order_by(TranslationRow.paragraph_id))] == ["ฝนตกตลอดคืน", "เรนยิ้ม"]
        assert [(u.input_tokens, u.output_tokens) for u in session.scalars(select(LLMUsage))] == [(3, 4), (5, 6), (5, 6)]


@pytest.mark.parametrize("decisions", [[], [decision("foreign", "Rain fell", "other")],
    [decision("a", "invented Rain", "apply")], [decision("a", "Rain fell", "other")] * 2])
def test_bad_term_resolutions_are_rejected_and_usage_is_counted(decisions):
    class Client:
        usage = (1, 2)

        def resolve_terms(self, context):
            return TermResolution(decisions=decisions)

    context = {"targets": [("a", "Rain fell.")], "conditional_glossary": [
        {"term": "Rain", "thai": "เรน", "use_when": "a person's name", "avoid_when": "weather"}]}
    usage = []
    with pytest.raises(ValueError):
        resolve_glossary(Client(), context, lambda *tokens: usage.append(tokens))
    assert usage == [(1, 2)]


def test_cloud_resolves_senses_without_live_provider():
    client = CloudClient("dummy", "fake")

    def create(**kwargs):
        assert "Capitalization alone" in kwargs["messages"][0]["content"]
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"decisions": [decision("a", "Rain fell", "other")]})))])

    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    assert client.resolve_terms({"targets": [("a", "Rain fell.")]}).decisions[0].sense == "other"
