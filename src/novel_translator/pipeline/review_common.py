"""Shared provider, usage, concurrency, and budget helpers for review endpoints."""
from collections.abc import Iterable, Mapping
import logging

from novel_translator.db.models import LLMUsage
from novel_translator.memory.glossary import resolve_glossary

log = logging.getLogger(__name__)
DEFAULT_REVIEW_CHAR_LIMIT = 40_000


class RevisionProviderError(Exception):
    pass


def make_review_client(client_factory):
    try:
        return client_factory()
    except Exception as exc:
        raise RevisionProviderError("Provider configuration failed") from exc


def record_usage_if_nonzero(
    session,
    book_id: int,
    chapter_id: int | None,
    stage: str,
    model: str,
    usage: tuple[int, int] | None,
    *,
    provider: str = "cloud",
) -> bool:
    if not usage:
        return False
    inputs, outputs = int(usage[0] or 0), int(usage[1] or 0)
    if inputs <= 0 and outputs <= 0:
        return False
    log.debug(
        "Recording review usage: book_id=%s chapter_id=%s stage=%s model=%s in=%s out=%s",
        book_id, chapter_id, stage, model, inputs, outputs,
    )
    session.add(LLMUsage(
        book_id=book_id,
        chunk_id=None,
        provider=provider,
        model=model,
        input_tokens=inputs,
        output_tokens=outputs,
    ))
    return True


def record_review_usage(
    factory,
    book_id: int,
    model_or_client,
    usage: tuple[int, int] | None = None,
    *,
    chapter_id: int | None = None,
    stage: str = "review",
    provider: str = "cloud",
) -> bool:
    if usage is None:
        if isinstance(model_or_client, str):
            return False
        usage = getattr(model_or_client, "usage", (0, 0))
    if not usage:
        return False
    inputs, outputs = int(usage[0] or 0), int(usage[1] or 0)
    if inputs <= 0 and outputs <= 0:
        return False
    model = model_or_client if isinstance(model_or_client, str) else model_or_client.model
    with factory.begin() as session:
        return record_usage_if_nonzero(
            session, book_id, chapter_id, stage, model, (inputs, outputs), provider=provider
        )


def resolve_review_glossary(client, context, record_usage, *, max_attempts: int = 2):
    try:
        return resolve_glossary(client, context, record_usage, max_attempts=max_attempts)
    except Exception as exc:
        raise RevisionProviderError("Glossary resolution provider failed") from exc


def assert_char_budget(
    texts: Iterable[str],
    limit: int = DEFAULT_REVIEW_CHAR_LIMIT,
    message: str | None = None,
) -> int:
    total = sum(len(text) for text in texts)
    if total > limit:
        raise ValueError(message or f"Request exceeds the {limit:,} character review limit")
    return total


def check_optimistic_match(
    current: Mapping[int, str] | str,
    expected: Mapping[int, str] | str,
    message: str = "Translation changed elsewhere; reload this chapter",
) -> None:
    if current != expected:
        raise RuntimeError(message)
