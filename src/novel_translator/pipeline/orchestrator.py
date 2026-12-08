import hashlib
import json
import logging
from pathlib import Path
from threading import Event
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from novel_translator.config import Settings
from novel_translator.db.models import Book, Chapter, ChapterSummary, Character, Chunk, EntityScan, Glossary, LLMUsage, Paragraph, TranslationJob, TranslationRow
from novel_translator.ingestion.chunker import chunk_paragraphs, is_scene_break, split_scenes
from novel_translator.ingestion.parsers import parse_input
from novel_translator.llm.clients import EXTRACT_MAX_CHARS, _split_text_by_chars
from novel_translator.memory.context import build_context
from novel_translator.pipeline.repair import translate_with_repairs
from novel_translator.pipeline.validator import validate
from novel_translator.pipeline.discovery import discover_chapter
from novel_translator.schemas import EntityResponse, SummaryResponse, Translation, TranslationResponse

log = logging.getLogger(__name__)


class TranslationCancelled(RuntimeError):
    """Raised when a translation job stops cooperatively via cancel_event."""


def _check_cancelled(cancel_event: Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise TranslationCancelled("Translation cancelled")


def reconcile_orphaned_jobs(
    factory: sessionmaker[Session],
    book_id: int,
    reason: str = "Interrupted before completion",
) -> int:
    """Mark orphaned running jobs and chunks for a book as failed so they can be retried."""
    with factory.begin() as session:
        jobs = list(session.scalars(
            select(TranslationJob).where(TranslationJob.book_id == book_id, TranslationJob.status == "running")
        ))
        for job in jobs:
            job.status = "failed"
        chunks = list(session.scalars(
            select(Chunk).join(Chapter).where(Chapter.book_id == book_id, Chunk.status == "running")
        ))
        for chunk in chunks:
            chunk.status = "failed"
            if not chunk.error:
                chunk.error = reason
        return len(jobs)


class Cloud(Protocol):
    model: str
    usage: tuple[int, int]
    def translate(self, context: dict) -> TranslationResponse: ...


class Local(Protocol):
    def extract(self, text: str) -> EntityResponse: ...
    def summarize(self, text: str) -> SummaryResponse: ...


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def import_book(factory: sessionmaker[Session], path: Path, settings: Settings) -> int:
    path = path.resolve()
    chapters = parse_input(path)
    if path.is_dir():
        source_hash = digest("".join(f"{item.name}:{hashlib.sha256(item.read_bytes()).hexdigest()}\n"
                                     for item in sorted(path.iterdir()) if item.name != ".gitkeep"))
    else:
        source_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    with factory.begin() as session:
        existing = session.scalar(select(Book).where(Book.source_path == str(path)))
        if existing:
            if existing.source_hash == source_hash:
                return existing.id
            if not path.is_dir():
                raise ValueError("Source changed; import as a new path or explicitly migrate the book")
            old = list(session.scalars(select(Chapter).where(Chapter.book_id == existing.id).order_by(Chapter.number)))
            incoming = {number: (title, texts) for number, title, texts in chapters}
            for chapter in old:
                if chapter.number not in incoming or (chapter.title, [p.text for p in chapter.paragraphs]) != incoming[chapter.number]:
                    raise ValueError(f"Existing chapter {chapter.number} changed; refusing to overwrite translations")
            first_new = max((chapter.number for chapter in old), default=0)
            chapters = [(number, title, texts) for number, title, texts in chapters if number > first_new]
            book = existing
            book.source_hash = source_hash
        else:
            book = Book(title=path.name if path.is_dir() else path.stem,
                        source_hash=source_hash, source_path=str(path))
            session.add(book)
            session.flush()
        for chapter_no, title, texts in chapters:
            chapter = Chapter(book_id=book.id, number=chapter_no, title=title)
            session.add(chapter)
            session.flush()
            items = []
            for para_no, text in enumerate(texts, 1):
                stable_id = f"b{book.id}-c{chapter_no}-p{para_no}"
                session.add(Paragraph(chapter_id=chapter.id, number=para_no, stable_id=stable_id, text=text, source_hash=digest(text)))
                items.append((stable_id, text))
            for chunk_no, group in enumerate(chunk_paragraphs(items, settings.target_tokens, settings.max_tokens), 1):
                session.add(Chunk(chapter_id=chapter.id, number=chunk_no, paragraph_ids=json.dumps([id for id, _ in group]),
                                  source_hash=digest("\n".join(text for _, text in group)), prompt_version=settings.prompt_version))
        return book.id


def _suggest(session: Session, book_id: int, chapter_no: int, entities: EntityResponse) -> None:
    existing_glossary = {
        term.casefold() for term in session.scalars(select(Glossary.term).where(Glossary.book_id == book_id))
    }
    existing_characters = set()
    for char in session.scalars(select(Character).where(Character.book_id == book_id)):
        existing_characters.add(char.name.casefold())
        try:
            aliases = json.loads(char.aliases or "[]")
        except ValueError:
            aliases = []
        if isinstance(aliases, list):
            for alias in aliases:
                if isinstance(alias, str) and alias.strip():
                    existing_characters.add(alias.strip().casefold())
    for item in entities.glossary:
        term = item.term.strip()
        if term and term.casefold() not in existing_glossary:
            session.add(Glossary(book_id=book_id, term=term, thai=item.thai, approved=False, source_chapter=chapter_no))
            existing_glossary.add(term.casefold())
    for item in entities.characters:
        name = item.name.strip()
        if name and name.casefold() not in existing_characters:
            session.add(Character(book_id=book_id, name=name, thai_name=item.thai_name, aliases=json.dumps(item.aliases),
                                  speech_notes=item.speech_notes, approved=False, source_chapter=chapter_no))
            existing_characters.add(name.casefold())


def _extract_chapter_local(
    factory: sessionmaker[Session],
    book_id: int,
    chapter: Chapter,
    paras: list[Paragraph],
    local: Local,
    settings: Settings,
    cancel_event: Event | None,
) -> bool:
    items = [(p.stable_id, p.text) for p in paras]
    fingerprint = hashlib.sha256(json.dumps(items, ensure_ascii=False).encode("utf-8")).hexdigest()
    with factory() as session:
        scan = session.get(EntityScan, chapter.id)
        if scan and scan.source_hash == fingerprint and scan.version in ("1", "local-1"):
            return True
    batches = _split_text_by_chars("\n\n".join(p.text for p in paras), EXTRACT_MAX_CHARS) if paras else []
    collected: list[EntityResponse] = []
    model_name = getattr(local, "model", "") or settings.ollama_model
    for batch in batches:
        _check_cancelled(cancel_event)
        try:
            entities = local.extract(batch)
        finally:
            usage = getattr(local, "usage", None)
            if isinstance(usage, tuple) and len(usage) == 2:
                inputs, outputs = usage
            else:
                inputs, outputs = (0, 0)
            with factory.begin() as usage_session:
                usage_session.add(LLMUsage(
                    chunk_id=None, book_id=book_id, provider="local", model=model_name,
                    input_tokens=inputs, output_tokens=outputs,
                ))
        collected.append(entities)
    try:
        with factory.begin() as session:
            scan = session.get(EntityScan, chapter.id)
            if scan and scan.source_hash == fingerprint and scan.version in ("1", "local-1"):
                return True
            for entities in collected:
                _suggest(session, book_id, chapter.number, entities)
            if scan is None:
                scan = EntityScan(chapter_id=chapter.id)
                session.add(scan)
            scan.source_hash = fingerprint
            scan.version = "local-1"
    except IntegrityError:
        with factory() as session:
            scan = session.get(EntityScan, chapter.id)
            if scan and scan.source_hash == fingerprint and scan.version in ("1", "local-1"):
                return True
        raise
    return False


def translate_book(factory: sessionmaker[Session], book_id: int, start: int, end: int, settings: Settings,
                   cloud: Cloud, local: Local | None = None,
                   cancel_event: Event | None = None) -> tuple[int, int]:
    if start < 1 or end < start or (not local and cloud is None):
        raise ValueError("Invalid chapter range or provider")
    with factory.begin() as session:
        job = TranslationJob(book_id=book_id, start_chapter=start, end_chapter=end, cloud_only=local is None, status="running")
        session.add(job)
        session.flush()
        job_id = job.id
    completed = failed = 0
    try:
        _check_cancelled(cancel_event)
        with factory() as session:
            chapters = list(session.scalars(select(Chapter).where(Chapter.book_id == book_id, Chapter.number.between(start, end)).order_by(Chapter.number)))
        if not chapters:
            raise ValueError("No chapters in requested range")
        for chapter in chapters:
            _check_cancelled(cancel_event)
            with factory() as session:
                paras = list(session.scalars(select(Paragraph).where(Paragraph.chapter_id == chapter.id).order_by(Paragraph.number)))
                chunks = list(session.scalars(select(Chunk).where(Chunk.chapter_id == chapter.id).order_by(Chunk.number)))
            if not local and settings.entity_discovery and hasattr(cloud, "discover") and any(c.status != "completed" for c in chunks):
                _check_cancelled(cancel_event)
                try:
                    added, _ = discover_chapter(factory, chapter, paras, cloud, settings.max_attempts,
                                                max_tokens=settings.max_tokens)
                    log.info("Chapter %s memory discovery: %s new entries awaiting approval", chapter.number, added)
                except Exception:
                    log.warning("Chapter %s memory discovery unavailable; translation continues. Retry with discover.", chapter.number,
                                exc_info=True)
            if local and not all(c.status == "completed" for c in chunks):
                _check_cancelled(cancel_event)
                try:
                    _extract_chapter_local(factory, book_id, chapter, paras, local, settings, cancel_event)
                except TranslationCancelled:
                    raise
                except Exception:
                    log.warning("Chapter %s local extraction unavailable; translation continues.", chapter.number,
                                exc_info=True)
            by_id = {p.stable_id: p for p in paras}
            for chunk in chunks:
                _check_cancelled(cancel_event)
                if chunk.status == "completed":
                    if chunk.prompt_version != settings.prompt_version or chunk.model_version != cloud.model:
                        raise ValueError(f"Completed chunk {chunk.id} uses a different prompt or model version")
                    completed += 1
                    continue
                ids = json.loads(chunk.paragraph_ids)
                targets = [(id, by_id[id].text) for id in ids]
                if digest("\n".join(text for _, text in targets)) != chunk.source_hash:
                    raise ValueError(f"Source changed for chunk {chunk.id}")
                with factory.begin() as session:
                    dbchunk = session.get(Chunk, chunk.id)
                    dbchunk.status = "running"
                    dbchunk.attempts += 1
                    dbchunk.error = ""
                    dbchunk.model_version = cloud.model
                try:
                    def record_usage(inputs, outputs):
                        with factory.begin() as usage_session:
                            usage_session.add(LLMUsage(chunk_id=chunk.id, book_id=book_id, provider="cloud", model=cloud.model,
                                                       input_tokens=inputs, output_tokens=outputs))
                    translated = []
                    for group in split_scenes(targets):
                        _check_cancelled(cancel_event)
                        if len(group) == 1 and is_scene_break(group[0][1]):
                            translated.append(Translation(paragraph_id=group[0][0], text=group[0][1]))
                            continue
                        first = paras.index(by_id[group[0][0]])
                        last = paras.index(by_id[group[-1][0]])
                        with factory() as session:
                            context = build_context(session, book_id, chapter.number, group,
                                [(p.stable_id, p.text) for p in paras[max(0, first-2):first]],
                                [(p.stable_id, p.text) for p in paras[last+1:last+3]], settings.context_tokens)
                        translated.extend(translate_with_repairs(cloud, context, settings.max_attempts, record_usage).paragraphs)
                    response = TranslationResponse(paragraphs=translated)
                    validate(response, targets)
                    with factory.begin() as session:
                        for item in response.paragraphs:
                            session.add(TranslationRow(paragraph_id=by_id[item.paragraph_id].id, chunk_id=chunk.id, text=item.text))
                        dbchunk = session.get(Chunk, chunk.id)
                        dbchunk.status = "completed"
                        dbchunk.error = ""
                    completed += 1
                    log.info("Chapter %s chunk %s completed", chapter.number, chunk.number)
                except BaseException as exc:
                    message = str(exc) or type(exc).__name__
                    with factory.begin() as session:
                        dbchunk = session.get(Chunk, chunk.id)
                        dbchunk.status = "failed"
                        dbchunk.error = message[:2000]
                    failed += 1
                    raise
            summarizer = local or (cloud if settings.continuity_summaries and hasattr(cloud, "summarize") else None)
            if summarizer:
                _check_cancelled(cancel_event)
                with factory() as session:
                    exists = session.scalar(select(ChapterSummary).where(ChapterSummary.chapter_id == chapter.id))
                if not exists:
                    try:
                        summary = summarizer.summarize("\n\n".join(p.text for p in paras))
                        with factory.begin() as session:
                            session.add(ChapterSummary(chapter_id=chapter.id, book_id=book_id, chapter_number=chapter.number, summary=summary.summary))
                    except Exception:
                        log.warning("Chapter %s summary unavailable; translations are retained", chapter.number)
                    finally:
                        if summarizer is cloud:
                            usage = getattr(cloud, "usage", (0, 0))
                            with factory.begin() as session:
                                session.add(LLMUsage(chunk_id=None, book_id=book_id, provider="cloud", model=cloud.model,
                                    input_tokens=usage[0], output_tokens=usage[1]))
        with factory.begin() as session:
            session.get(TranslationJob, job_id).status = "completed"
    except BaseException:
        with factory.begin() as session:
            session.get(TranslationJob, job_id).status = "failed"
        raise
    return completed, failed


def resume_book(factory: sessionmaker[Session], book_id: int, settings: Settings, cloud: Cloud,
                local: Local | None, cancel_event: Event | None = None) -> tuple[int, int]:
    with factory() as session:
        job = session.scalar(select(TranslationJob).where(TranslationJob.book_id == book_id)
                             .order_by(TranslationJob.id.desc()))
        if not job or job.status not in ("failed", "running"):
            raise ValueError("No failed job to resume")
        if not job.cloud_only and local is None:
            raise ValueError("This job used Ollama; resume without --cloud-only")
        start, end, cloud_only = job.start_chapter, job.end_chapter, job.cloud_only
    reconcile_orphaned_jobs(factory, book_id)
    return translate_book(factory, book_id, start, end, settings, cloud,
                          None if cloud_only else local, cancel_event=cancel_event)


def status_book(factory: sessionmaker[Session], book_id: int) -> dict:
    with factory() as session:
        book = session.get(Book, book_id)
        if not book:
            raise ValueError(f"Unknown book ID {book_id}")
        counts = dict(session.execute(select(Chunk.status, func.count()).join(Chapter, Chunk.chapter_id == Chapter.id).where(Chapter.book_id == book_id).group_by(Chunk.status)).all())
        usage = session.execute(select(func.coalesce(func.sum(LLMUsage.input_tokens), 0), func.coalesce(func.sum(LLMUsage.output_tokens), 0)).where(LLMUsage.book_id == book_id)).one()
        return dict(title=book.title, chapters=len(book.chapters), chunks=counts, input_tokens=usage[0], output_tokens=usage[1])

