"""Fetch public Shadow Slave chapter pages as importable TXT episodes."""

import re
import time
from pathlib import Path
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup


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
        if tag.name == "p":
            value = re.sub(r"\s+", " ", tag.get_text()).strip()
            if value:
                parts.append(value)
        elif tag.name == "hr":
            parts.append("* * *")
        elif "chapter-source-note" not in tag.get("class", []):
            raise ValueError(f"Chapter {number}: unexpected content element {tag.name}")
    if len(parts) < 2:
        raise ValueError(f"Chapter {number}: no story text found")
    if re.match(rf"^Chapter\s+{number}(?!\d)", parts[0], re.IGNORECASE):
        return "\n\n".join(parts) + "\n"
    return f"Chapter {number}\n\n" + "\n\n".join(parts) + "\n"


def scrape_chapters(start: int, end: int, output: Path) -> tuple[int, int]:
    if start < 1 or end < start:
        raise ValueError("Expected 1 <= start <= end")
    output.mkdir(parents=True, exist_ok=True)
    saved = skipped = 0
    fetched = False
    for number in range(start, end + 1):
        path = output / f"chapter_{number:04d}.txt"
        if path.exists():
            skipped += 1
            continue
        if fetched:
            time.sleep(1)
        url = f"https://shadowslave.space/chapters/{number}/"
        with urlopen(Request(url, headers={"User-Agent": "novel-translator/0.1"}), timeout=30) as response:
            chapter = parse_chapter(response.read(), number)
        with path.open("x", encoding="utf-8") as file:
            file.write(chapter)
        saved += 1
        fetched = True
    return saved, skipped
