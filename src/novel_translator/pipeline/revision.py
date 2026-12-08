"""Generate a validated paragraph suggestion without replacing saved prose."""
from sqlalchemy import select
from novel_translator.db.models import Chapter, LLMUsage, Paragraph, TranslationRow
from novel_translator.memory.context import build_context
from novel_translator.memory.names import normalize_names
from novel_translator.db.models import Character
from novel_translator.memory.glossary import resolve_glossary
from novel_translator.pipeline.validator import validate


class RevisionProviderError(Exception):
    pass


def record_review_usage(factory, book_id, client, usage=None):
    inputs, outputs = client.usage if usage is None else usage
    with factory.begin() as session:
        session.add(LLMUsage(book_id=book_id, chunk_id=None, provider="cloud", model=client.model,
                             input_tokens=inputs, output_tokens=outputs))


def suggest_revision(factory, book_id, number, paragraph_id, data, client_factory, budget=1600):
    if not isinstance(data, dict) or data.get("mode") not in ("polish", "dialogue", "retranslate"):
        raise ValueError("Choose a revision mode")
    for key, limit in (("expected", 50000), ("draft", 50000), ("instruction", 2000)):
        if not isinstance(data.get(key), str) or len(data[key]) > limit or "\x00" in data[key]:
            raise ValueError("Invalid revision text or instruction")
    if not data["draft"].strip():
        raise ValueError("Translation must not be empty")
    with factory() as session:
        result = session.execute(select(Paragraph, TranslationRow).join(Chapter)
            .join(TranslationRow, TranslationRow.paragraph_id == Paragraph.id).where(
                Chapter.book_id == book_id, Chapter.number == number, Paragraph.id == paragraph_id)).first()
        if result is None:
            raise LookupError("Translated paragraph not found")
        paragraph, row = result
        if row.text != data["expected"]:
            raise RuntimeError("Translation changed elsewhere; reload this chapter")
        targets = [(paragraph.stable_id, paragraph.text)]
        neighbors = list(session.scalars(select(Paragraph).where(Paragraph.chapter_id == paragraph.chapter_id,
            Paragraph.number.between(paragraph.number - 2, paragraph.number + 2)).order_by(Paragraph.number)))
        context = build_context(session, book_id, number, targets,
            [(p.stable_id, p.text) for p in neighbors if p.number < paragraph.number],
            [(p.stable_id, p.text) for p in neighbors if p.number > paragraph.number], budget)
        context["revision"] = {"mode": data["mode"], "draft": data["draft"], "instruction": data["instruction"]}
        characters = list(session.scalars(select(Character).where(Character.book_id == book_id,
            Character.approved.is_(True), Character.source_chapter <= number)))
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
            response = client.translate(context)
        except Exception as exc:
            raise RevisionProviderError("Provider request failed") from exc
        validate(response, targets, context["mandatory_glossary"], context.get("paragraph_glossary"))
        text = normalize_names(response.paragraphs[0].text, characters)
        if not text.strip() or len(text) > 50000 or "\x00" in text:
            raise ValueError("Invalid suggestion")
    finally:
        inputs, outputs = client.usage
        record_review_usage(factory, book_id, client)
    return {"text": text, "model": client.model, "input_tokens": inputs + sense_usage[0],
            "output_tokens": outputs + sense_usage[1]}
