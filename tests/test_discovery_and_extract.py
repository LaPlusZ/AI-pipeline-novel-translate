from dataclasses import replace
import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from test_pipeline import FakeCloud, setup
from novel_translator.db.models import Character, EntityScan, Glossary, LLMUsage, TranslationRow
from novel_translator.llm.clients import EXTRACT_MAX_CHARS, LocalClient
from novel_translator.pipeline.discovery import discover_book
from novel_translator.pipeline.orchestrator import import_book, resume_book, translate_book
from novel_translator.schemas import DiscoveryResponse, EntityResponse, SummaryResponse, TranslationResponse


class ThaiCloud(FakeCloud):
    def translate(self, context):
        self.calls += 1
        if self.fail and self.calls == 2:
            raise RuntimeError("interrupted")
        return TranslationResponse.model_validate({"paragraphs": [
            {"paragraph_id": pid, "text": f"คำแปลภาษาไทยของย่อหน้า {pid}"} for pid, _ in context["targets"]]})


class TrackingLocal:
    def __init__(self, model="qwen3:4b", fail_on=None, usage=(15, 7)):
        self.model = model
        self.fail_on = fail_on
        self._usage = usage
        self.usage = (0, 0)
        self.extract_calls = []

    def extract(self, text: str) -> EntityResponse:
        self.extract_calls.append(text)
        self.usage = self._usage
        if self.fail_on is not None and len(self.extract_calls) in self.fail_on:
            raise RuntimeError("Ollama invalid JSON")
        glossary = []
        characters = []
        if "Moonstone" in text:
            glossary.append({"term": "Moonstone", "thai": "ศิลาจันทรา"})
        if "TailMarker" in text:
            characters.append({"name": "TailMarker", "thai_name": "เทลมาร์กเกอร์"})
        return EntityResponse(characters=characters, glossary=glossary)

    def summarize(self, text: str) -> SummaryResponse:
        return SummaryResponse(summary="Short summary.")


def test_local_extract_failure_logs_warning_records_usage_and_continues_translation(tmp_path, caplog):
    settings, factory = setup(tmp_path)
    settings = replace(settings, target_tokens=1000, max_tokens=1200, continuity_summaries=False)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\nAlice opened the Moonstone gate.", encoding="utf-8")
    book_id = import_book(factory, path, settings)
    local = TrackingLocal(fail_on={1}, usage=(42, 9))

    with caplog.at_level(logging.WARNING):
        completed, failed = translate_book(factory, book_id, 1, 1, settings, FakeCloud(), local)

    assert (completed, failed) == (1, 0)
    assert any("local extraction unavailable" in rec.message for rec in caplog.records)
    with factory() as session:
        assert len(list(session.scalars(select(TranslationRow)))) == 1
        assert session.scalar(select(EntityScan)) is None
        local_usages = list(session.scalars(select(LLMUsage).where(LLMUsage.provider == "local")))
        assert len(local_usages) == 1
        assert (local_usages[0].input_tokens, local_usages[0].output_tokens) == (42, 9)
        assert local_usages[0].model == "qwen3:4b"
        assert local_usages[0].chunk_id is None


def test_local_extract_chunks_over_10k_chars_without_truncation_and_records_usage(tmp_path):
    settings, factory = setup(tmp_path)
    settings = replace(settings, target_tokens=1000, max_tokens=1200, continuity_summaries=False)
    # 16 paragraphs * ~1000 chars each (~16,000 chars > old 12,000 char silent truncation)
    filler = "Word " * 200  # 1000 chars
    paragraphs = [f"Paragraph {i} mentions Moonstone. {filler}".strip() for i in range(15)]
    paragraphs.append("Final paragraph introduces TailMarker after 15k characters.")
    path = tmp_path / "long_chapter.txt"
    path.write_text("Chapter 1\n\n" + "\n\n".join(paragraphs), encoding="utf-8")
    book_id = import_book(factory, path, settings)
    local = TrackingLocal(usage=(100, 25))

    translate_book(factory, book_id, 1, 1, settings, ThaiCloud(), local)

    assert len(local.extract_calls) >= 2
    assert all(len(call) <= EXTRACT_MAX_CHARS for call in local.extract_calls)
    assert any("TailMarker" in call for call in local.extract_calls)
    with factory() as session:
        assert session.scalar(select(Glossary).where(Glossary.term == "Moonstone")) is not None
        assert session.scalar(select(Character).where(Character.name == "TailMarker")) is not None
        local_usages = list(session.scalars(select(LLMUsage).where(LLMUsage.provider == "local")))
        assert len(local_usages) == len(local.extract_calls)
        assert all((u.input_tokens, u.output_tokens) == (100, 25) for u in local_usages)


def test_local_client_extract_direct_chunks_large_text_and_tracks_usage():
    local = LocalClient("http://localhost:11434", "qwen3:4b", timeout=30.0, max_tokens=512)
    prompts = []

    def fake_chat(**kwargs):
        user_msg = kwargs["messages"][1]["content"]
        prompts.append(user_msg)
        if "TailToken" in user_msg:
            content = '{"characters": [{"name": "TailToken", "thai_name": "เทล"}], "glossary": []}'
        else:
            content = '{"characters": [], "glossary": [{"term": "HeadTerm", "thai": "หัว"}]}'
        return SimpleNamespace(
            message=SimpleNamespace(content=content),
            prompt_eval_count=60,
            eval_count=12,
        )

    local.client.chat = fake_chat
    long_text = ("HeadTerm " + "a" * 6000) + "\n\n" + ("b" * 6000) + "\n\n" + "TailToken appears at the end."
    result = local.extract(long_text)

    assert len(prompts) >= 2
    assert any("TailToken" in p for p in prompts)
    assert [g.term for g in result.glossary] == ["HeadTerm"]
    assert [c.name for c in result.characters] == ["TailToken"]
    assert local.usage == (60 * len(prompts), 12 * len(prompts))

    # Even when JSON validation fails, LocalClient records reported token usage before raising.
    local.client.chat = lambda **kwargs: SimpleNamespace(
        message=SimpleNamespace(content="not valid json"),
        prompt_eval_count=33,
        eval_count=5,
    )
    with pytest.raises(RuntimeError, match="Ollama unavailable or invalid response"):
        local.extract("Short text.")
    assert local.usage == (33, 5)


