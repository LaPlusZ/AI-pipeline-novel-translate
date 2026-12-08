import json
from types import SimpleNamespace

from ollama import ResponseError
import pytest

from novel_translator.llm.clients import CloudClient, PartialTranslationError
from novel_translator.pipeline.repair import translate_with_repairs


def _ollama_reply(content: str, prompt_tokens: int = 5, eval_tokens: int = 3):
    return SimpleNamespace(
        message=SimpleNamespace(content=content),
        prompt_eval_count=prompt_tokens,
        eval_count=eval_tokens,
    )


def test_ollama_contiguous_neighbor_windows_and_scoped_subbatch_hints():
    client = CloudClient("ollama", "qwen3:4b", "http://localhost:11434/v1/")
    seen_payloads = []

    def fake_chat(**kwargs):
        payload = json.loads(kwargs["messages"][1]["content"])
        seen_payloads.append(payload)
        ids = [pid for pid, _ in payload["targets"]]
        return _ollama_reply(json.dumps({"paragraphs": [{"paragraph_id": pid, "text": f"ไทย {pid}"} for pid in ids]}))

    client.local_client.chat = fake_chat
    targets = [(f"p{i}", f"Sentence {i}.") for i in range(11)]
    context = {
        "targets": targets,
        "reference_before": [("pre1", "Before 1."), ("pre2", "Before 2.")],
        "reference_after": [("post1", "After 1."), ("post2", "After 2.")],
        "glossary": [],
        "paragraph_glossary": {"p1": [("Rain", "เรน")], "p6": [("Echo", "เอคโค")]},
        "term_decisions": [
            {"paragraph_id": "p1", "term": "Rain", "sense": "apply"},
            {"paragraph_id": "p6", "term": "Echo", "sense": "apply"},
        ],
        "repair": {"errors": [
            {"paragraph_id": "p1", "reason": "missing Rain"},
            {"paragraph_id": "p10", "reason": "empty"},
        ]},
    }
    response = client.translate(context)
    assert [p.paragraph_id for p in response.paragraphs] == [f"p{i}" for i in range(11)]
    assert len(seen_payloads) == 3

    # Group 0 (p0..p4)
    assert [pid for pid, _ in seen_payloads[0]["reference_before"]] == ["pre1", "pre2"]
    assert [pid for pid, _ in seen_payloads[0]["reference_after"]] == ["p5", "p6"]
    assert seen_payloads[0]["paragraph_glossary"] == {"p1": [["Rain", "เรน"]]}
    assert [d["paragraph_id"] for d in seen_payloads[0]["term_decisions"]] == ["p1"]
    assert [e["paragraph_id"] for e in seen_payloads[0]["repair"]["errors"]] == ["p1"]

    # Group 1 (p5..p9): contiguous p3, p4 before and p10, post1 after (no gaps!)
    assert [pid for pid, _ in seen_payloads[1]["reference_before"]] == ["p3", "p4"]
    assert [pid for pid, _ in seen_payloads[1]["reference_after"]] == ["p10", "post1"]
    assert seen_payloads[1]["paragraph_glossary"] == {"p6": [["Echo", "เอคโค"]]}
    assert [d["paragraph_id"] for d in seen_payloads[1]["term_decisions"]] == ["p6"]
    assert "repair" not in seen_payloads[1]

    # Group 2 (p10): contiguous p8, p9 before and post1, post2 after
    assert [pid for pid, _ in seen_payloads[2]["reference_before"]] == ["p8", "p9"]
    assert [pid for pid, _ in seen_payloads[2]["reference_after"]] == ["post1", "post2"]
    assert "paragraph_glossary" not in seen_payloads[2]
    assert [e["paragraph_id"] for e in seen_payloads[2]["repair"]["errors"]] == ["p10"]


def test_ollama_retains_valid_subbatches_on_partial_failure_with_repair():
    client = CloudClient("ollama", "qwen3:4b", "http://localhost:11434/v1/")
    seen_target_ids = []
    fail_p5_once = [True]

    def fake_chat(**kwargs):
        payload = json.loads(kwargs["messages"][1]["content"])
        ids = [pid for pid, _ in payload["targets"]]
        seen_target_ids.append(ids)
        if "p5" in ids and fail_p5_once[0]:
            if ids == ["p5"]:
                fail_p5_once[0] = False
            return _ollama_reply("not valid json")
        return _ollama_reply(json.dumps({"paragraphs": [{"paragraph_id": pid, "text": f"คำแปล {pid}"} for pid in ids]}))

    client.local_client.chat = fake_chat
    context = {
        "targets": [(f"p{i}", f"Source paragraph {i}.") for i in range(6)],
        "reference_before": [],
        "reference_after": [],
        "glossary": [],
        "mandatory_glossary": [],
    }

    # Direct translate raises PartialTranslationError retaining p0..p4
    fail_p5_once[0] = True
    with pytest.raises(PartialTranslationError) as exc_info:
        client.translate(context)
    assert [p.paragraph_id for p in exc_info.value.paragraphs] == ["p0", "p1", "p2", "p3", "p4"]
    assert exc_info.value.failed_ids == ["p5"]

    # Through translate_with_repairs: attempt 2 ONLY requests p5, never re-translating p0..p4
    seen_target_ids.clear()
    fail_p5_once[0] = True
    usage = []
    result = translate_with_repairs(client, context, max_attempts=2, record_usage=lambda *t: usage.append(t))
    assert [p.paragraph_id for p in result.paragraphs] == [f"p{i}" for i in range(6)]
    assert seen_target_ids == [["p0", "p1", "p2", "p3", "p4"], ["p5"], ["p5"]]
    assert len(usage) == 2


