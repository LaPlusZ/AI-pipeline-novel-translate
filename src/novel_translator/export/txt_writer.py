from contextlib import ExitStack
from itertools import groupby
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from novel_translator.db.models import Book, Chapter, Character, Paragraph, TranslationRow
from novel_translator.memory.names import compile_name_rules


def export_book(factory: sessionmaker[Session], book_id: int, output: Path, combined: bool = False,
                allow_incomplete: bool = False) -> list[Path]:
    written: list[Path] = []
    with factory() as session:
        book = session.get(Book, book_id)
        if not book:
            raise ValueError(f"Unknown book ID {book_id}")
        names = list(session.scalars(select(Character).where(Character.book_id == book_id, Character.approved.is_(True))))
        name_pattern, name_mapping, _ = compile_name_rules(names)

        def normalize(value: str) -> str:
            if name_pattern is None:
                return value
            return name_pattern.sub(lambda match: name_mapping[match.group(0)], value)

        folder = output / book.title.replace(" ", "_")
        folder.mkdir(parents=True, exist_ok=True)
        rows = session.execute(
            select(Chapter.number, Paragraph.id, TranslationRow.text)
            .outerjoin(Paragraph, Paragraph.chapter_id == Chapter.id)
            .outerjoin(TranslationRow, TranslationRow.paragraph_id == Paragraph.id)
            .where(Chapter.book_id == book_id)
            .order_by(Chapter.number, Paragraph.number)
        )
        with ExitStack() as stack:
            complete_path = folder / "complete.txt"
            complete_handle = stack.enter_context(complete_path.open("w", encoding="utf-8")) if combined else None
            wrote_combined = False
            for chapter_number, group in groupby(rows, key=lambda row: row[0]):
                chapter_rows = list(group)
                if any(paragraph_id is not None and translated is None for _, paragraph_id, translated in chapter_rows):
                    if allow_incomplete:
                        continue
                    raise ValueError(f"Chapter {chapter_number} incomplete; export aborted")
                paragraphs = [
                    normalize(translated)
                    for _, paragraph_id, translated in chapter_rows
                    if paragraph_id is not None
                ]
                chapter_text = f"บทที่ {chapter_number}\n\n" + "\n\n".join(paragraphs) + "\n"
                path = folder / f"chapter_{chapter_number:04d}.txt"
                path.write_text(chapter_text, encoding="utf-8")
                written.append(path)
                if complete_handle is not None:
                    if wrote_combined:
                        complete_handle.write("\n\n")
                    complete_handle.write(chapter_text)
                    wrote_combined = True
        if combined:
            written.append(complete_path)
    return written

