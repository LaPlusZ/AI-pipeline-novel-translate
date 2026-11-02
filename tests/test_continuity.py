from copy import deepcopy
from dataclasses import replace
from sqlalchemy import select
from test_pipeline import setup, FakeCloud
from novel_translator.db.models import ChapterSummary, Chunk
from novel_translator.pipeline.orchestrator import import_book, translate_book
from novel_translator.schemas import SummaryResponse


def test_cloud_only_continuity_and_summary_failure_retains_translations(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\nSunny paused.\n\nChapter 2\n\nHe spoke.", encoding="utf-8")
    book = import_book(factory, path, settings)
    class Cloud(FakeCloud):
        def __init__(self):
            super().__init__(); self.contexts = []; self.summaries = []
        def translate(self, context):
            self.contexts.append(deepcopy(context))
            return super().translate(context)
        def summarize(self, text):
            self.summaries.append(text)
            if "spoke" in text:
                raise ValueError("invalid summary")
            return SummaryResponse(summary="Sunny paused.")
    cloud = Cloud()
    translate_book(factory, book, 1, 2, replace(settings, context_tokens=5000), cloud, None)
    assert cloud.contexts[0].get("previous_translations") == []
    assert cloud.contexts[-1]["previous_summary"] == "Sunny paused."
    assert cloud.contexts[-1]["previous_translations"][0]["thai"] == "ไทย Sunny paused."
    assert "spoke" not in str(cloud.contexts[0].get("previous_translations"))
    with factory() as session:
        assert all(c.status == "completed" for c in session.scalars(select(Chunk)))
        assert len(list(session.scalars(select(ChapterSummary)))) == 1
    cloud.summaries.clear()
    translate_book(factory, book, 1, 2, replace(settings, continuity_summaries=False), cloud, None)
    assert not cloud.summaries
