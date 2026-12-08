"""Fetch public Shadow Slave chapter pages as importable TXT episodes."""

from collections.abc import Callable, Mapping
from datetime import timezone
from email.utils import parsedate_to_datetime
import math
import os
from pathlib import Path
import random
import re
import socket
import tempfile
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup, NavigableString, Tag

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 4
DEFAULT_BASE_DELAY = 1.0
DEFAULT_MAX_DELAY = 60.0
DEFAULT_REQUEST_DELAY = 1.0
_INLINE_TAGS = frozenset({
    "a", "abbr", "b", "bdi", "bdo", "cite", "code", "del", "dfn", "em", "i",
    "ins", "kbd", "mark", "q", "s", "samp", "small", "span", "strong", "sub",
    "sup", "time", "u", "var", "wbr",
})


def _extract_text(tag: Tag) -> str:
    for br in tag.find_all("br"):
        br.replace_with(" ")
    return re.sub(r"\s+", " ", tag.get_text()).strip()


def _collect_blockquote(tag: Tag, number: int, parts: list[str]) -> None:
    has_non_inline_children = any(
        isinstance(child, Tag) and child.name != "br" and child.name not in _INLINE_TAGS
        for child in tag.children
    )
    if not has_non_inline_children:
        value = _extract_text(tag)
        if value:
            parts.append(value)
        return

    inline_chunks: list[str] = []

    def flush_inline() -> None:
        if not inline_chunks:
            return
        value = re.sub(r"\s+", " ", "".join(inline_chunks)).strip()
        inline_chunks.clear()
        if value:
            parts.append(value)

    for child in list(tag.children):
        if isinstance(child, NavigableString):
            inline_chunks.append(str(child))
        elif isinstance(child, Tag):
            if child.name == "br":
                inline_chunks.append(" ")
            elif child.name in _INLINE_TAGS:
                inline_chunks.append(_extract_text(child))
            else:
                flush_inline()
                _collect_prose_tag(child, number, parts)
    flush_inline()


def _collect_prose_tag(tag: Tag, number: int, parts: list[str]) -> None:
    if tag.name in {"p", "h3"}:
        value = _extract_text(tag)
        if value:
            parts.append(value)
    elif tag.name == "hr":
        parts.append("* * *")
    elif tag.name == "br":
        return
    elif tag.name == "blockquote":
        _collect_blockquote(tag, number, parts)
    elif "chapter-source-note" not in tag.get("class", []):
        raise ValueError(f"Chapter {number}: unexpected content element {tag.name}")


def parse_chapter(html: bytes, number: int) -> str:
    article = BeautifulSoup(html, "html.parser").find("article")
    title = article.find("h2") if article else None
    body = article.select_one("div.prose") if article else None
    heading = re.sub(r"\s+", " ", title.get_text()).strip() if title else ""
    match = re.search(r"\bChapter\s+(\d+)\b", heading, re.IGNORECASE)
    if not body or not match or int(match.group(1)) != number:
        raise ValueError(f"Chapter {number}: page layout or chapter number did not match")

    parts = [heading]
    for tag in body.find_all(recursive=False):
        _collect_prose_tag(tag, number, parts)
    if len(parts) < 2:
        raise ValueError(f"Chapter {number}: no story text found")
    if re.match(rf"^Chapter\s+{number}(?!\d)", parts[0], re.IGNORECASE):
        return "\n\n".join(parts) + "\n"
    return f"Chapter {number}\n\n" + "\n\n".join(parts) + "\n"


def _is_transient_http_status(status: int) -> bool:
    return status == 429 or 500 <= status < 600


def _get_header(headers: Any, name: str) -> str | None:
    if headers is None:
        return None
    if hasattr(headers, "get"):
        value = headers.get(name)
        if value is not None:
            return str(value)
    if isinstance(headers, Mapping) or hasattr(headers, "items"):
        target = name.lower()
        for key, value in headers.items():
            if str(key).lower() == target:
                return str(value)
    return None


