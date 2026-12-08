"""Evidence-grounded quality suggestions; never writes translations."""
import logging
import re
from sqlalchemy import select
from novel_translator.db.models import Chapter, Paragraph, TranslationRow
from novel_translator.memory.context import build_context
from novel_translator.pipeline.review_common import (
    RevisionProviderError,
    assert_char_budget,
    check_optimistic_match,
    make_review_client,
    record_review_usage,
    resolve_review_glossary,
)

log = logging.getLogger(__name__)
_QUOTE_TRANSLATION = str.maketrans({
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
})


def normalize_quote(text: str) -> str:
    return re.sub(r"\s+", " ", text.translate(_QUOTE_TRANSLATION)).strip()


def quote_matches(quote: str, text: str) -> bool:
    if quote in text:
        return True
    normalized = normalize_quote(quote)
    return bool(normalized) and normalized in normalize_quote(text)


def check_quality(factory, book_id, number, data, client_factory, budget=1600):
    items = data.get("paragraphs") if isinstance(data, dict) else None
    if not isinstance(items, list) or not 1 <= len(items) <= 5:
        raise ValueError("Choose 1–5 translated paragraphs per check")
    if any(not isinstance(item, dict) or type(item.get("id")) is not int or
           not isinstance(item.get("expected"), str) for item in items):
        raise ValueError("Paragraph IDs and expected text are required")
    expected = {item["id"]: item["expected"] for item in items}
    if len(expected) != len(items):
        raise ValueError("Duplicate paragraph IDs")
    with factory() as session:
        rows = session.execute(select(Paragraph, TranslationRow).join(Chapter)
            .join(TranslationRow, TranslationRow.paragraph_id == Paragraph.id).where(Chapter.book_id == book_id,
                Chapter.number == number, Paragraph.id.in_(expected)).order_by(Paragraph.number)).all()
        if len(rows) != len(items):
            raise LookupError("Translated paragraphs not found")
        check_optimistic_match({p.id: row.text for p, row in rows}, expected)
        assert_char_budget(
            (text for p, row in rows for text in (p.text, row.text)),
            message="This batch exceeds the 40,000 character check limit",
        )
        chapter_id = rows[0][0].chapter_id
        targets = [(p.stable_id, p.text) for p, _ in rows]
        neighbors = list(session.scalars(select(Paragraph).where(Paragraph.chapter_id == chapter_id,
            Paragraph.number.between(rows[0][0].number - 2, rows[-1][0].number + 2)).order_by(Paragraph.number)))
        context = build_context(session, book_id, number, targets,
            [(p.stable_id, p.text) for p in neighbors if p.number < rows[0][0].number],
            [(p.stable_id, p.text) for p in neighbors if p.number > rows[-1][0].number], budget)
        context["drafts"] = {p.stable_id: row.text for p, row in rows}
        by_id = {p.stable_id: (p, row) for p, row in rows}
    client = make_review_client(client_factory)
    usage = [0, 0]

    def record_stage(stage: str):
        def _record(inputs: int, outputs: int) -> None:
            record_review_usage(factory, book_id, client.model, (inputs, outputs), chapter_id=chapter_id, stage=stage)
            usage[0] += inputs
            usage[1] += outputs
        return _record

    context = resolve_review_glossary(client, context, record_stage("quality_glossary"), max_attempts=2)
    try:
        report = client.review(context)
    except Exception as exc:
        raise RevisionProviderError("Quality provider failed") from exc
    finally:
        inputs, outputs = getattr(client, "usage", (0, 0))
        record_stage("quality")(inputs, outputs)
    findings = []
    for finding in report.findings:
        pair = by_id.get(finding.paragraph_id)
        if pair is None or not quote_matches(finding.source_quote, pair[0].text):
            log.warning("Dropping ungrounded quality finding for %s", finding.paragraph_id)
            continue
        has_trans_quote = bool(finding.translation_quote.strip())
        if has_trans_quote:
            trans_ok = quote_matches(finding.translation_quote, pair[1].text)
        else:
            trans_ok = finding.category == "omission"
        if not trans_ok:
            log.warning("Dropping quality finding with unmatched Thai quote for %s", finding.paragraph_id)
            continue
        findings.append({**finding.model_dump(), "id": pair[0].id,
            "kind": "style" if finding.category == "fluency" else "accuracy"})
    return {"findings": findings, "model": client.model, "input_tokens": usage[0],
            "output_tokens": usage[1]}
