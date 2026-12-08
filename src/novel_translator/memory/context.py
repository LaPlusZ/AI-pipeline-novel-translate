import json
import re
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session
from novel_translator.db.models import ApprovedMessage, Chapter, Paragraph, TranslationRow, ChapterSummary, Character, Glossary, GlossaryRule
from novel_translator.memory.style import get_style
from novel_translator.memory.voice import read_voice
from novel_translator.ingestion.chunker import estimate_tokens, is_scene_break
from novel_translator.memory.glossary import contains_term
from novel_translator.memory.messages import is_system_message


_WHITESPACE_TRIM_CHARS = " \t\r\n\v\f\u00a0\u3000"
_SCENE_BREAK_TRIM_CHARS = _WHITESPACE_TRIM_CHARS + "*_-"


def build_context(session: Session, book_id: int, chapter_number: int, targets: list[tuple[str, str]],
                  before: list[tuple[str, str]], after: list[tuple[str, str]], budget: int) -> dict:
    # Reference speakers must not bleed across an explicit scene boundary.
    before = list(before)
    after = list(after)
    last_break = max((index for index, (_, text) in enumerate(before) if is_scene_break(text)), default=-1)
    before = before[last_break + 1:]
    for index, (_, text) in enumerate(after):
        if is_scene_break(text):
            after = after[:index]
            break
    source = " ".join(text for _, text in targets)
    entries = session.execute(select(Glossary, GlossaryRule).outerjoin(GlossaryRule,
        GlossaryRule.glossary_id == Glossary.id).where(Glossary.book_id == book_id,
        Glossary.approved.is_(True), Glossary.source_chapter <= chapter_number).order_by(Glossary.term)).all()
    glossary = [(g.term, g.thai) for g, rule in entries if rule is None and contains_term(source, g.term)]
    conditional = [{"term": g.term, "thai": g.thai, "use_when": rule.use_when, "avoid_when": rule.avoid_when}
                   for g, rule in entries if rule is not None and contains_term(source, g.term)]
    source_text = " ".join(text for _, text in [*before, *targets, *after])
    def mentioned(name: str) -> bool:
        return bool(re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", source_text))
    characters = [dict(name=c.name, thai_name=c.thai_name, aliases=json.loads(c.aliases), speech_notes=c.speech_notes) for c in session.scalars(select(Character).where(Character.book_id == book_id, Character.approved.is_(True), Character.source_chapter <= chapter_number).order_by(Character.name)) if mentioned(c.name) or any(mentioned(a) for a in json.loads(c.aliases))]
    mandatory_glossary = glossary
    for character in characters:
        voice, rules = read_voice(character["speech_notes"])
        character["speech_notes"] = voice
        character["voice_rules"] = [rule for rule in rules if rule["start"] <= chapter_number and
                                    (rule["end"] is None or chapter_number <= rule["end"])]
    glossary = list(dict.fromkeys([*glossary, *((c["name"], c["thai_name"]) for c in characters if c["thai_name"])]))
    scoped = {rule["term"].casefold() for rule in conditional}
    glossary = [(term, thai) for term, thai in glossary if term.casefold() not in scoped]
    summaries = list(session.scalars(select(ChapterSummary).where(ChapterSummary.book_id == book_id, ChapterSummary.chapter_number < chapter_number).order_by(ChapterSummary.chapter_number.desc()).limit(4)))
    rolling_summaries = [s.summary for s in reversed(summaries) if s.summary]
    context = dict(glossary=glossary, mandatory_glossary=mandatory_glossary, characters=characters, previous_summary=summaries[0].summary if summaries and summaries[0].chapter_number == chapter_number - 1 else "", rolling_summary=" ".join(rolling_summaries), reference_before=before, reference_after=after, targets=targets)
    if conditional:
        context["conditional_glossary"] = conditional
    messages = {row.source: row.thai for row in session.scalars(select(ApprovedMessage).where(
        ApprovedMessage.book_id == book_id, ApprovedMessage.approved.is_(True)))}
    reused = {pid: messages[text.strip()] for pid, text in targets
              if is_system_message(text) and text.strip() in messages}
    if reused:
        context["approved_messages"] = reused
    first = session.execute(select(Paragraph.chapter_id, Paragraph.number).where(Paragraph.stable_id == targets[0][0])).first() if targets else None
    if first:
        boundary = 0
        candidates = session.execute(
            select(Paragraph.number, Paragraph.text).where(
                Paragraph.chapter_id == first.chapter_id,
                Paragraph.number < first.number,
                func.trim(Paragraph.text, _SCENE_BREAK_TRIM_CHARS) == "",
                func.length(func.trim(Paragraph.text, _WHITESPACE_TRIM_CHARS)) >= 3,
            ).order_by(Paragraph.number.desc())
        )
        for number, text in candidates:
            if is_scene_break(text):
                boundary = number
                break
        previous = session.execute(select(Paragraph.text, TranslationRow.text).join(Chapter)
            .join(TranslationRow, TranslationRow.paragraph_id == Paragraph.id).where(Chapter.book_id == book_id,
                or_(Chapter.number < chapter_number, and_(Chapter.number == chapter_number,
                    Paragraph.number < first.number)),
                and_(Chapter.number == chapter_number, Paragraph.number > boundary) if boundary else True
            ).order_by(Chapter.number.desc(), Paragraph.number.desc()).limit(2)).all()
        context["previous_translations"] = [{"source": source[-1500:], "thai": thai[-1500:]} for source, thai in reversed(previous)]
    style = get_style(session, book_id)
    if style["guide"] or style["examples"]:
        context["style"] = style
    # Trim reference material first; targets and approved style are never truncated.
    while estimate_tokens(json.dumps(context, ensure_ascii=False)) > budget and (
        context["reference_before"]
        or context["reference_after"]
        or rolling_summaries
        or context.get("previous_translations")
        or context["previous_summary"]
    ):
        if context["reference_after"]:
            context["reference_after"].pop()
        elif context["reference_before"]:
            context["reference_before"].pop(0)
        elif rolling_summaries:
            rolling_summaries.pop(0)
            context["rolling_summary"] = " ".join(rolling_summaries)
        elif context.get("previous_translations"):
            context["previous_translations"].pop(0)
        else:
            context["previous_summary"] = context["previous_summary"][:len(context["previous_summary"]) // 2]
    return context

