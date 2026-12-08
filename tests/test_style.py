import json
from http.server import ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request

from http_helper import local_urlopen

import pytest

from novel_translator.db.models import Book
from novel_translator.db.session import session_factory
from novel_translator.llm.clients import CloudClient
from novel_translator.memory.context import build_context
from novel_translator.memory.style import get_style, save_style
from novel_translator.review_server import make_review_handler


def books(tmp_path):
    factory = session_factory(f"sqlite:///{(tmp_path / 'style.db').as_posix()}")
    with factory.begin() as session:
        session.add_all([Book(id=i, title=str(i), source_path=str(i), source_hash=str(i)) for i in (1, 2)])
    return factory


def test_style_validation_isolation_and_stale_updates(tmp_path):
    factory = books(tmp_path)
    data = {"guide": "บรรยายกระชับ รักษามุกประชด", "examples": [{"source": "He paused.", "thai": "เขาชะงัก"}], "version": 0}
    saved = save_style(factory, 1, data)
    assert saved["version"] == 1
    with pytest.raises(RuntimeError):
        save_style(factory, 1, data)
    with pytest.raises(RuntimeError):
        save_style(factory, 1, {**data, "version": 9})
    for change in ({"examples": data["examples"] * 6}, {"guide": "x" * 2001},
                   {"examples": [{"source": "", "thai": "ไทย"}]}, {"version": True}, {"examples": ["bad"]}):
        with pytest.raises(ValueError):
            save_style(factory, 1, {**saved, **change})
    with factory() as session:
        assert get_style(session, 1) == saved
        assert get_style(session, 2)["examples"] == []
        context = build_context(session, 1, 1, [("p1", "He paused.")], [], [], 1)
        assert context["style"] == saved  # Approved style survives reference trimming.
        assert "style" not in build_context(session, 2, 1, [("p1", "He paused.")], [], [], 1)
    save_style(factory, 1, {"guide": "", "examples": [], "version": 1})
    with factory() as session:
        assert "style" not in build_context(session, 1, 1, [("p1", "He paused.")], [], [], 1000)


def test_style_api_requires_local_origin_and_roundtrips(tmp_path):
    factory = books(tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_review_handler(factory, 1))
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with local_urlopen(base + "/api/style") as response:
            data = json.load(response)
        data["guide"] = "บทสนทนาเป็นธรรมชาติ"
        body = json.dumps(data).encode()
        with pytest.raises(HTTPError) as error:
            local_urlopen(Request(base + "/api/style", body, {"Content-Type": "application/json", "Origin": "https://evil.example"}))
        assert error.value.code == 403
        with local_urlopen(Request(base + "/api/style", body, {"Content-Type": "application/json"})) as response:
            assert json.load(response)["version"] == 1
        with local_urlopen(base + "/api/style") as response:
            assert json.load(response)["guide"] == data["guide"]
        with local_urlopen(base + "/style.js") as response:
            assert response.status == 200
        with pytest.raises(HTTPError) as error:
            local_urlopen(Request(base + "/api/style", body, {"Content-Type": "application/json"}))
        assert error.value.code == 409
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_approved_style_reaches_cloud_prompt_without_live_calls(tmp_path):
    factory = books(tmp_path)
    save_style(factory, 1, {"guide": "กระชับ", "examples": [{"source": "He paused.", "thai": "เขาชะงัก"}], "version": 0})
    with factory() as session:
        context = build_context(session, 1, 1, [("p1", "He paused.")], [], [], 1600)
    client = CloudClient("dummy", "fake")
    def create(**kwargs):
        assert "Meaning, facts" in kwargs["messages"][0]["content"]
        assert json.loads(kwargs["messages"][1]["content"])["style"]["guide"] == "กระชับ"
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"paragraphs": [{"paragraph_id": "p1", "text": "เขาชะงัก"}]})))])
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    assert client.translate(context).paragraphs[0].text == "เขาชะงัก"
