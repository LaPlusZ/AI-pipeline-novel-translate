"""Approved book-specific guidance and bounded source/translation examples."""
import json
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from novel_translator.db.models import Book, BookStyle


def get_style(session, book_id):
    row = session.get(BookStyle, book_id)
    return {"guide": row.guide, "examples": json.loads(row.examples), "version": row.version} if row else {
        "guide": "", "examples": [], "version": 0}


def save_style(factory, book_id, data):
    if not isinstance(data, dict):
        raise ValueError("Invalid style")
    guide, examples, version = data.get("guide"), data.get("examples"), data.get("version")
    if not isinstance(guide, str) or len(guide) > 2000 or "\x00" in guide or type(version) is not int or version < 0:
        raise ValueError("Style guide must be at most 2,000 characters")
    if not isinstance(examples, list) or len(examples) > 5:
        raise ValueError("Choose at most 5 examples")
    clean = []
    for example in examples:
        if not isinstance(example, dict) or any(not isinstance(example.get(k), str) or
                not example[k].strip() or len(example[k]) > 1500 or "\x00" in example[k] for k in ("source", "thai")):
            raise ValueError("Each example needs source and Thai text, at most 1,500 characters each")
        clean.append({k: example[k].strip() for k in ("source", "thai")})
    try:
        with factory.begin() as session:
            if session.get(Book, book_id) is None:
                raise LookupError("Book not found")
            values = dict(guide=guide.strip(), examples=json.dumps(clean, ensure_ascii=False), version=version + 1)
            if version == 0:
                session.add(BookStyle(book_id=book_id, **values))
                session.flush()
            elif session.execute(update(BookStyle).where(BookStyle.book_id == book_id,
                    BookStyle.version == version).values(**values)).rowcount != 1:
                raise RuntimeError("Style changed elsewhere; reload before saving")
    except IntegrityError as exc:
        raise RuntimeError("Style changed elsewhere; reload before saving") from exc
    return {"guide": guide.strip(), "examples": clean, "version": version + 1}
