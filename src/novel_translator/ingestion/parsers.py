import re
from pathlib import Path

from bs4 import BeautifulSoup, Comment, Declaration, Doctype, NavigableString, PageElement, ProcessingInstruction, Tag
from ebooklib import ITEM_DOCUMENT, epub

_CHAPTER_HEADER_RE = re.compile(r"(?im)^[ \t]*(chapter[^\S\r\n]+\d+[^\r\n]*)[ \t]*$")
_CHAPTER_NUMBER_RE = re.compile(r"(?i)^chapter[^\S\r\n]+(\d+)(?!\d)")
_SKIPPED_STRINGS = (Comment, Declaration, Doctype, ProcessingInstruction)
_EPUB_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "dd", "div", "dl", "dt",
    "figcaption", "figure", "footer", "h1", "h2", "h3", "h4", "h5", "h6",
    "header", "li", "main", "ol", "p", "pre", "section", "table", "tbody",
    "td", "tfoot", "th", "thead", "tr", "ul",
}


def paragraphs(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"\n\s*\n", text.replace("\r\n", "\n")) if part.strip()]


def parse_txt(path: Path) -> list[tuple[str, list[str]]]:
    text = path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    matches = list(_CHAPTER_HEADER_RE.finditer(text))
    if not matches:
        return [(path.stem, paragraphs(text))]
    if text[:matches[0].start()].strip():
        raise ValueError("Text before first chapter marker; split or remove the preface explicitly")
    return [
        (
            match.group(1).strip(),
            paragraphs(text[match.end():matches[i + 1].start() if i + 1 < len(matches) else None]),
        )
        for i, match in enumerate(matches)
    ]


def _parse_episode_txt(path: Path, expected_number: int) -> tuple[str, list[str]]:
    if expected_number < 1:
        raise ValueError(f"Expected one nonempty chapter in {path.name}")
    text = path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    stripped = text.lstrip(" \t\n")
    if not stripped:
        raise ValueError(f"Expected one nonempty chapter in {path.name}")
    first_line, _, rest = stripped.partition("\n")
    header_match = _CHAPTER_HEADER_RE.fullmatch(first_line)
    if header_match:
        title = header_match.group(1).strip()
        num_match = _CHAPTER_NUMBER_RE.match(title)
        if num_match and int(num_match.group(1)) != expected_number:
            raise ValueError(f"Chapter marker does not match filename: {path.name}")
        parts = paragraphs(rest)
    else:
        title = path.stem
        parts = paragraphs(text)
    if not parts:
        raise ValueError(f"Expected one nonempty chapter in {path.name}")
    return title, parts


def _extract_epub_parts(root: Tag) -> list[str]:
    parts: list[str] = []
    inline_buf: list[str] = []

    def flush() -> None:
        if not inline_buf:
            return
        value = re.sub(r"\s+", " ", "".join(inline_buf)).strip()
        inline_buf.clear()
        if value:
            parts.append(value)

    def walk(node: PageElement) -> None:
        if isinstance(node, _SKIPPED_STRINGS):
            return
        if isinstance(node, NavigableString):
            inline_buf.append(str(node))
            return
        if not isinstance(node, Tag):
            return
        name = (node.name or "").lower()
        if name == "hr":
            flush()
            parts.append("* * *")
            return
        if name == "br":
            flush()
            return
        if name in _EPUB_BLOCK_TAGS:
            flush()
            for child in node.children:
                walk(child)
            flush()
            return
        for child in node.children:
            walk(child)

    for child in root.children:
        walk(child)
    flush()
    return parts


def _epub_chapter_title(soup: BeautifulSoup, body: Tag, fallback: str) -> str:
    for tag_name in ("h1", "h2"):
        for tag in body.find_all(tag_name):
            value = " ".join(_extract_epub_parts(tag)).strip()
            if value:
                return value
    title_tag = soup.find("title")
    if title_tag is not None:
        value = " ".join(_extract_epub_parts(title_tag)).strip()
        if value:
            return value
    return fallback


def parse_epub(path: Path) -> list[tuple[str, list[str]]]:
    book = epub.read_epub(str(path))
    output = []
    for item_id, _ in book.spine:
        item = book.get_item_with_id(item_id)
        if item is None or item.get_type() != ITEM_DOCUMENT:
            raise ValueError(f"Unsupported EPUB spine item: {item_id}")
        raw_html = getattr(item, "content", None) or item.get_content()
        soup = BeautifulSoup(raw_html, "html.parser")
        for tag in soup(["script", "style", "nav"]):
            tag.decompose()
        body = soup.body or soup
        parts = _extract_epub_parts(body)
        if not parts and body.get_text(" ", strip=True):
            raise ValueError(f"EPUB content has unsupported layout: {item_id}")
        if parts:
            title = _epub_chapter_title(soup, body, item.get_name() or item_id)
            output.append((title, parts))
    if not output:
        raise ValueError("EPUB contains no readable chapters")
    return output


def parse_document(path: Path) -> list[tuple[str, list[str]]]:
    if path.suffix.lower() == ".txt":
        return parse_txt(path)
    if path.suffix.lower() == ".epub":
        return parse_epub(path)
    raise ValueError(f"Unsupported format: {path.suffix}")


def parse_input(path: Path) -> list[tuple[int, str, list[str]]]:
    """A file is a book; a directory of numbered TXT files is one serial book."""
    if not path.is_dir():
        return [(number, title, parts) for number, (title, parts) in enumerate(parse_document(path), 1)]
    episodes = []
    for item in path.iterdir():
        if item.name == ".gitkeep":
            continue
        match = re.fullmatch(r"chapter[_ -]0*(\d+)(?:[_ -].*)?\.txt", item.name, re.IGNORECASE)
        if not item.is_file() or not match:
            raise ValueError(f"Unsupported episode entry: {item.name}; use chapter_0001.txt")
        number = int(match.group(1))
        title, parts = _parse_episode_txt(item, number)
        episodes.append((number, title, parts))
    episodes.sort(key=lambda episode: episode[0])
    numbers = [number for number, _, _ in episodes]
    if not numbers or numbers != list(range(numbers[0], numbers[-1] + 1)):
        raise ValueError("Episode folder must contain consecutive numbered chapters")
    return episodes

