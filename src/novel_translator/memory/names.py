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


def compile_name_rules(
    characters: list[Character],
) -> tuple[re.Pattern[str] | None, dict[str, str], dict[str, Character]]:
    """Build a single-pass longest-match regex protecting all canonical Thai names."""
    canonicals: set[str] = set()
    mapping: dict[str, str] = {}
    owners: dict[str, Character] = {}
    for character in characters:
        canonical = character.thai_name
        if not character.approved or not canonical:
            continue
        canonicals.add(canonical)
        mapping[canonical] = canonical
    has_variants = False
    for character in characters:
        canonical = character.thai_name
        if not character.approved or not canonical:
            continue
        aliases = json.loads(character.aliases) if character.aliases else []
        for variant in (character.name, *aliases):
            if not variant or variant in canonicals:
                continue
            if variant not in mapping:
                mapping[variant] = canonical
                owners[variant] = character
                has_variants = True
    if not has_variants:
        return None, mapping, owners
    tokens = sorted(mapping, key=lambda token: (-len(token), 0 if token in canonicals else 1, token))
    branches = [
        rf"(?<![A-Za-z]){re.escape(token)}(?![A-Za-z])" if token.isascii() else re.escape(token)
        for token in tokens
    ]
    return re.compile("|".join(branches)), mapping, owners


def normalize_names(text: str, characters: list[Character]) -> str:
    pattern, mapping, _ = compile_name_rules(characters)
    if pattern is None:
        return text
    return pattern.sub(lambda match: mapping[match.group(0)], text)
