from pathlib import Path
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from novel_translator.db.models import Book, Chapter, Character, Paragraph, TranslationRow
from novel_translator.memory.names import normalize_names


def export_book(factory: sessionmaker[Session], book_id: int, output: Path, combined: bool = False,
                allow_incomplete: bool = False) -> list[Path]:
    written = []
    with factory() as session:
        book = session.get(Book, book_id)
        if not book:
            raise ValueError(f"Unknown book ID {book_id}")
        chapters = list(session.scalars(select(Chapter).where(Chapter.book_id == book_id).order_by(Chapter.number)))
        names = list(session.scalars(select(Character).where(Character.book_id == book_id, Character.approved.is_(True))))
        folder = output / book.title.replace(" ", "_")
        folder.mkdir(parents=True, exist_ok=True)
        combined_text = []
        for chapter in chapters:
            rows = session.execute(select(Paragraph, TranslationRow).outerjoin(TranslationRow, TranslationRow.paragraph_id == Paragraph.id)
                                   .where(Paragraph.chapter_id == chapter.id).order_by(Paragraph.number)).all()
            if any(t is None for _, t in rows):
                if allow_incomplete:
                    continue
                raise ValueError(f"Chapter {chapter.number} incomplete; export aborted")
            text = f"บทที่ {chapter.number}\n\n" + "\n\n".join(normalize_names(t.text, names) for _, t in rows) + "\n"
            path = folder / f"chapter_{chapter.number:04d}.txt"
            path.write_text(text, encoding="utf-8")
            written.append(path)
            combined_text.append(text)
        if combined:
            path = folder / "complete.txt"
            path.write_text("\n\n".join(combined_text), encoding="utf-8")
            written.append(path)
    return written

