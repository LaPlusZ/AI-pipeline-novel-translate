import zipfile

import pytest
from ebooklib import epub

from novel_translator.ingestion.chunker import chunk_paragraphs, split_oversized_paragraph
from novel_translator.ingestion.parsers import parse_document, parse_epub, parse_input, parse_txt
from novel_translator.ingestion.shadowslave import parse_chapter


def test_shadowslave_avoids_duplicate_chapter_prefix_when_heading_starts_with_chapter(tmp_path):
    html_direct = b"""
    <article>
      <h2>Chapter 3 - New Trial</h2>
      <div class="prose"><p>First sentence.</p><hr><p>Second sentence.</p></div>
    </article>
    """
    rendered = parse_chapter(html_direct, 3)
    assert rendered == "Chapter 3 - New Trial\n\nFirst sentence.\n\n* * *\n\nSecond sentence.\n"

    html_lowercase = b"""
    <article>
      <h2>chapter 12: Silent Gate</h2>
      <div class="prose"><p>Opening line.</p></div>
    </article>
    """
    assert parse_chapter(html_lowercase, 12) == "chapter 12: Silent Gate\n\nOpening line.\n"

    # Round-trip through an episode folder must parse as a single chapter cleanly.
    folder = tmp_path / "serial"
    folder.mkdir()
    (folder / "chapter_0003.txt").write_text(rendered, encoding="utf-8")
    assert parse_input(folder) == [(3, "Chapter 3 - New Trial", ["First sentence.", "* * *", "Second sentence."])]


def test_parse_txt_chapter_header_regex_anchors_cleanly_without_swallowing_newlines(tmp_path):
    path = tmp_path / "book.txt"
    path.write_bytes(
        b"  Chapter 1 - Dawn  \r\n\r\n\r\nFirst paragraph.\r\n\r\n"
        b"Chapter\r\n2 should not split across lines.\r\n\r\n"
        b"\tChapter 2 - Dusk\t\r\n\r\nSecond paragraph.\r\n"
    )
    parsed = parse_txt(path)
    assert parsed == [
        ("Chapter 1 - Dawn", ["First paragraph.", "Chapter\n2 should not split across lines."]),
        ("Chapter 2 - Dusk", ["Second paragraph."]),
    ]


def test_parse_input_single_episode_folder_keeps_mid_chapter_prose_starting_with_chapter(tmp_path):
    folder = tmp_path / "webnovel"
    folder.mkdir()
    (folder / "chapter_0001.txt").write_text(
        "Chapter 1 - The Archive\n\n"
        "She opened the dusty ledger.\n\n"
        "Chapter 2 was torn out of the binding.\n\n"
        "Only a faint note remained.",
        encoding="utf-8-sig",
    )
    (folder / "chapter_0002.txt").write_text(
        "He walked down the hall without a heading.\n\n"
        "Chapter 99 was scribbled on the stone door.",
        encoding="utf-8",
    )
    episodes = parse_input(folder)
    assert episodes == [
        (
            1,
            "Chapter 1 - The Archive",
            [
                "She opened the dusty ledger.",
                "Chapter 2 was torn out of the binding.",
                "Only a faint note remained.",
            ],
        ),
        (
            2,
            "chapter_0002",
            [
                "He walked down the hall without a heading.",
                "Chapter 99 was scribbled on the stone door.",
            ],
        ),
    ]


def test_parse_input_episode_folder_still_validates_mismatched_and_empty_chapters(tmp_path):
    mismatch = tmp_path / "mismatch"
    mismatch.mkdir()
    (mismatch / "chapter_0001.txt").write_text("Chapter 2\n\nWrong chapter number.", encoding="utf-8")
    with pytest.raises(ValueError, match="does not match filename"):
        parse_input(mismatch)

    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "chapter_0001.txt").write_text("Chapter 1\n\n   ", encoding="utf-8")
    with pytest.raises(ValueError, match="Expected one nonempty chapter"):
        parse_input(empty)


def _write_epub(tmp_path, name: str, items: list[tuple[str, str, str]]) -> str:
    book = epub.EpubBook()
    book.set_identifier("test-id")
    book.set_title("Test Book")
    book.set_language("en")
    spine = []
    raw_by_name = {}
    for title, file_name, html in items:
        doc = epub.EpubHtml(title=title, file_name=file_name, content="<p>placeholder</p>")
        book.add_item(doc)
        spine.append(doc)
        raw_by_name[f"EPUB/{file_name}"] = html.encode("utf-8")
    book.add_item(epub.EpubNcx())
    book.spine = spine
    raw_path = tmp_path / f"raw_{name}"
    epub.write_epub(str(raw_path), book)
    # Replace ebooklib-rewritten XHTML entries with the exact raw XHTML fixtures
    # (ebooklib strips <head><title> and bare body text during write_epub).
    path = tmp_path / name
    with zipfile.ZipFile(raw_path, "r") as zin, zipfile.ZipFile(path, "w") as zout:
        for info in zin.infolist():
            data = raw_by_name.get(info.filename, zin.read(info.filename))
            zout.writestr(info, data)
    return path


