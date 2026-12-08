import json
from dataclasses import replace

from sqlalchemy import event, select

from test_pipeline import setup
from novel_translator.db.models import Chapter, ChapterSummary, Chunk, Paragraph, TranslationRow
from novel_translator.ingestion.chunker import estimate_tokens
from novel_translator.memory.context import build_context
from novel_translator.pipeline.orchestrator import import_book


def test_estimate_tokens_weights_thai_and_non_thai():
    assert estimate_tokens("") == 0
    assert estimate_tokens("a") == 1
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2
    assert estimate_tokens("a" * 40) == 10

    thai = "ก" * 40
    assert estimate_tokens(thai) == 40
    assert estimate_tokens("ก") == 1

    mixed = "ก" * 20 + "a" * 8
    assert estimate_tokens(mixed) == 22


def test_context_budget_uses_thai_aware_token_estimation(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\nFirst line.\n\nSecond line.", encoding="utf-8")
    book_id = import_book(factory, path, settings)
    thai_translation = "ข้อความภาษาไทยสำหรับทดสอบงบประมาณโทเค็น" * 10  # ~400 Thai chars -> ~400 tokens vs ~100 naive
    with factory.begin() as session:
        paras = list(session.scalars(select(Paragraph).order_by(Paragraph.number)))
        chunk = session.scalar(select(Chunk))
        session.add(TranslationRow(paragraph_id=paras[0].id, chunk_id=chunk.id, text=thai_translation))
        p2_id, p2_text = paras[1].stable_id, paras[1].text

    with factory() as session:
        untrimmed = build_context(
            session, book_id, 1, [(p2_id, p2_text)],
            [("ref-b1", "Context before one.")],
            [("ref-a1", "Context after one.")],
            budget=5000,
        )
        naive_tokens = len(json.dumps(untrimmed, ensure_ascii=False)) // 4
        thai_tokens = estimate_tokens(json.dumps(untrimmed, ensure_ascii=False))
        assert thai_tokens > naive_tokens + 200

        # Pick a budget strictly above naive_tokens but well below thai_tokens.
        budget = naive_tokens + 40
        trimmed = build_context(
            session, book_id, 1, [(p2_id, p2_text)],
            [("ref-b1", "Context before one.")],
            [("ref-a1", "Context after one.")],
            budget=budget,
        )
        assert trimmed["reference_after"] == []
        assert trimmed["reference_before"] == []
        assert trimmed["previous_translations"] == []
        assert trimmed["targets"] == [(p2_id, p2_text)]
        assert estimate_tokens(json.dumps(trimmed, ensure_ascii=False)) <= budget


def test_rolling_summary_trims_oldest_chapters_first_and_preserves_recent(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "book.txt"
    path.write_text(
        "\n\n".join(f"Chapter {i}\n\nLine {i}." for i in range(1, 6)),
        encoding="utf-8",
    )
    book_id = import_book(factory, path, settings)
    summaries = {
        1: "CH1_OLDEST " + ("alpha " * 30).strip(),
        2: "CH2_SECOND " + ("bravo " * 30).strip(),
        3: "CH3_THIRD " + ("charlie " * 30).strip(),
        4: "CH4_LATEST " + ("delta " * 30).strip(),
    }
    with factory.begin() as session:
        chapters = list(session.scalars(select(Chapter).where(Chapter.book_id == book_id).order_by(Chapter.number)))
        for ch in chapters[:4]:
            session.add(ChapterSummary(
                chapter_id=ch.id, book_id=book_id, chapter_number=ch.number, summary=summaries[ch.number],
            ))
        ch5_para = session.scalar(select(Paragraph).where(Paragraph.chapter_id == chapters[4].id))
        target = [(ch5_para.stable_id, ch5_para.text)]

    with factory() as session:
        full = build_context(session, book_id, 5, target, [], [], budget=10000)
        assert full["previous_summary"] == summaries[4]
        assert full["rolling_summary"] == " ".join([summaries[1], summaries[2], summaries[3], summaries[4]])

        # Budget large enough for CH3 + CH4 in rolling_summary (plus previous_summary CH4), but not CH1/CH2.
        expected_two = dict(full, rolling_summary=" ".join([summaries[3], summaries[4]]))
        budget_for_two = estimate_tokens(json.dumps(expected_two, ensure_ascii=False)) + 2
        ctx_two = build_context(session, book_id, 5, target, [], [], budget=budget_for_two)
        assert ctx_two["rolling_summary"] == " ".join([summaries[3], summaries[4]])
        assert ctx_two["previous_summary"] == summaries[4]
        assert "CH1_OLDEST" not in ctx_two["rolling_summary"]
        assert "CH2_SECOND" not in ctx_two["rolling_summary"]

        # Tighter budget keeps only CH4 (N-1) intact in rolling_summary and previous_summary.
        expected_one = dict(full, rolling_summary=summaries[4])
        budget_for_one = estimate_tokens(json.dumps(expected_one, ensure_ascii=False)) + 2
        ctx_one = build_context(session, book_id, 5, target, [], [], budget=budget_for_one)
        assert ctx_one["rolling_summary"] == summaries[4]
        assert ctx_one["previous_summary"] == summaries[4]

        # Even tighter budget clears rolling_summary completely before touching previous_summary (N-1).
        expected_prev_only = dict(full, rolling_summary="")
        budget_prev_only = estimate_tokens(json.dumps(expected_prev_only, ensure_ascii=False)) + 2
        ctx_prev = build_context(session, book_id, 5, target, [], [], budget=budget_prev_only)
        assert ctx_prev["rolling_summary"] == ""
        assert ctx_prev["previous_summary"] == summaries[4]


def test_scene_break_boundary_uses_targeted_sql_query_and_isolates_scenes(tmp_path):
    settings, factory = setup(tmp_path)
    settings = replace(settings, target_tokens=5000, max_tokens=6000)
    lines = ["Chapter 1"]
    for i in range(1, 31):
        lines.append(f"Early well-known prose paragraph {i} with - dashes and *stars*.")
    lines.append("* * *")
    for i in range(1, 21):
        lines.append(f"Middle scene paragraph {i} -- not a divider.")
    lines.append("---")
    lines.append("After final break one.")
    lines.append("*-*")  # Not a valid scene break (mixed markers); must be skipped
    lines.append("After final break two.")
    lines.append("Target paragraph.")
    path = tmp_path / "long_chapter.txt"
    path.write_text("\n\n".join(lines), encoding="utf-8")
    book_id = import_book(factory, path, settings)

    with factory.begin() as session:
        paras = list(session.scalars(select(Paragraph).order_by(Paragraph.number)))
        chunk = session.scalar(select(Chunk))
        for p in paras[:-1]:
            session.add(TranslationRow(paragraph_id=p.id, chunk_id=chunk.id, text=f"แปล {p.number}"))
        target = [(paras[-1].stable_id, paras[-1].text)]

    executed_sql: list[str] = []
    scene_query_params: list[tuple] = []

    def track_sql(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement)
        if "FROM paragraphs" in statement and "paragraphs.number <" in statement and "translations" not in statement:
            scene_query_params.append((statement, parameters))

    engine = factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", track_sql)
    try:
        with factory() as session:
            context = build_context(session, book_id, 1, target, [], [], budget=5000)
            assert [item["source"] for item in context["previous_translations"]] == [
                "*-*",
                "After final break two.",
            ]
    finally:
        event.remove(engine, "before_cursor_execute", track_sql)

    assert len(scene_query_params) == 1
    sql, params = scene_query_params[0]
    assert "trim(" in sql.lower()
    assert "order by paragraphs.number desc" in sql.lower()
    # Execute the exact generated SQL to prove SQLite filters out the 50+ prose paragraphs.
    with engine.connect() as conn:
        candidate_rows = conn.exec_driver_sql(sql, params).fetchall()
    assert [text for _, text in candidate_rows] == ["*-*", "---", "* * *"]

    # Also verify a paragraph right after a scene break gets no previous_translations across the break.
    with factory() as session:
        paras = list(session.scalars(select(Paragraph).order_by(Paragraph.number)))
        first_after_break = next(p for p in paras if p.text == "After final break one.")
        ctx_first = build_context(session, book_id, 1, [(first_after_break.stable_id, first_after_break.text)], [], [], 5000)
        assert ctx_first["previous_translations"] == []

    # And when no scene break exists earlier in the chapter, previous_translations is still populated.
    with factory() as session:
        paras = list(session.scalars(select(Paragraph).order_by(Paragraph.number)))
        early_target = paras[5]
        ctx_early = build_context(session, book_id, 1, [(early_target.stable_id, early_target.text)], [], [], 5000)
        assert [item["source"] for item in ctx_early["previous_translations"]] == [paras[3].text, paras[4].text]
