from itertools import groupby
import os
from pathlib import Path
import re
import tempfile

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from novel_translator.db.models import Book, Chapter, Character, Paragraph, TranslationRow
from novel_translator.memory.names import compile_name_rules

_INVALID_FOLDER_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


def safe_book_slug(title: str) -> str:
    """Return a Windows-safe single directory name for a book title."""
    cleaned = _INVALID_FOLDER_CHARS.sub("_", title.rstrip(". "))
    cleaned = cleaned.replace(" ", "_").rstrip(". ")
    if not cleaned or cleaned in {".", ".."}:
        return "book"
    if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def _atomic_write_text(target: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def export_book(factory: sessionmaker[Session], book_id: int, output: Path, combined: bool = False,
                allow_incomplete: bool = False) -> list[Path]:
    written: list[Path] = []
    with factory() as session:
        book = session.get(Book, book_id)
        if not book:
            raise ValueError(f"Unknown book ID {book_id}")
        if not allow_incomplete:
            incomplete_chapter = session.scalar(
                select(Chapter.number)
                .join(Paragraph, Paragraph.chapter_id == Chapter.id)
                .outerjoin(TranslationRow, TranslationRow.paragraph_id == Paragraph.id)
                .where(Chapter.book_id == book_id, TranslationRow.paragraph_id.is_(None))
                .order_by(Chapter.number)
                .limit(1)
            )
            if incomplete_chapter is not None:
                raise ValueError(f"Chapter {incomplete_chapter} incomplete; export aborted")
        names = list(session.scalars(select(Character).where(Character.book_id == book_id, Character.approved.is_(True))))
        name_pattern, name_mapping, _ = compile_name_rules(names)

        def normalize(value: str) -> str:
            if name_pattern is None:
                return value
            return name_pattern.sub(lambda match: name_mapping[match.group(0)], value)

        folder = output / safe_book_slug(book.title)
        folder.mkdir(parents=True, exist_ok=True)
        rows = session.execute(
            select(Chapter.number, Paragraph.id, TranslationRow.text)
            .outerjoin(Paragraph, Paragraph.chapter_id == Chapter.id)
            .outerjoin(TranslationRow, TranslationRow.paragraph_id == Paragraph.id)
            .where(Chapter.book_id == book_id)
            .order_by(Chapter.number, Paragraph.number)
        )
        complete_path = folder / "complete.txt"
        complete_tmp: Path | None = None
        complete_handle = None
        if combined:
            fd, tmp_name = tempfile.mkstemp(dir=folder, prefix=".complete.txt.", suffix=".tmp")
            complete_tmp = Path(tmp_name)
            complete_handle = os.fdopen(fd, "w", encoding="utf-8")
        try:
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
                _atomic_write_text(path, chapter_text)
                written.append(path)
                if complete_handle is not None:
                    if wrote_combined:
                        complete_handle.write("\n\n")
                    complete_handle.write(chapter_text)
                    wrote_combined = True
            if complete_handle is not None and complete_tmp is not None:
                complete_handle.flush()
                os.fsync(complete_handle.fileno())
                complete_handle.close()
                complete_handle = None
                os.replace(complete_tmp, complete_path)
                complete_tmp = None
                written.append(complete_path)
        except BaseException:
            if complete_handle is not None:
                complete_handle.close()
            if complete_tmp is not None:
                try:
                    complete_tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
    return written

