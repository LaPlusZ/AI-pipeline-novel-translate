"""Source-grounded, unapproved memory discovery with chapter checkpoints."""
import hashlib
import json
import re

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from novel_translator.db.models import Book, Chapter, Character, EntityScan, Glossary, LLMUsage, Paragraph
from novel_translator.ingestion.chunker import chunk_paragraphs, is_scene_break
from novel_translator.memory.glossary import contains_term


def discover_chapter(factory, chapter, paragraphs, client):
    items = [(p.stable_id, p.text) for p in paragraphs]
    fingerprint = hashlib.sha256(json.dumps(items, ensure_ascii=False).encode("utf-8")).hexdigest()
    with factory() as session:
        scan = session.get(EntityScan, chapter.id)
        if scan and scan.source_hash == fingerprint and scan.version == "1":
            return 0, True
        known = [{"original": c.name, "thai": c.thai_name} for c in session.scalars(
            select(Character).where(Character.book_id == chapter.book_id, Character.source_chapter <= chapter.number))]
        known += [{"original": g.term, "thai": g.thai} for g in session.scalars(
            select(Glossary).where(Glossary.book_id == chapter.book_id, Glossary.source_chapter <= chapter.number))]
    candidates = []
    for group in chunk_paragraphs(items, 2500, 3000):
        if is_scene_break(group[0][1]):
            continue
        source = "\n\n".join(text for _, text in group)
        context = {"targets": group, "known": [entry for entry in known
            if contains_term(source, entry["original"])][:100]}
        try:
            report = client.discover(context)
        finally:
            inputs, outputs = getattr(client, "usage", (0, 0))
            with factory.begin() as session:
                session.add(LLMUsage(book_id=chapter.book_id, chunk_id=None, provider="cloud", model=client.model,
                    input_tokens=inputs, output_tokens=outputs))
        by_id = dict(group)
        for kind, entries in (("character", report.characters), ("glossary", report.glossary)):
            for entry in entries:
                if (entry.paragraph_id not in by_id or entry.source_quote not in by_id[entry.paragraph_id]
                        or entry.original not in entry.source_quote or not entry.original.strip()
                        or not contains_term(entry.source_quote, entry.original)
                        or "\x00" in entry.original + entry.thai
                        or not re.search(r"[\u0e00-\u0e7f]", entry.thai)
                        or re.search(r"[\u4e00-\u9fff]", entry.thai)):
                    raise ValueError("Discovered entry lacks a valid target ID, source evidence or Thai spelling")
                candidates.append((kind, entry.original.strip(), entry.thai.strip()))
    added = 0
    try:
        with factory.begin() as session:
            scan = session.get(EntityScan, chapter.id)
            if scan and scan.source_hash == fingerprint and scan.version == "1":
                return 0, True
            characters = {name.casefold() for name in session.scalars(select(Character.name).where(Character.book_id == chapter.book_id))}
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


def discover_book(factory, book_id, start, end, client):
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
        count, cached = discover_chapter(factory, chapter, paragraphs, client)
        added += count
        skipped += cached
    return added, skipped