def test_local_extract_checkpoints_entity_scan_and_skips_on_resume(tmp_path):
    settings, factory = setup(tmp_path)
    settings = replace(settings, target_tokens=5, max_tokens=20, continuity_summaries=False)
    path = tmp_path / "resume_story.txt"
    path.write_text("Chapter 1\n\nMoonstone glowed brightly.\n\nTailMarker walked past.", encoding="utf-8")
    book_id = import_book(factory, path, settings)

    local = TrackingLocal(usage=(20, 8))
    cloud = FakeCloud(fail=True)
    with pytest.raises(RuntimeError, match="interrupted"):
        translate_book(factory, book_id, 1, 1, settings, cloud, local)

    assert len(local.extract_calls) == 1
    with factory() as session:
        scan = session.scalar(select(EntityScan))
        assert scan is not None
        assert scan.version == "local-1"

    cloud.fail = False
    resume_book(factory, book_id, settings, cloud, local)
    # Resume skips local.extract for the already-checkpointed chapter.
    assert len(local.extract_calls) == 1
    with factory() as session:
        local_usages = list(session.scalars(select(LLMUsage).where(LLMUsage.provider == "local")))
        assert len(local_usages) == 1


def test_discovery_dedups_character_aliases_and_out_of_order_chapters(tmp_path):
    settings, factory = setup(tmp_path)
    settings = replace(settings, target_tokens=1000, max_tokens=1200, continuity_summaries=False)
    path = tmp_path / "out_of_order.txt"
    path.write_text(
        "Chapter 1\n\nMongrel lifted the Soul Shard while Aria watched.\n\n"
        "Chapter 2\n\nSunny hid the Soul Shard.",
        encoding="utf-8",
    )
    book_id = import_book(factory, path, settings)
    with factory.begin() as session:
        # Entries added from a later chapter (chapter 2) with aliases on Character.
        session.add(Character(
            book_id=book_id, name="Sunny", thai_name="ซันนี่",
            aliases='["Mongrel", "ซันนี"]', speech_notes="", approved=True, source_chapter=2,
        ))
        session.add(Glossary(
            book_id=book_id, term="Soul Shard", thai="เศษวิญญาณ",
            approved=True, source_chapter=2,
        ))

    seen_known = []

    class OutOfOrderCloud(FakeCloud):
        def discover(self, context):
            seen_known.append(context["known"])
            pid, text = context["targets"][0]
            # Deliberately propose existing alias ("Mongrel"), existing future-chapter glossary ("Soul Shard"),
            # and one genuinely new character ("Aria").
            return DiscoveryResponse(
                characters=[
                    {"paragraph_id": pid, "original": "Mongrel", "thai": "มองเกรล", "source_quote": text},
                    {"paragraph_id": pid, "original": "Aria", "thai": "อาเรีย", "source_quote": text},
                ],
                glossary=[
                    {"paragraph_id": pid, "original": "Soul Shard", "thai": "ชิ้นส่วนวิญญาณ", "source_quote": text},
                ],
            )

    added, skipped = discover_book(factory, book_id, 1, 1, OutOfOrderCloud())
    assert (added, skipped) == (1, 0)
    known_originals = {entry["original"] for entry in seen_known[0]}
    assert "Mongrel" in known_originals
    assert "Soul Shard" in known_originals

    with factory() as session:
        chars = list(session.scalars(select(Character).order_by(Character.name)))
        assert [c.name for c in chars] == ["Aria", "Sunny"]
        terms = list(session.scalars(select(Glossary)))
        assert [t.term for t in terms] == ["Soul Shard"]


def test_discovery_token_cap_respects_settings_max_tokens_above_3000(tmp_path):
    settings, factory = setup(tmp_path)
    # ~14,000 chars -> ~3,500 estimated tokens (> 3,000 default cap, <= 4,000 settings.max_tokens)
    long_para = "Sunny walked forward. " + ("silent stone corridor " * 630)
    settings = replace(settings, target_tokens=3600, max_tokens=4000, continuity_summaries=False)
    path = tmp_path / "huge_para.txt"
    path.write_text("Chapter 1\n\n" + long_para, encoding="utf-8")
    book_id = import_book(factory, path, settings)

    class BigBatchCloud(ThaiCloud):
        def __init__(self):
            super().__init__()
            self.scans = []

        def discover(self, context):
            self.scans.append(context)
            pid, text = context["targets"][0]
            return DiscoveryResponse(
                characters=[{"paragraph_id": pid, "original": "Sunny", "thai": "ซันนี่", "source_quote": "Sunny walked forward."}],
                glossary=[],
            )

    # Default 3000 cap rejects a 3500-token paragraph
    with pytest.raises(ValueError, match="exceeds max_tokens"):
        discover_book(factory, book_id, 1, 1, BigBatchCloud(), max_tokens=1200)

    # translate_book passes settings.max_tokens (4000), so discovery succeeds
    cloud = BigBatchCloud()
    translate_book(factory, book_id, 1, 1, settings, cloud)
    assert len(cloud.scans) == 1
    with factory() as session:
        assert session.scalar(select(Character).where(Character.name == "Sunny")) is not None
        assert session.scalar(select(EntityScan)) is not None
