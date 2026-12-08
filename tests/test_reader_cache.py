import json
import os
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.request import ProxyHandler, Request, build_opener

from novel_translator import reader_server


def test_chapter_index_caches_by_mtime_and_invalidates_on_changes(tmp_path, monkeypatch):
    ch1 = tmp_path / "chapter_0001.txt"
    ch2 = tmp_path / "chapter_0002.txt"
    ch1.write_text("บทที่ 1: รุ่งอรุณ\n\nเนื้อหาตอนหนึ่ง", encoding="utf-8")
    ch2.write_text("บทที่ 2: สายลม\n\nเนื้อหาตอนสอง", encoding="utf-8")
    sections_file = tmp_path / "sections.json"

    reads = []
    original_reader = reader_server._read_chapter_title

    def spy_read(path, number):
        reads.append((path.name, number))
        return original_reader(path, number)

    monkeypatch.setattr(reader_server, "_read_chapter_title", spy_read)

    first = reader_server.chapter_index(tmp_path, sections_path=sections_file)
    assert first["chapters"] == [1, 2]
    assert first["titles"]["1"]["title"] == "รุ่งอรุณ"
    assert first["titles"]["2"]["title"] == "สายลม"
    assert len(reads) == 2

    # Mutating the returned dict must not poison the cache.
    first["chapters"].append(999)
    first["titles"]["1"]["title"] = "corrupted"

    # Second call hits cache and opens zero chapter files.
    second = reader_server.chapter_index(tmp_path, sections_path=sections_file)
    assert second["chapters"] == [1, 2]
    assert second["titles"]["1"]["title"] == "รุ่งอรุณ"
    assert len(reads) == 2

    # Adding a new chapter immediately invalidates the cache.
    ch3 = tmp_path / "chapter_0003.txt"
    ch3.write_text("บทที่ 3: เส้นทางใหม่\n\nเนื้อหาตอนสาม", encoding="utf-8")
    third = reader_server.chapter_index(tmp_path, sections_path=sections_file)
    assert third["chapters"] == [1, 2, 3]
    assert third["titles"]["3"]["title"] == "เส้นทางใหม่"
    assert len(reads) == 5

    # Modifying an existing chapter invalidates the cache (bump mtime_ns explicitly for coarse FS).
    old_stat = ch2.stat()
    ch2.write_text("บทที่ 2: พายุใหญ่\n\nเนื้อหาตอนสองแก้ไขแล้ว", encoding="utf-8")
    os.utime(ch2, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000))
    fourth = reader_server.chapter_index(tmp_path, sections_path=sections_file)
    assert fourth["titles"]["2"]["title"] == "พายุใหญ่"
    assert len(reads) == 8

    # Deleting a chapter invalidates the cache.
    ch1.unlink()
    fifth = reader_server.chapter_index(tmp_path, sections_path=sections_file)
    assert fifth["chapters"] == [2, 3]
    assert "1" not in fifth["titles"]
    assert len(reads) == 10

    # Updating sections_path invalidates the cache.
    sections_file.write_text(
        json.dumps({tmp_path.name: [{"title": "ภาคแรก", "start": 2, "end": 3}]}),
        encoding="utf-8",
    )
    sixth = reader_server.chapter_index(tmp_path, sections_path=sections_file)
    assert sixth["sections"] == [{"id": "2-3", "title": "ภาคแรก", "chapters": [2, 3]}]


def test_chapters_json_endpoint_reuses_index_cache(tmp_path, monkeypatch):
    (tmp_path / "chapter_0001.txt").write_text("บทที่ 1: จุดเริ่มต้น\n\nข้อความ", encoding="utf-8")
    sections_file = tmp_path / "sections.json"

    reads = []
    original_reader = reader_server._read_chapter_title

    def spy_read(path, number):
        reads.append(number)
        return original_reader(path, number)

    monkeypatch.setattr(reader_server, "_read_chapter_title", spy_read)

    server = ThreadingHTTPServer(("127.0.0.1", 0), reader_server.make_handler(tmp_path, sections_file))
    thread = Thread(target=server.serve_forever)
    thread.start()
    opener = build_opener(ProxyHandler({}))
    try:
        port = server.server_port
        url = f"http://127.0.0.1:{port}/api/chapters.json"
        req = Request(url, headers={"Host": f"127.0.0.1:{port}"})

        with opener.open(req) as resp1:
            body1 = json.loads(resp1.read().decode("utf-8"))
        with opener.open(req) as resp2:
            body2 = json.loads(resp2.read().decode("utf-8"))

        assert body1 == body2
        assert body1["chapters"] == [1]
        assert len(reads) == 1

        # Add chapter 2 -> endpoint immediately serves updated list.
        (tmp_path / "chapter_0002.txt").write_text("บทที่ 2: การเดินทาง\n\nข้อความ", encoding="utf-8")
        with opener.open(req) as resp3:
            body3 = json.loads(resp3.read().decode("utf-8"))
        assert body3["chapters"] == [1, 2]
        assert body3["titles"]["2"]["title"] == "การเดินทาง"
        assert len(reads) == 3
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
