import json
import re
from sqlalchemy import select
from sqlalchemy.orm import Session
from novel_translator.db.models import ChapterSummary, Character, Glossary
from novel_translator.memory.style import get_style


def build_context(session: Session, book_id: int, chapter_number: int, targets: list[tuple[str, str]],
                  before: list[tuple[str, str]], after: list[tuple[str, str]], budget: int) -> dict:
    source = " ".join(text for _, text in targets).casefold()
    glossary = [(g.term, g.thai) for g in session.scalars(select(Glossary).where(Glossary.book_id == book_id, Glossary.approved.is_(True), Glossary.source_chapter <= chapter_number).order_by(Glossary.term)) if g.term.casefold() in source]
    source_text = " ".join(text for _, text in targets)
    def mentioned(name: str) -> bool:
        return bool(re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", source_text))
    characters = [dict(name=c.name, thai_name=c.thai_name, aliases=json.loads(c.aliases), speech_notes=c.speech_notes) for c in session.scalars(select(Character).where(Character.book_id == book_id, Character.approved.is_(True), Character.source_chapter <= chapter_number).order_by(Character.name)) if mentioned(c.name) or any(mentioned(a) for a in json.loads(c.aliases))]
    mandatory_glossary = glossary
    glossary = list(dict.fromkeys([*glossary, *((c["name"], c["thai_name"]) for c in characters if c["thai_name"])]))
    summaries = list(session.scalars(select(ChapterSummary).where(ChapterSummary.book_id == book_id, ChapterSummary.chapter_number < chapter_number).order_by(ChapterSummary.chapter_number.desc()).limit(4)))
    context = dict(glossary=glossary, mandatory_glossary=mandatory_glossary, characters=characters, previous_summary=summaries[0].summary if summaries and summaries[0].chapter_number == chapter_number - 1 else "", rolling_summary=" ".join(s.summary for s in reversed(summaries)), reference_before=before, reference_after=after, targets=targets)
    style = get_style(session, book_id)
    if style["guide"] or style["examples"]:
        context["style"] = style
    # Trim reference material first; targets and approved style are never truncated.
    while len(json.dumps(context, ensure_ascii=False)) // 4 > budget and (context["reference_before"] or context["reference_after"] or context["rolling_summary"]):
        if context["reference_after"]:
            context["reference_after"].pop()
        elif context["reference_before"]:
            context["reference_before"].pop(0)
        else:
            context["rolling_summary"] = context["rolling_summary"][:len(context["rolling_summary"]) // 2]
    return context

