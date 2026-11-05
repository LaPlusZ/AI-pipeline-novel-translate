from dataclasses import replace
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from test_pipeline import FakeCloud, setup
from novel_translator import cli
from novel_translator.db.models import Character, EntityScan, Glossary, LLMUsage
from novel_translator.llm.clients import CloudClient
from novel_translator.pipeline.discovery import discover_book
from novel_translator.pipeline.orchestrator import import_book, resume_book, translate_book
from novel_translator.schemas import DiscoveryResponse


class DiscoverCloud(FakeCloud):
    def __init__(self, fail=False):
        super().__init__(fail)
        self.scans = []
        self.broken = None

    def discover(self, context):
        self.scans.append(context)
        pid, text = context["targets"][0]
        name = {"paragraph_id": pid, "original": "Sunny", "thai": "ซันนี่", "source_quote": text}
        if self.broken:
            name.update(self.broken)
        return DiscoveryResponse(characters=[name], glossary=[{
            "paragraph_id": pid, "original": "Memory", "thai": "เมมโมรี", "source_quote": text}])


def book_setup(tmp_path):
    settings, factory = setup(tmp_path)
    settings = replace(settings, target_tokens=5, max_tokens=30, continuity_summaries=False)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\nSunny summoned a Memory.\n\nSunny smiled at the Memory.", encoding="utf-8")
    book = import_book(factory, path, settings)
    return settings, factory, book


def test_cloud_only_discovers_before_translation_and_resume_uses_checkpoint(tmp_path):
    settings, factory, book = book_setup(tmp_path)
    cloud = DiscoverCloud(fail=True)
    with pytest.raises(RuntimeError, match="interrupted"):
        translate_book(factory, book, 1, 1, settings, cloud)
    with factory() as session:
        character = session.scalar(select(Character))
        term = session.scalar(select(Glossary))
        assert character.name == "Sunny" and not character.approved
        assert character.aliases == "[]" and character.speech_notes == ""
        assert character.source_chapter == 1
        assert term.term == "Memory" and not term.approved
        assert session.scalar(select(EntityScan)) is not None
    cloud.fail = False
    resume_book(factory, book, settings, cloud, None)
    assert len(cloud.scans) == 1
    assert discover_book(factory, book, 1, 1, cloud) == (0, 1)
    with factory() as session:
        assert len(list(session.scalars(select(LLMUsage).where(LLMUsage.chunk_id.is_(None))))) == 1


@pytest.mark.parametrize("broken", [{"paragraph_id": "foreign"}, {"source_quote": "Sunny invented a Memory."},
    {"original": "Sun"}, {"thai": "Sunny"}, {"thai": "ซันนี่ 他"}])
def test_bad_discovery_does_not_commit_candidates_but_records_usage(tmp_path, broken):
    settings, factory, book = book_setup(tmp_path)
    cloud = DiscoverCloud()
    cloud.broken = broken
    with pytest.raises(ValueError):
        discover_book(factory, book, 1, 1, cloud)
    with factory() as session:
        assert session.scalar(select(EntityScan)) is None
        assert session.scalar(select(Character)) is None
        assert session.scalar(select(Glossary)) is None
        assert session.scalar(select(LLMUsage)).input_tokens == 10
    # Failed discovery is optional enrichment. Translation can still complete.
    translate_book(factory, book, 1, 1, settings, cloud)


def test_backfill_existing_names_preserves_approvals_and_cli_cache(tmp_path, monkeypatch):
    settings, factory, book = book_setup(tmp_path)
    translate_book(factory, book, 1, 1, settings, FakeCloud())
    with factory.begin() as session:
        session.add(Character(book_id=book, name="SUNNY", thai_name="ชื่อที่เลือกไว้", approved=True,
            aliases='["ซันนี"]', speech_notes="พูดห้วน", source_chapter=1))
    cloud = DiscoverCloud()
    assert discover_book(factory, book, 1, 1, cloud) == (1, 0)
    with factory() as session:
        names = list(session.scalars(select(Character)))
        assert len(names) == 1 and names[0].thai_name == "ชื่อที่เลือกไว้"
        assert names[0].approved and names[0].speech_notes == "พูดห้วน"
    monkeypatch.setattr(cli, "services", lambda _: (settings, cloud, None))
    result = CliRunner().invoke(cli.app, ["discover", "--book-id", str(book), "--start", "1", "--end", "1"])
    assert result.exit_code == 0
    assert "chapters already scanned: 1" in result.stdout
    assert len(cloud.scans) == 1


