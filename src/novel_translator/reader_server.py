"""Local web reader for exported chapter TXT files."""

import json
import os
import re
import shutil
import threading
import webbrowser
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from novel_translator.http_base import LocalHTTPHandler


STATIC = Path(__file__).with_name("static")
CHAPTER = re.compile(r"chapter_(\d+)\.txt")
SECTIONS = Path("config/reader_sections.json")
_PACKAGE_SECTIONS = Path(__file__).resolve().parents[2] / "config" / "reader_sections.json"
_INDEX_CACHE_LOCK = threading.Lock()
_INDEX_CACHE: dict[tuple[Path, Path], tuple[tuple, dict]] = {}


def resolve_sections_path(sections_path: Path | None = None) -> Path:
    """Resolve reader_sections.json from CWD first, falling back to repo config."""
    candidate = SECTIONS if sections_path is None else sections_path
    if candidate == SECTIONS and not candidate.is_file() and _PACKAGE_SECTIONS.is_file():
        return _PACKAGE_SECTIONS
    return candidate


def group_chapters(numbers: list[int], definitions: list[dict]) -> list[dict]:
    sections = []
    assigned = set()
    for index, section in enumerate(definitions):
        title, start, end = section["title"], section["start"], section["end"]
        if (not isinstance(title, str) or not title.strip() or type(start) is not int
                or type(end) is not int or start < 1 or end < start):
            raise ValueError(f"Invalid reader section {index + 1}: title must be text; start and end must be numbers without quotes")
        members = [number for number in numbers if start <= number <= end]
        if assigned.intersection(members):
            raise ValueError(f"Reader section {index + 1} overlaps an earlier section")
        assigned.update(members)
        if members:
            sections.append({"id": f"{start}-{end}", "title": title.strip(), "chapters": members})
    remaining = [number for number in numbers if number not in assigned]
    if remaining:
        sections.append({"id": "unassigned", "title": "ยังไม่จัดบท", "chapters": remaining})
    return sections


def chapter_numbers(folder: Path) -> list[int]:
    return sorted(int(match.group(1)) for item in folder.iterdir()
                  if item.is_file() and (match := CHAPTER.fullmatch(item.name)))


def _chapter_snapshot(folder: Path) -> tuple[list[tuple[int, str]], tuple[tuple[str, int, int], ...]]:
    entries: list[tuple[int, str, int, int]] = []
    with os.scandir(folder) as it:
        for entry in it:
            if not entry.is_file():
                continue
            match = CHAPTER.fullmatch(entry.name)
            if not match:
                continue
            stat = entry.stat()
            entries.append((int(match.group(1)), entry.name, stat.st_mtime_ns, stat.st_size))
    entries.sort(key=lambda item: (item[0], item[1]))
    chapters = [(item[0], item[1]) for item in entries]
    snapshot = tuple((item[1], item[2], item[3]) for item in entries)
    return chapters, snapshot


def _sections_snapshot(sections_path: Path) -> tuple[bool, int, int]:
    try:
        stat = sections_path.stat()
        return (True, stat.st_mtime_ns, stat.st_size)
    except FileNotFoundError:
        return (False, 0, 0)


def _clone_index(index: dict) -> dict:
    return {
        "book": index["book"],
        "chapters": list(index["chapters"]),
        "sections": [{**section, "chapters": list(section["chapters"])} for section in index["sections"]],
        "titles": {key: dict(value) for key, value in index["titles"].items()},
    }


def _read_chapter_title(path: Path, number: int) -> dict | None:
    with path.open(encoding="utf-8-sig") as chapter:
        lines = (line.strip() for _, line in zip(range(8), chapter))
        first = next((line for line in lines if line and not re.fullmatch(r"บทที่\s*\d+", line)), "")
    title = re.split(r":\s*|\s+[—–-]\s+", first)[-1].strip()
    if (len(first) <= 200 and title != first
            and re.search(rf"บทที่\s*{number}(?!\d)", first)):
        return {"title": title, "line": first}
    return None


