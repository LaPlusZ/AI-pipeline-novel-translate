import re
from pathlib import Path

from bs4 import BeautifulSoup
from ebooklib import ITEM_DOCUMENT, epub


def paragraphs(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"\n\s*\n", text.replace("\r\n", "\n")) if part.strip()]


def parse_txt(path: Path) -> list[tuple[str, list[str]]]:
    text = path.read_text(encoding="utf-8-sig")
    marker = re.compile(r"(?im)^\s*(chapter\s+\d+[^\n]*)\s*$")
    matches = list(marker.finditer(text))
    if not matches:
        return [(path.stem, paragraphs(text))]
    if text[:matches[0].start()].strip():
        raise ValueError("Text before first chapter marker; split or remove the preface explicitly")
    return [(match.group(1).strip(), paragraphs(text[match.end():matches[i + 1].start() if i + 1 < len(matches) else None])) for i, match in enumerate(matches)]


def parse_epub(path: Path) -> list[tuple[str, list[str]]]:
    book = epub.read_epub(str(path))
    output = []
    for item_id, _ in book.spine:
        item = book.get_item_with_id(item_id)
        if item is None or item.get_type() != ITEM_DOCUMENT:
            raise ValueError(f"Unsupported EPUB spine item: {item_id}")
        soup = BeautifulSoup(item.get_content(), "html.parser")
        for tag in soup(["script", "style", "nav"]):
            tag.decompose()
        body = soup.body or soup
        parts = []
        for tag in body.find_all(["h1", "h2", "h3", "p", "blockquote", "li", "hr"]):
            if tag.find_parent(["p", "blockquote", "li"]):
                continue
            value = "* * *" if tag.name == "hr" else tag.get_text(" ", strip=True)
            if value:
                parts.append(value)
        residual = BeautifulSoup(str(body), "html.parser")
        for tag in residual.find_all(["h1", "h2", "h3", "p", "blockquote", "li", "hr"]):
            tag.decompose()
        if residual.get_text(" ", strip=True):
            raise ValueError(f"EPUB text outside supported blocks: {item_id}")
        if not parts and body.get_text(" ", strip=True):
            raise ValueError(f"EPUB content has unsupported layout: {item_id}")
        if parts:
            title = item.get_name() or item_id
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

