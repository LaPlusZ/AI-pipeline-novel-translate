"""Evidence-grounded quality suggestions; never writes translations."""
from sqlalchemy import select
from novel_translator.db.models import Chapter, Paragraph, TranslationRow
from novel_translator.memory.context import build_context
from novel_translator.pipeline.revision import RevisionProviderError, record_review_usage
from novel_translator.memory.glossary import resolve_glossary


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
        if any(row.text != expected[p.id] for p, row in rows):
            raise RuntimeError("Translation changed elsewhere; reload this chapter")
        if sum(len(p.text) + len(row.text) for p, row in rows) > 40000:
            raise ValueError("This batch exceeds the 40,000 character check limit")
        targets = [(p.stable_id, p.text) for p, _ in rows]
        neighbors = list(session.scalars(select(Paragraph).where(Paragraph.chapter_id == rows[0][0].chapter_id,
            Paragraph.number.between(rows[0][0].number - 2, rows[-1][0].number + 2)).order_by(Paragraph.number)))
        context = build_context(session, book_id, number, targets,
            [(p.stable_id, p.text) for p in neighbors if p.number < rows[0][0].number],
            [(p.stable_id, p.text) for p in neighbors if p.number > rows[-1][0].number], budget)
        context["drafts"] = {p.stable_id: row.text for p, row in rows}
        by_id = {p.stable_id: (p, row) for p, row in rows}
    try:
        client = client_factory()
    except Exception as exc:
        raise RevisionProviderError("Provider configuration failed") from exc
    sense_usage = [0, 0]
    def record_senses(inputs, outputs):
        record_review_usage(factory, book_id, client, (inputs, outputs))
        sense_usage[0] += inputs
        sense_usage[1] += outputs
    try:
        context = resolve_glossary(client, context, record_senses, max_attempts=2)
    except Exception as exc:
        raise RevisionProviderError("Glossary resolution provider failed") from exc
    try:
        try:
            report = client.review(context)
        except Exception as exc:
            raise RevisionProviderError("Quality provider failed") from exc
        findings = []
        for finding in report.findings:
            pair = by_id.get(finding.paragraph_id)
            if pair is None or finding.source_quote not in pair[0].text or (
                finding.translation_quote not in pair[1].text or
                not finding.translation_quote and finding.category != "omission"):
                raise ValueError("Model returned a finding without matching paragraph evidence")
            findings.append({**finding.model_dump(), "id": pair[0].id,
                "kind": "style" if finding.category == "fluency" else "accuracy"})
    finally:
        inputs, outputs = client.usage
        record_review_usage(factory, book_id, client)
    return {"findings": findings, "model": client.model, "input_tokens": inputs + sense_usage[0],
            "output_tokens": outputs + sense_usage[1]}