def chapter_index(folder: Path, sections_path: Path = SECTIONS) -> dict:
    sections_path = resolve_sections_path(sections_path)
    folder_key = folder.resolve()
    sections_key = sections_path.resolve()
    chapters_meta, files_snapshot = _chapter_snapshot(folder)
    sec_snapshot = _sections_snapshot(sections_path)
    snapshot = (files_snapshot, sec_snapshot)
    cache_key = (folder_key, sections_key)

    with _INDEX_CACHE_LOCK:
        cached = _INDEX_CACHE.get(cache_key)
        if cached is not None and cached[0] == snapshot:
            return _clone_index(cached[1])

    definitions = (
        json.loads(sections_path.read_text(encoding="utf-8")).get(folder.name, [])
        if sec_snapshot[0]
        else []
    )
    numbers = [number for number, _ in chapters_meta]
    titles = {}
    for number, filename in chapters_meta:
        parsed = _read_chapter_title(folder / filename, number)
        if parsed is not None:
            titles[str(number)] = parsed

    result = {
        "book": folder.name,
        "chapters": numbers,
        "sections": group_chapters(numbers, definitions),
        "titles": titles,
    }
    with _INDEX_CACHE_LOCK:
        _INDEX_CACHE[cache_key] = (snapshot, result)
    return _clone_index(result)


def build_reader_site(folder: Path, output: Path = Path("data/output/reader_site")) -> int:
    folder = folder.resolve()
    output = output.resolve()
    if not folder.is_dir():
        raise ValueError(f"Export folder not found: {folder}")
    if output == folder or folder in output.parents or output in folder.parents:
        raise ValueError("Reader site output must be outside the chapter folder")
    index = chapter_index(folder)
    if not index["chapters"]:
        raise ValueError(f"No exported chapters found: {folder}")
    output.mkdir(parents=True, exist_ok=True)
    for source, name in (("reader.html", "index.html"), ("reader.css", "reader.css"), ("reader.js", "reader.js")):
        shutil.copyfile(STATIC / source, output / name)
    api = output / "api"
    chapter_output = api / "chapter"
    chapter_output.mkdir(parents=True, exist_ok=True)
    for old in chapter_output.iterdir():
        if old.is_file() and re.fullmatch(r"\d+\.txt", old.name):
            old.unlink()
    (api / "chapters.json").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    for number in index["chapters"]:
        shutil.copyfile(folder / f"chapter_{number:04d}.txt", chapter_output / f"{number}.txt")
    return len(index["chapters"])


def make_handler(folder: Path, sections_path: Path = SECTIONS):
    folder = folder.resolve()

    class ReaderHandler(LocalHTTPHandler):
        def do_GET(self):
            if not self.is_local_request():
                self.send_text(403, "Local browser only")
                return
            path = urlsplit(self.path).path
            static = {"/": ("reader.html", "text/html"), "/reader.css": ("reader.css", "text/css"),
                      "/reader.js": ("reader.js", "text/javascript")}
            if path in static:
                name, content_type = static[path]
                self.send_bytes(200, (STATIC / name).read_bytes(), content_type)
            elif path == "/api/chapters.json":
                try:
                    index = chapter_index(folder, sections_path)
                except ValueError as error:
                    self.send_text(400, str(error))
                    return
                self.send_json(200, index)
            elif match := re.fullmatch(r"/api/chapter/(\d+)\.txt", path):
                chapter = folder / f"chapter_{int(match.group(1)):04d}.txt"
                if chapter.is_file():
                    self.send_bytes(200, chapter.read_bytes(), "text/plain")
                else:
                    self.send_text(404, "Chapter not found")
            else:
                self.send_text(404, "Not found")

    return ReaderHandler


def serve_reader(folder: Path, port: int = 8765):
    if not folder.is_dir():
        raise ValueError(f"Export folder not found: {folder}")
    with ThreadingHTTPServer(("127.0.0.1", port), make_handler(folder)) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Reader: {url} (Ctrl+C to stop)")
        webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
