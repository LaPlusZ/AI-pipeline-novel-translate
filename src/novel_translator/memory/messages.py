"""Exact, human-approved translations for bracketed system messages."""
from collections import Counter

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from novel_translator.db.models import ApprovedMessage, Book, Chapter, Glossary, GlossaryRule, Paragraph, TranslationRow
from novel_translator.pipeline.validator import validate
from novel_translator.schemas import Translation, TranslationResponse


def is_system_message(text):
    text = text.strip()
    return len(text) > 2 and text.startswith("[") and text.endswith("]")


def list_messages(session, book_id):
    if session.get(Book, book_id) is None:
        raise LookupError("Book not found")
    groups = {}
    rows = session.execute(select(Paragraph.text, TranslationRow.text).join(Chapter)
        .outerjoin(TranslationRow, TranslationRow.paragraph_id == Paragraph.id).where(
            Chapter.book_id == book_id, Paragraph.text.like("[%]")).order_by(Chapter.number, Paragraph.number))
    for source, thai in rows:
        if not is_system_message(source):
            continue
        group = groups.setdefault(source.strip(), {"count": 0, "variants": Counter()})
        group["count"] += 1
        if thai:
            group["variants"][thai] += 1
    saved = {row.source: row for row in session.scalars(select(ApprovedMessage).where(
        ApprovedMessage.book_id == book_id))}
    result = []
    for source, group in sorted(groups.items(), key=lambda pair: (-pair[1]["count"], pair[0])):
        row = saved.get(source)
        if group["count"] < 2 and row is None:
            continue
        result.append({"source": source, "count": group["count"],
            "variants": [{"thai": thai, "count": count} for thai, count in group["variants"].most_common()],
            "thai": row.thai if row else "", "approved": row.approved if row else False,
            "version": row.version if row else 0})
    return result


def save_message(factory, book_id, data):
    if not isinstance(data, dict):
        raise ValueError("Invalid approved message")
    source, thai = data.get("source"), data.get("thai")
    approved, version = data.get("approved"), data.get("version")
    if (not isinstance(source, str) or not is_system_message(source) or len(source) > 10000
            or not isinstance(thai, str) or not thai.strip() or len(thai) > 10000
            or "\x00" in source + thai or type(approved) is not bool
            or type(version) is not int or version < 0):
        raise ValueError("Choose a bracketed source and Thai text, at most 10,000 characters each")
    source, thai = source.strip(), thai.strip()
    try:
        with factory.begin() as session:
            if session.get(Book, book_id) is None:
                raise LookupError("Book not found")
            observed = session.scalar(select(Chapter.number).join(Paragraph).where(
                Chapter.book_id == book_id, Paragraph.text == source).order_by(Chapter.number))
            if observed is None:
                raise LookupError("System message not found in this book")
            if approved:
                terms = session.scalars(select(Glossary).outerjoin(GlossaryRule,
                    GlossaryRule.glossary_id == Glossary.id).where(Glossary.book_id == book_id,
                    Glossary.approved.is_(True), Glossary.source_chapter <= observed,
                    GlossaryRule.glossary_id.is_(None)))
                validate(TranslationResponse(paragraphs=[Translation(paragraph_id="message", text=thai)]),
                    [("message", source)], [(g.term, g.thai) for g in terms])
            values = dict(thai=thai, approved=approved, version=version + 1)
            if version == 0:
                session.add(ApprovedMessage(book_id=book_id, source=source, **values))
                session.flush()
            elif session.execute(update(ApprovedMessage).where(ApprovedMessage.book_id == book_id,
                    ApprovedMessage.source == source, ApprovedMessage.version == version).values(**values)).rowcount != 1:
                raise RuntimeError("Approved message changed elsewhere; reload before saving")
    except IntegrityError as exc:
        raise RuntimeError("Approved message changed elsewhere; reload before saving") from exc
    return {"source": source, **values}
