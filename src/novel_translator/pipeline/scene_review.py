"""Read a whole Thai scene, then verify and propose edits only for flagged spans."""
import json
import logging
import re
from sqlalchemy import select

from novel_translator.db.models import Chapter, Character, Paragraph, TranslationRow
from novel_translator.ingestion.chunker import is_scene_break, split_scenes
from novel_translator.memory.context import build_context
from novel_translator.memory.names import normalize_names
from novel_translator.memory.style import get_style
from novel_translator.memory.voice import read_voice
from novel_translator.pipeline.quality import quote_matches
from novel_translator.pipeline.review_common import (
    RevisionProviderError,
    assert_char_budget,
    check_optimistic_match,
    make_review_client,
    record_review_usage,
    resolve_review_glossary,
)
from novel_translator.pipeline.validator import validate
from novel_translator.schemas import Translation, TranslationResponse

log = logging.getLogger(__name__)


def scene_groups(paragraphs):
    by_id = {p.stable_id: p for p in paragraphs}
    return [[by_id[pid] for pid, _ in group] for group in
            split_scenes([(p.stable_id, p.text) for p in paragraphs])
            if not is_scene_break(group[0][1])]


def check_scene(factory, book_id, number, data, client_factory, budget=1600):
    if not isinstance(data, dict) or type(data.get("scene")) is not int:
        raise ValueError("Choose a scene")
    items = data.get("paragraphs")
    if (not isinstance(items, list) or not 1 <= len(items) <= 100 or
            any(not isinstance(item, dict) or type(item.get("id")) is not int or
                not isinstance(item.get("expected"), str) for item in items)):
        raise ValueError("A scene needs 1–100 saved translated paragraphs")
    expected = {item["id"]: item["expected"] for item in items}
    if len(expected) != len(items):
        raise ValueError("Duplicate paragraph IDs")
    with factory() as session:
        rows = session.execute(select(Paragraph, TranslationRow).join(Chapter)
            .outerjoin(TranslationRow, TranslationRow.paragraph_id == Paragraph.id).where(
                Chapter.book_id == book_id, Chapter.number == number).order_by(Paragraph.number)).all()
        group = next((group for group in scene_groups([p for p, _ in rows]) if group[0].id == data["scene"]), None)
        if group is None:
            raise LookupError("Scene not found")
        if {p.id for p in group} != set(expected):
            raise ValueError("Submit the entire scene in one request")
        translations = {p.stable_id: row.text for p, row in rows if row is not None and p.id in expected}
        if len(translations) != len(group):
            raise ValueError("Translate every paragraph in this scene before review")
        check_optimistic_match({p.id: translations[p.stable_id] for p in group}, expected)
        assert_char_budget(
            (text for p in group for text in (p.text, translations[p.stable_id])),
            message="The complete scene exceeds the 40,000 character review limit",
        )
        chapter_id = group[0].chapter_id
        characters = list(session.scalars(select(Character).where(Character.book_id == book_id,
            Character.approved.is_(True), Character.source_chapter <= number).order_by(Character.name)))
        source_text = " ".join(p.text for p in group)

        def mentioned(name: str) -> bool:
            return bool(name and re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", source_text))

        scene_characters = []
        for character in characters:
            aliases = json.loads(character.aliases)
            if mentioned(character.name) or any(mentioned(alias) for alias in aliases):
                voice, rules = read_voice(character.speech_notes)
                voice_rules = [rule for rule in rules if rule["start"] <= number and
                               (rule["end"] is None or number <= rule["end"])]
                scene_characters.append({
                    "name": character.name,
                    "thai_name": character.thai_name,
                    "aliases": aliases,
                    "speech_notes": voice,
                    "voice_rules": voice_rules,
                })
        style = get_style(session, book_id)
        thai_context = {"drafts": [{"paragraph_id": p.stable_id, "text": translations[p.stable_id]} for p in group],
            "style": {"guide": style.get("guide", ""),
                      "examples": [example["thai"] for example in style.get("examples", [])]},
            "characters": scene_characters}
    client = make_review_client(client_factory)
    usage = [0, 0]

    def record_stage(stage: str):
        def _record(inputs: int, outputs: int) -> None:
            record_review_usage(factory, book_id, client.model, (inputs, outputs), chapter_id=chapter_id, stage=stage)
            usage[0] += inputs
            usage[1] += outputs
        return _record

    def request(method, payload, stage):
        try:
            return getattr(client, method)(payload)
        except Exception as exc:
            raise RevisionProviderError("Scene review provider failed") from exc
        finally:
            inputs, outputs = getattr(client, "usage", (0, 0))
            record_stage(stage)(inputs, outputs)

    report = request("review_scene", thai_context, "scene_review")
    by_id = {p.stable_id: p for p in group}
    valid_findings = []
    for finding in report.findings:
        evidence_ok = True
        for evidence in [finding, *finding.related]:
            if (evidence.paragraph_id not in by_id or not evidence.translation_quote.strip()
                    or not quote_matches(evidence.translation_quote, translations[evidence.paragraph_id])):
                log.warning("Dropping ungrounded scene finding for %s", finding.paragraph_id)
                evidence_ok = False
                break
        if evidence_ok:
            valid_findings.append(finding)
    flagged = {finding.paragraph_id for finding in valid_findings}
    suggestions = []
    dismissed = []
    if flagged:
        targets = [(p.stable_id, p.text) for p in group if p.stable_id in flagged]
        flagged_indices = [index for index, p in enumerate(group) if p.stable_id in flagged]
        first_idx, last_idx = flagged_indices[0], flagged_indices[-1]
        ref_before = [(p.stable_id, p.text) for p in group[max(0, first_idx - 2):first_idx]
                      if p.stable_id not in flagged]
        ref_after = [(p.stable_id, p.text) for p in group[last_idx + 1:last_idx + 3]
                     if p.stable_id not in flagged]
        with factory() as session:
            context = build_context(session, book_id, number, targets, ref_before, ref_after, budget)
        context.pop("approved_messages", None)
        merged_chars = {c["name"]: c for c in context["characters"]}
        for ch in scene_characters:
            merged_chars.setdefault(ch["name"], ch)
        context["characters"] = list(merged_chars.values())
        context["drafts"] = {pid: translations[pid] for pid, _ in targets}
        context["scene_findings"] = [finding.model_dump() for finding in valid_findings]
        neighbor_ids = {evidence.paragraph_id for finding in valid_findings for evidence in finding.related}
        for index, paragraph in enumerate(group):
            if paragraph.stable_id in flagged:
                neighbor_ids.update(p.stable_id for p in group[max(0, index - 2):index + 3])
        context["scene_reference"] = [{"paragraph_id": p.stable_id, "source": p.text,
            "thai": translations[p.stable_id]} for p in group if p.stable_id in neighbor_ids - flagged]
        context = resolve_review_glossary(client, context, record_stage("scene_glossary"), max_attempts=2)
        result = request("verify_scene", context, "scene_verify")
        seen = set()
        for decision in result.decisions:
            pid = decision.paragraph_id
            if pid not in flagged or pid in seen:
                log.warning("Dropping invalid or duplicate scene edit decision for %s", pid)
                continue
            seen.add(pid)
            if not decision.accepted:
                dismissed.append({"id": by_id[pid].id, "reason": decision.reason})
                continue
            text = normalize_names(decision.text.strip(), characters)
            if not text or len(text) > 50000 or "\x00" in text:
                log.warning("Dropping invalid scene suggestion for %s", pid)
                continue
            try:
                validate(TranslationResponse(paragraphs=[Translation(paragraph_id=pid, text=text)]),
                    [(pid, by_id[pid].text)], context["mandatory_glossary"], context.get("paragraph_glossary"))
            except ValueError as exc:
                log.warning("Dropping scene suggestion for %s failing validation: %s", pid, exc)
                continue
            if text == translations[pid]:
                dismissed.append({"id": by_id[pid].id, "reason": decision.reason})
                continue
            suggestions.append({"id": by_id[pid].id, "expected": translations[pid], "text": text,
                "reason": decision.reason, "findings": [finding.model_dump() for finding in valid_findings
                                                        if finding.paragraph_id == pid]})
        if seen != flagged:
            log.warning("Missing scene edit decisions for: %s", sorted(flagged - seen))
    with factory() as session:
        current = dict(session.execute(select(Paragraph.id, TranslationRow.text).join(TranslationRow,
            TranslationRow.paragraph_id == Paragraph.id).where(Paragraph.id.in_(expected))).all())
        check_optimistic_match(current, expected, "Scene changed during review; reload before trying again")
    return {"suggestions": suggestions, "dismissed": dismissed, "checked": len(group),
            "model": client.model, "input_tokens": usage[0], "output_tokens": usage[1]}
