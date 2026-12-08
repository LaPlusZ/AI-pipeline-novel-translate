from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from novel_translator.reader_server import make_handler


def test_reader_server_enforces_local_host_and_nosniff(tmp_path):
    (tmp_path / "chapter_0001.txt").write_text("บทที่ 1\n\nเนื้อหาทดสอบ", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("private", encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(tmp_path))
    thread = Thread(target=server.serve_forever)
    thread.start()
    opener = build_opener(ProxyHandler({}))
    try:
        port = server.server_port
        base = f"http://127.0.0.1:{port}"

        for host in (f"127.0.0.1:{port}", f"localhost:{port}"):
            for path in ("/", "/api/chapters.json", "/api/chapter/1.txt"):
                with opener.open(Request(base + path, headers={"Host": host})) as response:
                    assert response.status == 200
                    assert response.headers.get("X-Content-Type-Options") == "nosniff"
                    assert response.headers.get("Cache-Control") == "no-store"

        for bad_host in (f"evil.example:{port}", "evil.example", f"127.0.0.1:{port + 1}"):
            for path in ("/", "/api/chapters.json", "/api/chapter/1.txt"):
                with pytest.raises(HTTPError) as error:
                    opener.open(Request(base + path, headers={"Host": bad_host}))
                assert error.value.code == 403
                assert error.value.headers.get("X-Content-Type-Options") == "nosniff"

        with pytest.raises(HTTPError) as error:
            opener.open(Request(base + "/api/chapter/../secret.txt", headers={"Host": f"127.0.0.1:{port}"}))
        assert error.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
