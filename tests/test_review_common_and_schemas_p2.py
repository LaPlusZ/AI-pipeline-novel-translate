import json
from types import SimpleNamespace

from pydantic import ValidationError
import pytest
from sqlalchemy import select

from test_pipeline import FakeCloud, setup
from novel_translator.db.models import LLMUsage, Paragraph, TranslationRow
from novel_translator.llm.clients import CloudClient, LocalClient
from novel_translator.pipeline.orchestrator import import_book, translate_book
from novel_translator.pipeline.quality import check_quality
from novel_translator.pipeline.review_common import (
    RevisionProviderError,
    assert_char_budget,
    check_optimistic_match,
    make_review_client,
    record_usage_if_nonzero,
)
from novel_translator.pipeline.revision import RevisionProviderError as RevisionErrorAlias, suggest_revision
from novel_translator.pipeline.scene_review import check_scene
from novel_translator.schemas import CharacterSuggestion, EntityResponse, GlossarySuggestion, SummaryResponse


def _ollama_reply(payload: dict, prompt_tokens: int = 9, eval_tokens: int = 4):
    return SimpleNamespace(
        message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)),
        prompt_eval_count=prompt_tokens,
        eval_count=eval_tokens,
    )


def _cloud_reply(payload: dict):
    return SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=9, completion_tokens=4),
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))],
    )


def test_make_review_client_and_error_alias():
    assert RevisionProviderError is RevisionErrorAlias
    sentinel = object()
    assert make_review_client(lambda: sentinel) is sentinel
    with pytest.raises(RevisionProviderError, match="Provider configuration failed"):
        make_review_client(lambda: (_ for _ in ()).throw(ValueError("missing api key")))


def test_assert_char_budget_and_optimistic_match():
    assert assert_char_budget(["a" * 20_000, "b" * 20_000]) == 40_000
    with pytest.raises(ValueError, match="40,000"):
        assert_char_budget(["a" * 20_000, "b" * 20_001])
    with pytest.raises(ValueError, match="Custom limit hit"):
        assert_char_budget(["hello", "world"], limit=8, message="Custom limit hit")

    check_optimistic_match({1: "ไทย"}, {1: "ไทย"})
    check_optimistic_match("ไทย", "ไทย")
    with pytest.raises(RuntimeError, match="Translation changed elsewhere"):
        check_optimistic_match({1: "ใหม่"}, {1: "เดิม"})
    with pytest.raises(RuntimeError, match="Scene changed"):
        check_optimistic_match("ใหม่", "เดิม", "Scene changed")


