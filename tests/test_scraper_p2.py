from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import format_datetime
import io
import os
import socket
from urllib.error import HTTPError, URLError

import pytest

from novel_translator.ingestion import shadowslave
from novel_translator.ingestion.shadowslave import fetch_chapter_html, parse_chapter, scrape_chapters


class _FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _http_error(code: int, retry_after: str | None = None, url: str = "https://example.test/ch/1/") -> HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError(url, code, f"HTTP {code}", headers, io.BytesIO(b""))


def _sample_html(number: int, body_inner: str = "<p>Original story paragraph.</p>") -> bytes:
    return (
        f"<article><h2>Chapter {number}: Dawn Watch</h2>"
        f'<div class="prose">{body_inner}</div></article>'
    ).encode("utf-8")


def test_retry_after_numeric_and_capped_on_429(tmp_path):
    sleeps: list[float] = []
    responses = [
        _http_error(429, retry_after="7"),
        _http_error(429, retry_after="999"),
        _FakeResponse(_sample_html(1)),
    ]

    def fake_opener(request, timeout):
        item = responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    saved, skipped = scrape_chapters(
        1,
        1,
        tmp_path,
        opener=fake_opener,
        sleep=sleeps.append,
        max_retries=3,
        max_delay=15.0,
    )
    assert (saved, skipped) == (1, 0)
    assert sleeps == [7.0, 15.0]
    assert (tmp_path / "chapter_0001.txt").read_text(encoding="utf-8") == (
        "Chapter 1: Dawn Watch\n\nOriginal story paragraph.\n"
    )


def test_retry_after_http_date_and_invalid_fallback():
    sleeps: list[float] = []
    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=8), usegmt=True)
    responses = [
        _http_error(429, retry_after=future),
        _http_error(429, retry_after="not-a-date"),
        _FakeResponse(b"ok"),
    ]

    def fake_opener(request, timeout):
        item = responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    payload = fetch_chapter_html(
        "https://example.test/chapters/1/",
        opener=fake_opener,
        sleep=sleeps.append,
        max_retries=3,
        base_delay=2.0,
        max_delay=30.0,
        rng=lambda: 0.5,
    )
    assert payload == b"ok"
    assert len(sleeps) == 2
    assert 5.0 <= sleeps[0] <= 10.0
    # Attempt index 1 -> capped = min(30, 2 * 2^1) = 4.0, factor = 0.5 + 0.5*0.5 = 0.75 -> 3.0
    assert sleeps[1] == pytest.approx(3.0)


def test_5xx_retries_with_bounded_exponential_backoff_and_exhaustion():
    sleeps: list[float] = []
    attempts = 0

    def always_503(request, timeout):
        nonlocal attempts
        attempts += 1
        raise _http_error(503)

    with pytest.raises(HTTPError) as exc_info:
        fetch_chapter_html(
            "https://example.test/chapters/2/",
            opener=always_503,
            sleep=sleeps.append,
            max_retries=3,
            base_delay=1.0,
            max_delay=3.0,
            rng=lambda: 1.0,
        )
    assert exc_info.value.code == 503
    assert attempts == 4
    assert sleeps == [1.0, 2.0, 3.0]


def test_5xx_recovers_before_exhaustion():
    sleeps: list[float] = []
    events = [_http_error(502), _http_error(500), _FakeResponse(b"recovered")]

    def fake_opener(request, timeout):
        item = events.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    result = fetch_chapter_html(
        "https://example.test/chapters/3/",
        opener=fake_opener,
        sleep=sleeps.append,
        max_retries=3,
        base_delay=1.0,
        max_delay=10.0,
        rng=lambda: 0.0,
    )
    assert result == b"recovered"
    # With rng=0.0, equal jitter factor is 0.5 -> 0.5 and 1.0
    assert sleeps == [0.5, 1.0]


