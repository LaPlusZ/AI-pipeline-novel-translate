"""Local web reader for exported chapter TXT files."""

import json
import re
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


STATIC = Path(__file__).with_name("static")
CHAPTER = re.compile(r"chapter_(\d+)\.txt")
SECTIONS = Path("config/reader_sections.json")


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


def make_handler(folder: Path, sections_path: Path = SECTIONS):
    folder = folder.resolve()
    definitions = json.loads(sections_path.read_text(encoding="utf-8")).get(folder.name, []) if sections_path.exists() else []

    class ReaderHandler(BaseHTTPRequestHandler):
        def send_content(self, content: bytes, content_type: str, status: int = 200):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            path = urlsplit(self.path).path
            static = {"/": ("reader.html", "text/html"), "/reader.css": ("reader.css", "text/css"),
                      "/reader.js": ("reader.js", "text/javascript")}
            if path in static:
                name, content_type = static[path]
                self.send_content((STATIC / name).read_bytes(), content_type + "; charset=utf-8")
            elif path == "/api/chapters":
                numbers = sorted(int(match.group(1)) for item in folder.iterdir()
                                 if item.is_file() and (match := CHAPTER.fullmatch(item.name)))
                try:
                    sections = group_chapters(numbers, definitions)
                except ValueError as error:
                    self.send_content(str(error).encode("utf-8"), "text/plain; charset=utf-8", 400)
                    return
                data = json.dumps({"book": folder.name, "chapters": numbers,
                                   "sections": sections}, ensure_ascii=False).encode("utf-8")
                self.send_content(data, "application/json; charset=utf-8")
            elif match := re.fullmatch(r"/api/chapter/(\d+)", path):
                chapter = folder / f"chapter_{int(match.group(1)):04d}.txt"
                if chapter.is_file():
                    self.send_content(chapter.read_bytes(), "text/plain; charset=utf-8")
                else:
                    self.send_content(b"Chapter not found", "text/plain; charset=utf-8", 404)
            else:
                self.send_content(b"Not found", "text/plain; charset=utf-8", 404)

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