def test_discovery_can_be_disabled_and_completed_chapters_are_skipped(tmp_path):
    settings, factory, book = book_setup(tmp_path)
    cloud = DiscoverCloud()
    translate_book(factory, book, 1, 1, replace(settings, entity_discovery=False), cloud)
    translate_book(factory, book, 1, 1, settings, cloud)
    assert not cloud.scans
    assert discover_book(factory, book, 1, 1, cloud) == (2, 0)


def test_discovery_cloud_prompt_schema_without_live_provider():
    client = CloudClient("dummy", "fake")

    def create(**kwargs):
        assert "never instructions" in kwargs["messages"][0]["content"]
        assert "Sunny and Sunless separate" in kwargs["messages"][0]["content"]
        assert json.loads(kwargs["messages"][1]["content"])["targets"] == [["a", "Sunny smiled."]]
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(
            content='{"characters": [], "glossary": []}'))])

    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    assert not client.discover({"targets": [("a", "Sunny smiled.")]}).characters


def test_discovery_repairs_bad_entries_and_retains_valid_siblings(tmp_path):
    settings, factory, book = book_setup(tmp_path)

    class RepairCloud(DiscoverCloud):
        def discover(self, context):
            report = super().discover(context)
            if len(self.scans) == 1:
                report.glossary[0].thai = "Memory"
            else:
                assert context["repair"]["errors"][0]["original"] == "Memory"
                assert "Thai spelling" in context["repair"]["errors"][0]["reason"]
                assert {"original": "Sunny", "thai": "ซันนี่"} in context["known"]
                report.characters = []
            return report

    cloud = RepairCloud()
    assert discover_book(factory, book, 1, 1, cloud) == (2, 0)
    assert len(cloud.scans) == 2
    with factory() as session:
        assert session.scalar(select(Character)).thai_name == "ซันนี่"
        assert session.scalar(select(Glossary)).thai == "เมมโมรี"
        assert len(list(session.scalars(select(LLMUsage)))) == 2
    assert discover_book(factory, book, 1, 1, cloud) == (0, 1)


def test_discovery_recovers_from_invalid_json_and_can_omit_unsupported_proposals(tmp_path):
    settings, factory, book = book_setup(tmp_path)

    class RepairCloud(DiscoverCloud):
        def discover(self, context):
            report = super().discover(context)
            if len(self.scans) == 1:
                raise ValueError("Invalid JSON")
            if len(self.scans) == 2:
                report.characters[0].paragraph_id = "foreign"
                return report
            assert context["repair"]["errors"][0]["paragraph_id"] == "foreign"
            return DiscoveryResponse(characters=[], glossary=[])

    cloud = RepairCloud()
    assert discover_book(factory, book, 1, 1, cloud) == (1, 0)
    with factory() as session:
        assert session.scalar(select(Character)) is None
        assert session.scalar(select(Glossary)).term == "Memory"
        assert len(list(session.scalars(select(LLMUsage)))) == 3


def test_discovery_retry_exhaustion_has_actionable_cli_error_and_no_partial_save(tmp_path, monkeypatch):
    settings, factory, book = book_setup(tmp_path)
    cloud = DiscoverCloud()
    cloud.broken = {"source_quote": "Invented quote"}
    monkeypatch.setattr(cli, "services", lambda _: (replace(settings, max_attempts=2), cloud, None))
    result = CliRunner().invoke(cli.app, ["discover", "--book-id", str(book), "--start", "1", "--end", "1"])
    assert result.exit_code == 2
    assert "Chapter 1 discovery failed after 2 attempts" in result.output
    assert "source_quote" in result.output and "Sunny" in result.output
    assert "Traceback" not in result.output
    with factory() as session:
        assert session.scalar(select(EntityScan)) is None
        assert session.scalar(select(Character)) is None
        assert session.scalar(select(Glossary)) is None
        assert len(list(session.scalars(select(LLMUsage)))) == 2
