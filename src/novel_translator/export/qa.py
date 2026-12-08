"""Check exported chapters before publishing them."""

import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from novel_translator.db.models import Book, Chapter, Character
from novel_translator.export.txt_writer import safe_book_slug
from novel_translator.memory.names import compile_name_rules


CHAPTER_FILE = re.compile(r"chapter_(\d+)\.txt")
ENGLISH_WORD = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)?")
ASCII_LETTER = re.compile(r"[A-Za-z]")
THAI = re.compile(r"[ก-๙]")
CJK = re.compile(r"[\u4e00-\u9fff]")


def check_export(factory: sessionmaker[Session], book_id: int, folder: Path) -> list[str]:
    if not folder.is_dir():
        raise ValueError(f"Export folder not found: {folder}")
    with factory() as session:
        book = session.get(Book, book_id)
        if book is None:
            raise ValueError(f"Unknown book ID {book_id}")
        expected = set(session.scalars(select(Chapter.number).where(Chapter.book_id == book_id)))
        names = list(session.scalars(select(Character).where(Character.book_id == book_id,
                                                              Character.approved.is_(True))))
        if folder.name != safe_book_slug(book.title):
            raise ValueError(f"Export folder {folder.name!r} does not match book {book.title!r}")

    files = {}
    for path in folder.iterdir():
        match = CHAPTER_FILE.fullmatch(path.name)
        if path.is_file() and match:
            files[int(match.group(1))] = path
    issues = [f"chapter {number}: missing export" for number in sorted(expected - files.keys())]
    issues += [f"chapter {number}: not in book {book_id}" for number in sorted(files.keys() - expected)]

    name_pattern, _, name_owners = compile_name_rules(names)

    for number in sorted(files.keys() & expected):
        has_content = False
        for line_number, line in enumerate(files[number].read_text(encoding="utf-8-sig").splitlines(), 1):
            if not line.strip() or re.fullmatch(r"บทที่\s+\d+", line.strip()):
                continue
            has_content = True
            english_words = ENGLISH_WORD.findall(line)
            thai_chars = THAI.findall(line)
            ascii_letters = len(ASCII_LETTER.findall(line))
            if not thai_chars and len(english_words) >= 8:
                issues.append(f"chapter {number} line {line_number}: English-only text (review translation)")
            elif len(english_words) >= 5 and ascii_letters > len(thai_chars):
                issues.append(f"chapter {number} line {line_number}: dominant English text (review translation)")
            if CJK.search(line):
                issues.append(f"chapter {number} line {line_number}: unexpected CJK characters (review translation)")
            if name_pattern is not None:
                matched_ids = {
                    id(name_owners[match.group(0)])
                    for match in name_pattern.finditer(line)
                    if match.group(0) in name_owners
                }
                for character in names:
                    if id(character) in matched_ids:
                        issues.append(f"chapter {number} line {line_number}: name spelling for {character.name!r}; use {character.thai_name!r}")
        if not has_content:
            issues.append(f"chapter {number}: empty export")
    return issues