def test_non_transient_4xx_fails_immediately_without_retry():
    sleeps: list[float] = []
    calls = 0

    def fail_404(request, timeout):
        nonlocal calls
        calls += 1
        raise _http_error(404)

    with pytest.raises(HTTPError) as exc_info:
        fetch_chapter_html(
            "https://example.test/chapters/404/",
            opener=fail_404,
            sleep=sleeps.append,
            max_retries=3,
        )
    assert exc_info.value.code == 404
    assert calls == 1
    assert sleeps == []


def test_urlerror_and_socket_timeout_retry_and_exhaustion():
    sleeps: list[float] = []
    events = [URLError("temporary dns glitch"), socket.timeout("timed out"), _FakeResponse(b"done")]

    def flaky_opener(request, timeout):
        item = events.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    assert fetch_chapter_html(
        "https://example.test/chapters/4/",
        opener=flaky_opener,
        sleep=sleeps.append,
        max_retries=3,
        base_delay=1.0,
        max_delay=10.0,
        rng=lambda: 0.5,
    ) == b"done"
    assert sleeps == [pytest.approx(0.75), pytest.approx(1.5)]

    exhaust_sleeps: list[float] = []

    def always_url_error(request, timeout):
        raise URLError("network down")

    with pytest.raises(URLError):
        fetch_chapter_html(
            "https://example.test/chapters/5/",
            opener=always_url_error,
            sleep=exhaust_sleeps.append,
            max_retries=2,
            base_delay=0.5,
            max_delay=5.0,
            rng=lambda: 1.0,
        )
    assert exhaust_sleeps == [0.5, 1.0]


def test_atomic_write_cleans_up_temp_file_on_failure(tmp_path, monkeypatch):
    def fake_opener(request, timeout):
        return _FakeResponse(_sample_html(2))

    real_replace = os.replace
    saw_tmp: list[str] = []

    def failing_replace(src, dst):
        saw_tmp.append(str(src))
        raise OSError("simulated disk error during replace")

    monkeypatch.setattr(shadowslave.os, "replace", failing_replace)
    with pytest.raises(OSError, match="simulated disk error"):
        scrape_chapters(2, 2, tmp_path, opener=fake_opener, sleep=lambda _: None)

    assert len(saw_tmp) == 1
    assert not (tmp_path / "chapter_0002.txt").exists()
    assert list(tmp_path.iterdir()) == []

    monkeypatch.setattr(shadowslave.os, "replace", real_replace)
    saved, skipped = scrape_chapters(2, 2, tmp_path, opener=fake_opener, sleep=lambda _: None)
    assert (saved, skipped) == (1, 0)
    assert [p.name for p in tmp_path.iterdir()] == ["chapter_0002.txt"]


def test_parse_chapter_allows_blockquote_h3_and_br():
    html = _sample_html(
        5,
        """
        <h3>Part I: Before the Storm</h3>
        <p>First line<br/>continued here.</p>
        <br>
        <blockquote>Direct quoted note<br>with <em>emphasis</em>.</blockquote>
        <blockquote>
            <p>Quoted paragraph one.</p>
            <hr>
            <p>Quoted paragraph two.</p>
        </blockquote>
        <div class="chapter-source-note">Source note ignored</div>
        """,
    )
    parsed = parse_chapter(html, 5)
    assert parsed == (
        "Chapter 5: Dawn Watch\n\n"
        "Part I: Before the Storm\n\n"
        "First line continued here.\n\n"
        "Direct quoted note with emphasis.\n\n"
        "Quoted paragraph one.\n\n"
        "* * *\n\n"
        "Quoted paragraph two.\n"
    )


def test_parse_chapter_still_rejects_unexpected_elements():
    html = _sample_html(6, "<p>Good paragraph.</p><script>alert(1)</script>")
    with pytest.raises(ValueError, match="unexpected content element script"):
        parse_chapter(html, 6)

    nested_bad = _sample_html(6, "<blockquote><p>Ok</p><table><tr><td>bad</td></tr></table></blockquote>")
    with pytest.raises(ValueError, match="unexpected content element table"):
        parse_chapter(nested_bad, 6)