def test_ollama_thinking_control_is_gated_to_qwen3_only():
    qwen = CloudClient("ollama", "qwen3:4b", "http://localhost:11434/v1/")
    qwen_calls = []
    qwen.local_client.chat = lambda **kwargs: (
        qwen_calls.append(kwargs),
        _ollama_reply('{"paragraphs":[{"paragraph_id":"p1","text":"สวัสดี"}]}'),
    )[1]
    qwen.translate({"targets": [("p1", "Hello.")], "reference_before": [], "reference_after": [], "glossary": []})
    assert qwen_calls[0]["think"] is False
    assert "/no_think" in qwen_calls[0]["messages"][0]["content"]

    llama = CloudClient("ollama", "llama3:8b", "http://localhost:11434/v1/")
    llama_calls = []
    llama.local_client.chat = lambda **kwargs: (
        llama_calls.append(kwargs),
        _ollama_reply('{"paragraphs":[{"paragraph_id":"p1","text":"สวัสดี"}]}'),
    )[1]
    llama.translate({"targets": [("p1", "Hello.")], "reference_before": [], "reference_after": [], "glossary": []})
    assert "think" not in llama_calls[0]
    assert "/no_think" not in llama_calls[0]["messages"][0]["content"]


def test_translategemma_detection_without_tag_compact_hints_and_retries():
    sleeps = []
    client = CloudClient("ollama", "translategemma", "http://localhost:11434/v1/", max_tokens=1024, sleep=sleeps.append)
    prompts = []
    attempts = [0]

    def fake_chat(**kwargs):
        attempts[0] += 1
        assert kwargs["options"] == {"num_predict": 1024}
        if attempts[0] == 1:
            raise ResponseError("service overloaded", status_code=503)
        if attempts[0] == 2:
            raise ConnectionError("temporary reset")
        prompts.append(kwargs["messages"][0]["content"])
        return _ollama_reply("คำแปลภาษาไทย", prompt_tokens=12, eval_tokens=6)

    client.local_client.chat = fake_chat
    context = {
        "targets": [("p1", "Rain smiled at Sunny."), ("p2", "The rain fell softly.")],
        "glossary": [("Spell", "มนตรา")],
        "characters": [
            {"name": "Sunny", "thai_name": "ซันนี่", "aliases": [], "speech_notes": "พูดห้วน", "voice_rules": []},
        ],
        "conditional_glossary": [{"term": "Rain", "thai": "เรน", "use_when": "person", "avoid_when": "weather"}],
        "paragraph_glossary": {"p1": [("Rain", "เรน")]},
        "term_decisions": [
            {"paragraph_id": "p1", "term": "Rain", "sense": "apply", "source_quote": "Rain smiled", "reason": "name"},
            {"paragraph_id": "p2", "term": "Rain", "sense": "other", "source_quote": "rain fell", "reason": "weather"},
        ],
        "style": {"guide": "กระชับ", "examples": [{"source": "He paused.", "thai": "เขาชะงัก"}]},
        "previous_summary": "Sunny met Rain.",
        "rolling_summary": "Older summary. Sunny met Rain.",
        "repair": {"errors": [{"paragraph_id": "p2", "reason": "missing Thai text"}]},
    }

    response = client.translate(context)
    assert [p.paragraph_id for p in response.paragraphs] == ["p1", "p2"]
    assert sleeps == [1, 2]
    assert len(prompts) == 2

    # Prompts must use compact plain-text hints rather than raw JSON dumps
    assert '{"guide"' not in prompts[0]
    assert '"term_decisions"' not in prompts[0]
    assert "Style guide: กระชับ." in prompts[0]
    assert "Rain = เรน" in prompts[0]
    assert "Fix previous translation errors" not in prompts[0]
    assert "ซันนี่ (พูดห้วน)" in prompts[0]

    # Paragraph 2 gets its own scoped repair & ordinary-meaning hint, not p1's Rain = เรน or Sunny voice note
    assert "Rain = เรน" not in prompts[1]
    assert "ordinary contextual meaning" in prompts[1]
    assert "Fix previous translation errors: missing Thai text." in prompts[1]
    assert "ซันนี่ (พูดห้วน)" not in prompts[1]
    assert "\n\n\nThe rain fell softly." in prompts[1]


def test_translategemma_does_not_retry_4xx_response_error():
    sleeps = []
    client = CloudClient("ollama", "translategemma:4b", "http://localhost:11434/v1/", sleep=sleeps.append)
    calls = [0]

    def bad_request(**kwargs):
        calls[0] += 1
        raise ResponseError("model not found", status_code=404)

    client.local_client.chat = bad_request
    with pytest.raises(ResponseError):
        client.translate({"targets": [("p1", "Hello.")], "glossary": [], "characters": []})
    assert calls[0] == 1
    assert sleeps == []
