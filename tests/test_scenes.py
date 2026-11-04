from copy import deepcopy
from dataclasses import replace
import json

import pytest
from sqlalchemy import select

from test_pipeline import FakeCloud, setup
from novel_translator.db.models import Chunk, Paragraph, TranslationRow
from novel_translator.ingestion.chunker import chunk_paragraphs, is_scene_break
from novel_translator.memory.context import build_context
from novel_translator.pipeline.orchestrator import digest, import_book, resume_book, translate_book


def test_explicit_scene_breaks_precede_token_chunking():
    items = [(str(i), text) for i, text in enumerate(["Before.", "* * *", "After.", "---", "End."])]
    assert chunk_paragraphs(items, 100, 120) == [[item] for item in items]
    assert is_scene_break("  ***  ")
    assert not is_scene_break("He paused — then spoke.")
    assert not is_scene_break("...")


def test_legacy_chunk_scenes_are_atomic_and_context_stays_in_scene(tmp_path):
    settings, factory = setup(tmp_path)
    settings = replace(settings, target_tokens=1000, max_tokens=1200)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\nAlice waited.\n\n* * *\n\nBob arrived.\n\nHe smiled.", encoding="utf-8")
    book = import_book(factory, path, settings)
    # Simulate a chapter imported before scene-aware chunking.
    with factory.begin() as session:
        chunks = list(session.scalars(select(Chunk).order_by(Chunk.number)))
        paras = list(session.scalars(select(Paragraph).order_by(Paragraph.number)))
        first_chunk = chunks[0]
        for extra in chunks[1:]:
            session.delete(extra)
        first_chunk.paragraph_ids = json.dumps([p.stable_id for p in paras])
        first_chunk.source_hash = digest("\n".join(p.text for p in paras))
        chunk_id = first_chunk.id
    with pytest.raises(RuntimeError, match="interrupted"):
        translate_book(factory, book, 1, 1, settings, FakeCloud(fail=True))
    with factory() as session:
        assert list(session.scalars(select(TranslationRow))) == []
        assert session.get(Chunk, chunk_id).status == "failed"

    class Cloud(FakeCloud):
        def __init__(self):
            super().__init__()
            self.contexts = []

        def translate(self, context):
            self.contexts.append(deepcopy(context))
            return super().translate(context)

    cloud = Cloud()
    assert resume_book(factory, book, settings, cloud, None) == (1, 0)
    assert cloud.calls == 2
    assert cloud.contexts[0]["reference_after"] == []
    assert cloud.contexts[1]["reference_before"] == []
    assert not cloud.contexts[1]["previous_translations"]
    with factory() as session:
        assert session.get(TranslationRow, paras[1].id).text == "* * *"
        context = build_context(session, book, 1, [(paras[-1].stable_id, paras[-1].text)],
            [(p.stable_id, p.text) for p in paras[:-1]], [], 5000)
        assert [text for _, text in context["reference_before"]] == ["Bob arrived."]
        assert [p["source"] for p in context["previous_translations"]] == ["Bob arrived."]
    translate_book(factory, book, 1, 1, settings, cloud)
    assert cloud.calls == 2