def _parse_retry_after(headers: Any, now: float | None = None) -> float | None:
    raw = _get_header(headers, "Retry-After")
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        if math.isfinite(seconds):
            return max(0.0, seconds)
        return None
    try:
        retry_dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if retry_dt is None:
        return None
    if retry_dt.tzinfo is None:
        retry_dt = retry_dt.replace(tzinfo=timezone.utc)
    current = time.time() if now is None else now
    return max(0.0, retry_dt.timestamp() - current)


def _compute_retry_delay(
    attempt: int,
    headers: Any,
    *,
    base_delay: float,
    max_delay: float,
    rng: Callable[[], float],
    now: float | None = None,
) -> float:
    retry_after = _parse_retry_after(headers, now=now)
    if retry_after is not None:
        return min(max_delay, max(0.0, retry_after))
    capped = min(max_delay, base_delay * (2 ** attempt))
    jitter_factor = 0.5 + 0.5 * max(0.0, min(1.0, float(rng())))
    return min(max_delay, capped * jitter_factor)


def fetch_chapter_html(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_delay: float = DEFAULT_BASE_DELAY,
    max_delay: float = DEFAULT_MAX_DELAY,
    opener: Callable[..., Any] | None = None,
    sleep: Callable[[float], None] | None = None,
    rng: Callable[[], float] | None = None,
) -> bytes:
    if max_retries < 0:
        raise ValueError("Expected max_retries >= 0")
    open_url = urlopen if opener is None else opener
    sleep_fn = time.sleep if sleep is None else sleep
    rng_fn = random.random if rng is None else rng

    for attempt in range(max_retries + 1):
        request = Request(url, headers={"User-Agent": "novel-translator/0.1"})
        try:
            with open_url(request, timeout=timeout) as response:
                return response.read()
        except HTTPError as exc:
            if not _is_transient_http_status(exc.code) or attempt >= max_retries:
                raise
            delay = _compute_retry_delay(
                attempt,
                exc.headers,
                base_delay=base_delay,
                max_delay=max_delay,
                rng=rng_fn,
            )
            try:
                exc.close()
            except Exception:
                pass
            sleep_fn(delay)
        except (URLError, TimeoutError, socket.timeout):
            if attempt >= max_retries:
                raise
            delay = _compute_retry_delay(
                attempt,
                None,
                base_delay=base_delay,
                max_delay=max_delay,
                rng=rng_fn,
            )
            sleep_fn(delay)
    raise AssertionError("unreachable")


def _atomic_write_text(target: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with handle:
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


def scrape_chapters(
    start: int,
    end: int,
    output: Path,
    *,
    opener: Callable[..., Any] | None = None,
    sleep: Callable[[float], None] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_delay: float = DEFAULT_BASE_DELAY,
    max_delay: float = DEFAULT_MAX_DELAY,
    request_delay: float = DEFAULT_REQUEST_DELAY,
    rng: Callable[[], float] | None = None,
) -> tuple[int, int]:
    if start < 1 or end < start:
        raise ValueError("Expected 1 <= start <= end")
    output.mkdir(parents=True, exist_ok=True)
    sleep_fn = time.sleep if sleep is None else sleep
    saved = skipped = 0
    fetched = False
    for number in range(start, end + 1):
        path = output / f"chapter_{number:04d}.txt"
        if path.exists():
            skipped += 1
            continue
        if fetched:
            sleep_fn(request_delay)
        url = f"https://shadowslave.space/chapters/{number}/"
        html = fetch_chapter_html(
            url,
            timeout=timeout,
            max_retries=max_retries,
            base_delay=base_delay,
            max_delay=max_delay,
            opener=opener,
            sleep=sleep_fn,
            rng=rng,
        )
        chapter = parse_chapter(html, number)
        _atomic_write_text(path, chapter)
        saved += 1
        fetched = True
    return saved, skipped