def test_parse_epub_extracts_real_titles_and_supports_webnovel_layouts(tmp_path):
    path = _write_epub(
        tmp_path,
        "webnovel.epub",
        [
            (
                "Ignored Doc Title",
                "ch1.xhtml",
                """<html><head><title>Head Title</title></head><body>
                <!-- HTML comment should be ignored -->
                <div class="chapter">
                  <h1>Chapter 1: <em>Dawn</em></h1>
                  <div class="body">
                    <div>First leaf div with <strong>emphasis</strong>.</div>
                    <div>Second leaf div.<br/><br/>Third block after breaks.</div>
                  </div>
                </div>
                </body></html>""",
            ),
            (
                "Ignored Title 2",
                "ch2.xhtml",
                """<html><head><title>Fallback Head</title></head><body>
                <h2>Chapter 2: Echoes</h2>
                <h4>Section IV</h4>
                <h5>Subsection</h5>
                <h6>Footnote Heading</h6>
                <blockquote><p>Quoted paragraph one.</p><p>Quoted paragraph two.</p></blockquote>
                <blockquote>Direct quote line one.<br/>Direct quote line two.</blockquote>
                <hr/>
                <p>Closing line.</p>
                </body></html>""",
            ),
            (
                "Prologue From Title",
                "ch3.xhtml",
                """<html><head><title>Prologue From Title</title></head><body>
                Bare line one.<br/>Bare line two.<br/><br/>Bare line three.
                </body></html>""",
            ),
            (
                "",
                "ch4.xhtml",
                """<html><head><title>   </title></head><body><p>Untitled chapter body.</p></body></html>""",
            ),
        ],
    )
    chapters = parse_epub(path)
    assert chapters == [
        (
            "Chapter 1: Dawn",
            [
                "Chapter 1: Dawn",
                "First leaf div with emphasis.",
                "Second leaf div.",
                "Third block after breaks.",
            ],
        ),
        (
            "Chapter 2: Echoes",
            [
                "Chapter 2: Echoes",
                "Section IV",
                "Subsection",
                "Footnote Heading",
                "Quoted paragraph one.",
                "Quoted paragraph two.",
                "Direct quote line one.",
                "Direct quote line two.",
                "* * *",
                "Closing line.",
            ],
        ),
        (
            "Prologue From Title",
            ["Bare line one.", "Bare line two.", "Bare line three."],
        ),
        (
            "ch4.xhtml",
            ["Untitled chapter body."],
        ),
    ]
    assert parse_document(path) == chapters


def test_split_oversized_paragraph_sentence_newline_and_whitespace_boundaries():
    word_count = lambda s: len(s.split())

    sentences = 'First sentence here. "Second sentence!" Third sentence? Fourth sentence ends.'
    parts = split_oversized_paragraph(sentences, maximum=6, count=word_count)
    assert parts == [
        'First sentence here. "Second sentence!"',
        "Third sentence? Fourth sentence ends.",
    ]
    assert all(word_count(p) <= 6 for p in parts)

    multiline = "Alpha one two\nBravo three four\nCharlie five six"
    line_parts = split_oversized_paragraph(multiline, maximum=4, count=word_count)
    assert line_parts == ["Alpha one two", "Bravo three four", "Charlie five six"]

    run_on = " ".join(f"w{i}" for i in range(1, 10))
    word_parts = split_oversized_paragraph(run_on, maximum=4, count=word_count)
    assert word_parts == ["w1 w2 w3 w4", "w5 w6 w7 w8", "w9"]

    with pytest.raises(ValueError, match="Cannot split"):
        split_oversized_paragraph("unsplittable", maximum=2, count=lambda _: 5)


def test_chunk_paragraphs_diagnostics_and_opt_in_oversized_splitting():
    word_count = lambda s: len(s.split())
    long_para = "One two three. Four five six! Seven eight nine?"

    # Default mode preserves ValueError and includes chapter/paragraph/token diagnostics.
    with pytest.raises(ValueError) as exc_info:
        chunk_paragraphs([("b1-c7-p1", "ok"), ("b1-c7-p2", long_para)], target=4, maximum=5, count=word_count)
    msg = str(exc_info.value)
    assert "exceeds" in msg
    assert "chapter=7" in msg
    assert "paragraph_index=2" in msg
    assert "estimated_tokens=9" in msg
    assert "max_tokens=5" in msg

    # Explicit chapter parameter overrides inferred chapter.
    with pytest.raises(ValueError, match=r"chapter=12.*paragraph_index=1.*estimated_tokens=9.*max_tokens=5"):
        chunk_paragraphs([("p1", long_para)], target=4, maximum=5, count=word_count, chapter=12)

    # Opt-in splitting cleanly splits oversized paragraphs into bounded chunks.
    chunks = chunk_paragraphs(
        [("p1", "Short."), ("p2", long_para), ("p3", "Tail.")],
        target=4,
        maximum=5,
        count=word_count,
        split_oversized=True,
    )
    assert all(sum(word_count(text) for _, text in chunk) <= 5 for chunk in chunks)
    flat = [item for chunk in chunks for item in chunk]
    assert flat == [
        ("p1", "Short."),
        ("p2#p1", "One two three."),
        ("p2#p2", "Four five six!"),
        ("p2#p3", "Seven eight nine?"),
        ("p3", "Tail."),
    ]