def test_record_usage_if_nonzero_skips_zero_and_records_nonzero(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\nRain fell softly.", encoding="utf-8")
    book_id = import_book(factory, path, settings)

    with factory.begin() as session:
        assert record_usage_if_nonzero(session, book_id, 1, "quality", "fake", (0, 0)) is False
        assert record_usage_if_nonzero(session, book_id, 1, "quality", "fake", None) is False
        assert record_usage_if_nonzero(session, book_id, 1, "quality", "fake", (15, 0)) is True
        assert record_usage_if_nonzero(session, book_id, 1, "scene", "fake", (0, 7)) is True
        assert record_usage_if_nonzero(session, book_id, 1, "revision", "fake", (12, 8)) is True

    with factory() as session:
        rows = list(session.scalars(select(LLMUsage).where(LLMUsage.book_id == book_id).order_by(LLMUsage.id)))
        assert [(r.input_tokens, r.output_tokens) for r in rows] == [(15, 0), (0, 7), (12, 8)]


def test_review_endpoints_skip_zero_usage_on_prefailure_and_record_nonzero_failures(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\nAlice waited quietly.", encoding="utf-8")
    book_id = import_book(factory, path, settings)
    translate_book(factory, book_id, 1, 1, settings, FakeCloud(), None)
    with factory() as session:
        para = session.scalar(select(Paragraph))
        pid = para.id
        text = session.get(TranslationRow, pid).text

    class FailingClient:
        model = "fake-fail"

        def __init__(self, reported_usage):
            self.usage = (0, 0)
            self._reported_usage = reported_usage

        def _boom(self, _ctx):
            self.usage = self._reported_usage
            raise RuntimeError("upstream timeout")

        review = _boom
        review_scene = _boom
        translate = _boom

    # 1. Pre-response failure with (0, 0) usage records NO LLMUsage rows across all 3 endpoints.
    zero_client = FailingClient((0, 0))
    with pytest.raises(RevisionProviderError):
        check_quality(factory, book_id, 1, {"paragraphs": [{"id": pid, "expected": text}]}, lambda: zero_client)
    with pytest.raises(RevisionProviderError):
        check_scene(factory, book_id, 1, {"scene": pid, "paragraphs": [{"id": pid, "expected": text}]}, lambda: zero_client)
    with pytest.raises(RevisionProviderError):
        suggest_revision(
            factory, book_id, 1, pid,
            {"mode": "polish", "draft": text, "expected": text, "instruction": ""},
            lambda: zero_client,
        )
    with factory() as session:
        assert list(session.scalars(select(LLMUsage).where(LLMUsage.chunk_id.is_(None)))) == []

    # 2. Failure after provider returned tokens (25, 10) records usage rows for each attempt.
    paid_client = FailingClient((25, 10))
    with pytest.raises(RevisionProviderError):
        check_quality(factory, book_id, 1, {"paragraphs": [{"id": pid, "expected": text}]}, lambda: paid_client)
    with pytest.raises(RevisionProviderError):
        check_scene(factory, book_id, 1, {"scene": pid, "paragraphs": [{"id": pid, "expected": text}]}, lambda: paid_client)
    with pytest.raises(RevisionProviderError):
        suggest_revision(
            factory, book_id, 1, pid,
            {"mode": "polish", "draft": text, "expected": text, "instruction": ""},
            lambda: paid_client,
        )
    with factory() as session:
        rows = list(session.scalars(select(LLMUsage).where(LLMUsage.chunk_id.is_(None))))
        assert [(r.input_tokens, r.output_tokens) for r in rows] == [(25, 10), (25, 10), (25, 10)]


def test_entity_and_summary_schemas_forbid_extra_fields_and_enforce_bounds():
    # Valid edge cases succeed.
    valid_char = CharacterSuggestion(
        name="A" * 255,
        thai_name="ก" * 255,
        aliases=["x" * 255] * 20,
        speech_notes="n" * 2000,
    )
    valid_gloss = GlossarySuggestion(term="T" * 255, thai="ค" * 255)
    valid_entities = EntityResponse(characters=[valid_char], glossary=[valid_gloss])
    assert len(valid_entities.characters) == 1
    assert SummaryResponse(summary="ส" * 4000).summary == "ส" * 4000

    # Extra fields forbidden on all 4 models.
    with pytest.raises(ValidationError):
        CharacterSuggestion(name="Alice", unexpected="nope")
    with pytest.raises(ValidationError):
        GlossarySuggestion(term="Spell", thai="มนตรา", extra_field=1)
    with pytest.raises(ValidationError):
        EntityResponse(characters=[], glossary=[], unknown=True)
    with pytest.raises(ValidationError):
        SummaryResponse(summary="ok", extra_key="bad")

    # max_length bounds enforced.
    with pytest.raises(ValidationError):
        CharacterSuggestion(name="A" * 256)
    with pytest.raises(ValidationError):
        CharacterSuggestion(name="Alice", thai_name="ก" * 256)
    with pytest.raises(ValidationError):
        CharacterSuggestion(name="Alice", aliases=["a"] * 21)
    with pytest.raises(ValidationError):
        CharacterSuggestion(name="Alice", aliases=["a" * 256])
    with pytest.raises(ValidationError):
        CharacterSuggestion(name="Alice", speech_notes="s" * 2001)
    with pytest.raises(ValidationError):
        GlossarySuggestion(term="T" * 256, thai="คำ")
    with pytest.raises(ValidationError):
        GlossarySuggestion(term="Term", thai="ค" * 256)
    with pytest.raises(ValidationError):
        EntityResponse(characters=[CharacterSuggestion(name=f"C{i}") for i in range(101)])
    with pytest.raises(ValidationError):
        EntityResponse(glossary=[GlossarySuggestion(term=f"T{i}", thai="ค") for i in range(101)])
    with pytest.raises(ValidationError):
        SummaryResponse(summary="ส" * 4001)


def test_local_and_cloud_summarize_enforce_non_empty_and_length_limit():
    local = LocalClient("http://localhost:11434", "qwen3:4b")

    # Empty and whitespace-only summaries fail with ValueError.
    for bad_summary in ("", "   \n\t  "):
        local.client.chat = lambda val=bad_summary, **kwargs: _ollama_reply({"summary": val})
        with pytest.raises(ValueError, match="Invalid continuity summary"):
            local.summarize("Chapter text.")

    # Over-4000 char summary is rejected by schema + validation.
    local.client.chat = lambda **kwargs: _ollama_reply({"summary": "ก" * 4001})
    with pytest.raises((RuntimeError, ValueError)):
        local.summarize("Chapter text.")

    # Exactly 4000 chars succeeds.
    local.client.chat = lambda **kwargs: _ollama_reply({"summary": "ก" * 4000})
    assert len(local.summarize("Chapter text.").summary) == 4000

    # CloudClient.summarize matches the same behavior.
    cloud = CloudClient("dummy", "fake")
    cloud.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: _cloud_reply({"summary": "   "})))
    )
    with pytest.raises(ValueError, match="Invalid continuity summary"):
        cloud.summarize("Chapter text.")

    cloud.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: _cloud_reply({"summary": "ก" * 4001})))
    )
    with pytest.raises(ValueError):
        cloud.summarize("Chapter text.")
