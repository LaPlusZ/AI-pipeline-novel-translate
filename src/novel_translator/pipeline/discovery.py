"""Source-grounded, unapproved memory discovery with chapter checkpoints."""
import hashlib
import json
import re

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from novel_translator.db.models import Book, Chapter, Character, EntityScan, Glossary, LLMUsage, Paragraph
from novel_translator.ingestion.chunker import chunk_paragraphs, is_scene_break
from novel_translator.memory.glossary import contains_term


def _entry_error(entry, sources):
    if entry.paragraph_id not in sources:
        return "paragraph_id is not one of the supplied target IDs"
    if not entry.source_quote.strip() or entry.source_quote not in sources[entry.paragraph_id]:
        return "source_quote must be copied exactly from that target paragraph"
    if not entry.original.strip() or entry.original not in entry.source_quote or not contains_term(entry.source_quote, entry.original):
        return "original must occur verbatim as a complete name or term in source_quote"
    if "\x00" in entry.original + entry.thai:
        return "original and thai must not contain NUL characters"
    if not re.search(r"[\u0e00-\u0e7f]", entry.thai):
        return "thai must contain a proposed Thai spelling, not just English"
    if re.search(r"[\u4e00-\u9fff]", entry.thai):
        return "thai must not contain Chinese characters"
    return ""


def _parse_aliases(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [alias.strip() for alias in parsed if isinstance(alias, str) and alias.strip()]


def discover_chapter(factory, chapter, paragraphs, client, max_attempts=3, max_tokens=3000):
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    token_cap = max(3000, max_tokens or 3000)
    items = [(p.stable_id, p.text) for p in paragraphs]
    fingerprint = hashlib.sha256(json.dumps(items, ensure_ascii=False).encode("utf-8")).hexdigest()
    with factory() as session:
        scan = session.get(EntityScan, chapter.id)
        if scan and scan.source_hash == fingerprint and scan.version == "1":
            return 0, True
        known = []
        seen_known = set()
        for c in session.scalars(select(Character).where(Character.book_id == chapter.book_id)):
            for original in [c.name, *_parse_aliases(c.aliases)]:
                key = original.casefold()
                if key and key not in seen_known:
                    seen_known.add(key)
                    known.append({"original": original, "thai": c.thai_name})
        for g in session.scalars(select(Glossary).where(Glossary.book_id == chapter.book_id)):
            key = g.term.casefold()
            if key and key not in seen_known:
                seen_known.add(key)
                known.append({"original": g.term, "thai": g.thai})
    candidates = []
    for group in chunk_paragraphs(items, 2500, token_cap):
        if is_scene_break(group[0][1]):
            continue
        source = "\n\n".join(text for _, text in group)
        context = {"targets": group, "known": [entry for entry in known
            if contains_term(source, entry["original"])][:100]}
        by_id = dict(group)
        accepted = {}
        errors = []
        for attempt in range(max_attempts):
            request = {**context, "known": context["known"] + [
                {"original": original, "thai": thai} for _, original, thai in accepted.values()]}
            if errors:
                request["repair"] = {"errors": errors}
            try:
                try:
                    report = client.discover(request)
                finally:
                    inputs, outputs = getattr(client, "usage", (0, 0))
                    with factory.begin() as session:
                        session.add(LLMUsage(book_id=chapter.book_id, chunk_id=None, provider="cloud", model=client.model,
                            input_tokens=inputs, output_tokens=outputs))
            except ValueError as exc:
                errors = [{"reason": "Return valid discovery JSON with both characters and glossary arrays. " + str(exc)[:1000]}]
            else:
                errors = []
                for kind, entries in (("character", report.characters), ("glossary", report.glossary)):
                    for entry in entries:
                        reason = _entry_error(entry, by_id)
                        if reason:
                            errors.append({"kind": kind, "original": entry.original,
                                "paragraph_id": entry.paragraph_id, "reason": reason})
                        else:
                            key = kind, entry.original.strip().casefold()
                            accepted.setdefault(key, (kind, entry.original.strip(), entry.thai.strip()))
                if not errors:
                    candidates.extend(accepted.values())
                    break
        else:
            details = "; ".join(f"{error.get('original', 'response')} ({error.get('paragraph_id', 'JSON')}): {error['reason']}"
                                for error in errors[:5])
            raise ValueError(f"Chapter {chapter.number} discovery failed after {max_attempts} attempts. {details}")
    added = 0
    try:
        with factory.begin() as session:
            scan = session.get(EntityScan, chapter.id)
            if scan and scan.source_hash == fingerprint and scan.version == "1":
                return 0, True
            characters = set()
            for char in session.scalars(select(Character).where(Character.book_id == chapter.book_id)):
                characters.add(char.name.casefold())
                for alias in _parse_aliases(char.aliases):
                    characters.add(alias.casefold())
            glossary = {term.casefold() for term in session.scalars(select(Glossary.term).where(Glossary.book_id == chapter.book_id))}
            for kind, original, thai in candidates:
                existing = characters if kind == "character" else glossary
                if original.casefold() in existing:
                    continue
                if kind == "character":
                    session.add(Character(book_id=chapter.book_id, name=original, thai_name=thai,
                        approved=False, aliases="[]", speech_notes="", source_chapter=chapter.number))
                else:
                    session.add(Glossary(book_id=chapter.book_id, term=original, thai=thai,
                        approved=False, source_chapter=chapter.number))
                existing.add(original.casefold())
                added += 1
            if scan is None:
                scan = EntityScan(chapter_id=chapter.id)
                session.add(scan)
            scan.source_hash, scan.version = fingerprint, "1"
    except IntegrityError:
        # A competing scan may have committed first. Its candidates remain authoritative.
        with factory() as session:
            scan = session.get(EntityScan, chapter.id)
            if scan and scan.source_hash == fingerprint and scan.version == "1":
                return 0, True
        raise
    return added, False


def discover_book(factory, book_id, start, end, client, max_attempts=3, max_tokens=3000):
    if start < 1 or end < start:
        raise ValueError("Invalid chapter range")
    with factory() as session:
        if session.get(Book, book_id) is None:
            raise ValueError("Unknown book ID")
        chapters = list(session.scalars(select(Chapter).where(Chapter.book_id == book_id,
            Chapter.number.between(start, end)).order_by(Chapter.number)))
    if not chapters:
        raise ValueError("No chapters in requested range")
    added = skipped = 0
    for chapter in chapters:
        with factory() as session:
            paragraphs = list(session.scalars(select(Paragraph).where(Paragraph.chapter_id == chapter.id).order_by(Paragraph.number)))
        count, cached = discover_chapter(factory, chapter, paragraphs, client, max_attempts, max_tokens=max_tokens)
        added += count
        skipped += cached
    return added, skipped
