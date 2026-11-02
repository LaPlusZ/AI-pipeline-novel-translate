from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
import json
import pytest
from sqlalchemy import select
from test_pipeline import setup
from novel_translator.db.models import Chunk, LLMUsage, TranslationRow
from novel_translator.llm.clients import CloudClient
from novel_translator.pipeline.orchestrator import import_book, translate_book
from novel_translator.pipeline.repair import translate_with_repairs
from novel_translator.schemas import TranslationResponse


def response(*items):
    return TranslationResponse.model_validate({"paragraphs": [{"paragraph_id": pid, "text": text} for pid, text in items]})


class SequenceCloud:
    model = "fake"
    usage = (10, 20)
    def __init__(self, results):
        self.results = iter(results); self.requests = []
    def translate(self, context):
        self.requests.append(deepcopy(context))
        result = next(self.results)
        if isinstance(result, Exception):
            raise result
        return result


def context():
    return {"targets": [("a", "Sunny stopped."), ("b", "He spoke to Rain."), ("c", "She paused.")],
            "mandatory_glossary": [("Rain", "เรน")], "style": {"guide": "กระชับ"}}


def test_only_failed_paragraphs_are_repaired_and_all_attempts_count():
    cloud = SequenceCloud([response(("a", "ซันนี่หยุด"), ("b", "เขาพูดกับเธอ"), ("c", "She paused.")),
                           response(("b", "เขาพูดกับเรน"), ("c", "ไทย 他")), response(("c", "เธอชะงัก"))])
    usage = []
    result = translate_with_repairs(cloud, context(), 3, lambda *tokens: usage.append(tokens))
    assert [p.text for p in result.paragraphs] == ["ซันนี่หยุด", "เขาพูดกับเรน", "เธอชะงัก"]
    assert [[pid for pid, _ in req["targets"]] for req in cloud.requests] == [["a", "b", "c"], ["b", "c"], ["c"]]
    assert "Approved term missing" in cloud.requests[1]["repair"]["errors"][0]["reason"]
    assert cloud.requests[1]["repair"]["errors"][0]["previous_translation"] == "เขาพูดกับเธอ"
    assert "Chinese" in cloud.requests[2]["repair"]["errors"][0]["reason"]
    assert cloud.requests[2]["style"] == context()["style"]
    assert usage == [(10, 20)] * 3


@pytest.mark.parametrize("broken", [response(("a", "ไทย"), ("a", "ไทย")),
    response(("c", "ไทย"), ("b", "ไทย"), ("a", "ไทย")), response(("foreign", "ไทย")),
    ValueError("malformed JSON")])
def test_ambiguous_or_malformed_batches_get_explicit_feedback(broken):
    cloud = SequenceCloud([broken, response(("a", "ไทย"), ("b", "เรน"), ("c", "ไทย"))])
    result = translate_with_repairs(cloud, context(), 2, lambda *_: None)
    assert len(result.paragraphs) == 3
    assert cloud.requests[1]["targets"] == context()["targets"]
    assert len(cloud.requests[1]["repair"]["errors"]) == 3


def test_retry_limit_does_not_commit_partial_chunk_and_records_failed_usage(tmp_path):
    settings, factory = setup(tmp_path)
    settings = replace(settings, target_tokens=1000, max_tokens=1200, max_attempts=2)
    path = tmp_path / "book.txt"; path.write_text("Chapter 1\n\nA sentence.\n\nAnother sentence.", encoding="utf-8")
    book = import_book(factory, path, settings)
    cloud = SequenceCloud([response((f"b{book}-c1-p1", "ภาษาไทย"), (f"b{book}-c1-p2", "")),
                           response((f"b{book}-c1-p2", ""))])
    with pytest.raises(ValueError, match="after 2 attempts"):
        translate_book(factory, book, 1, 1, settings, cloud, None)
    with factory() as session:
        assert list(session.scalars(select(TranslationRow))) == []
        assert session.scalar(select(Chunk)).status == "failed"
        assert [(u.input_tokens, u.output_tokens) for u in session.scalars(select(LLMUsage))] == [(10, 20)] * 2


def test_transport_errors_are_not_retried_as_validation_repairs():
    cloud = SequenceCloud([RuntimeError("provider unavailable")])
    with pytest.raises(RuntimeError):
        translate_with_repairs(cloud, context(), 3, lambda *_: None)
    assert len(cloud.requests) == 1


def test_cloud_receives_repair_instructions_without_live_calls():
    client = CloudClient("dummy", "fake")
    def create(**kwargs):
        assert "correct the validation errors" in kwargs["messages"][0]["content"]
        assert json.loads(kwargs["messages"][1]["content"])["repair"]["errors"][0]["paragraph_id"] == "a"
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content='{"paragraphs":[{"paragraph_id":"a","text":"ไทย"}]}'))])
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    client.translate({"targets": [("a", "Hello")], "repair": {"errors": [{"paragraph_id": "a", "reason": "empty"}]}})
