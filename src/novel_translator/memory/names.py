import json
import re

from sqlalchemy import select
from sqlalchemy.orm import Session
from novel_translator.db.models import Book, Character


def approve_name(session: Session, book_id: int, name: str, thai_name: str,
                 aliases: list[str] | None = None) -> None:
    if not session.get(Book, book_id):
        raise ValueError(f"Unknown book ID {book_id}")
    if not name.strip() or not thai_name.strip():
        raise ValueError("Both original and Thai names are required")
    character = session.scalar(select(Character).where(Character.book_id == book_id, Character.name == name.strip()))
    if character is None:
        character = Character(book_id=book_id, name=name.strip(), aliases="[]", source_chapter=1)
        session.add(character)
    character.thai_name = thai_name.strip()
    if aliases is not None:
        character.aliases = json.dumps([alias.strip() for alias in aliases if alias.strip()], ensure_ascii=False)
    character.approved = True


def normalize_names(text: str, characters: list[Character]) -> str:
    for character in characters:
        canonical = character.thai_name
        if not character.approved or not canonical:
            continue
        variants = sorted({character.name, *json.loads(character.aliases)} - {canonical}, key=len, reverse=True)
        for variant in variants:
            if not variant:
                continue
            if variant.isascii():
                pattern = rf"(?<![A-Za-z]){re.escape(variant)}(?![A-Za-z])"
                text = re.sub(pattern, canonical, text, flags=re.IGNORECASE)
            else:
                suffix = canonical[len(variant):] if canonical.startswith(variant) else ""
                pattern = re.escape(variant) + (rf"(?!{re.escape(suffix[0])})" if suffix else "")
                text = re.sub(pattern, canonical, text)
    return text
