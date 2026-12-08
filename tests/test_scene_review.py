from dataclasses import replace
from http.server import ThreadingHTTPServer
import json
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request

from http_helper import local_urlopen

import pytest
from sqlalchemy import select

from test_pipeline import FakeCloud, setup
from novel_translator.db.models import LLMUsage, Paragraph, TranslationRevision, TranslationRow
from novel_translator.llm.clients import CloudClient
from novel_translator.pipeline.orchestrator import import_book, translate_book
from novel_translator.pipeline.scene_review import check_scene
from novel_translator.review_server import make_review_handler
from novel_translator.schemas import SceneReport, SceneResolution


def prepare(tmp_path):
    settings, factory = setup(tmp_path)
    settings = replace(settings, target_tokens=1000, max_tokens=1200)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\nAlice waited quietly.\n\nShe waited silently.\n\n* * *\n\nBob entered.", encoding="utf-8")
    book = import_book(factory, path, settings)
    translate_book(factory, book, 1, 1, settings, FakeCloud())
    with factory.begin() as session:
        paragraphs = list(session.scalars(select(Paragraph).order_by(Paragraph.number)))
        for paragraph, thai in zip(paragraphs, ["อลิซรออย่างเงียบงัน", "เธอรออย่างเงียบเชียบ", "* * *", "บ็อบเข้ามา"]):
            session.get(TranslationRow, paragraph.id).text = thai
        snapshots = [{"id": p.id, "expected": session.get(TranslationRow, p.id).text} for p in paragraphs[:2]]
    return factory, book, paragraphs, {"scene": paragraphs[0].id, "paragraphs": snapshots}


class SceneClient:
    model = "fake"
    usage = (0, 0)

    def __init__(self, paragraphs):
        self.paragraphs = paragraphs
        self.calls = []
        self.findings = [{"paragraph_id": paragraphs[1].stable_id, "translation_quote": "รออย่างเงียบเชียบ",
            "category": "repetition", "confidence": "possible",
            "related": [{"paragraph_id": paragraphs[0].stable_id, "translation_quote": "รออย่างเงียบงัน"}],
            "reason": "จังหวะคำซ้ำอาจสะดุด", "suggestion": "ลดคำฟุ่มเฟือยโดยคงการรอและความเงียบ"}]
        self.decisions = [{"paragraph_id": paragraphs[1].stable_id, "accepted": True,
            "text": "เธอเฝ้ารอเงียบ ๆ", "reason": "ยังคงการรอและความเงียบตามต้นฉบับ"}]

    def review_scene(self, context):
        self.calls.append(("thai", context))
        self.usage = (10, 20)
        assert "Alice waited quietly." not in json.dumps(context)
        assert "Bob" not in json.dumps(context)
        assert len(context["drafts"]) == 2
        return SceneReport(findings=self.findings)

    def verify_scene(self, context):
        self.calls.append(("bilingual", context))
        self.usage = (30, 40)
        assert context["targets"] == [(self.paragraphs[1].stable_id, "She waited silently.")]
        assert context["scene_reference"][0]["source"] == "Alice waited quietly."
        assert "Bob entered." not in json.dumps(context)
        return SceneResolution(decisions=self.decisions)


def test_scene_two_pass_preview_and_local_api_save_history(tmp_path):
    factory, book, paragraphs, data = prepare(tmp_path)
    client = SceneClient(paragraphs)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_review_handler(factory, book, lambda: client))
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with local_urlopen(base + "/api/review/1") as response:
            chapter = json.load(response)
        assert [scene["paragraph_ids"] for scene in chapter["scenes"]] == [[p.id for p in paragraphs[:2]], [paragraphs[3].id]]
        with local_urlopen(base + "/scene.js") as response:
            assert b"setSceneChapter" in response.read()
        url = base + "/api/review/1/scene-check"
        with pytest.raises(HTTPError) as error:
            local_urlopen(Request(url, json.dumps(data).encode(), {"Content-Type": "application/json", "Origin": "https://other.example"}))
        assert error.value.code == 403
        with local_urlopen(Request(url, json.dumps(data).encode(), {"Content-Type": "application/json"})) as response:
            result = json.load(response)
        assert result["checked"] == 2
        assert (result["input_tokens"], result["output_tokens"]) == (40, 60)
        suggestion = result["suggestions"][0]
        assert suggestion["id"] == paragraphs[1].id
        with factory() as session:
            assert session.get(TranslationRow, paragraphs[1].id).text == suggestion["expected"]
            assert list(session.scalars(select(TranslationRevision))) == []
        with local_urlopen(Request(base + f"/api/review/1/{paragraphs[1].id}",
                json.dumps({"expected": suggestion["expected"], "text": suggestion["text"]}).encode(),
                {"Content-Type": "application/json"})):
            pass
        with factory() as session:
            assert session.get(TranslationRow, paragraphs[1].id).text == suggestion["text"]
            assert session.scalar(select(TranslationRevision)).previous_text == suggestion["expected"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("problem", ["quote", "related", "edit_id", "duplicate", "missing", "unchanged_english"])
def test_scene_rejects_untrusted_evidence_and_edits_without_writing(tmp_path, problem):
    factory, book, paragraphs, data = prepare(tmp_path)
    client = SceneClient(paragraphs)
    if problem == "quote":
        client.findings[0]["translation_quote"] = "คำที่ไม่มีอยู่"
    elif problem == "related":
        client.findings[0]["related"][0]["paragraph_id"] = paragraphs[3].stable_id
    elif problem == "edit_id":
        client.decisions[0]["paragraph_id"] = paragraphs[3].stable_id
    elif problem == "duplicate":
        client.decisions *= 2
    elif problem == "missing":
        client.decisions = []
    else:
        client.decisions[0]["text"] = "She waited silently."
    result = check_scene(factory, book, 1, data, lambda: client)
    if problem == "duplicate":
        assert len(result["suggestions"]) == 1
    else:
        assert result["suggestions"] == []
    with factory() as session:
        assert session.get(TranslationRow, paragraphs[1].id).text == data["paragraphs"][1]["expected"]
        assert list(session.scalars(select(TranslationRevision))) == []
        assert len(list(session.scalars(select(LLMUsage).where(LLMUsage.chunk_id.is_(None))))) == (1 if problem in ("quote", "related") else 2)


def test_scene_no_findings_skips_bilingual_pass_and_dismissed_concerns_stay_visible(tmp_path):
    factory, book, paragraphs, data = prepare(tmp_path)
    client = SceneClient(paragraphs)
    original = client.findings
    client.findings = []
    result = check_scene(factory, book, 1, data, lambda: client)
    assert not result["suggestions"] and len(client.calls) == 1
    client.findings = original
    client.decisions[0].update(accepted=False, text="", reason="คำซ้ำเป็นเจตนาของต้นฉบับ")
    result = check_scene(factory, book, 1, data, lambda: client)
    assert not result["suggestions"] and result["dismissed"][0]["reason"] == "คำซ้ำเป็นเจตนาของต้นฉบับ"


def test_scene_rejects_partial_stale_and_concurrently_changed_snapshots(tmp_path):
    factory, book, paragraphs, data = prepare(tmp_path)
    client = SceneClient(paragraphs)
    with pytest.raises(ValueError, match="entire scene"):
        check_scene(factory, book, 1, {**data, "paragraphs": data["paragraphs"][:1]}, lambda: client)
    with pytest.raises(RuntimeError):
        check_scene(factory, book, 1, {**data, "paragraphs": [{**item, "expected": "stale"} for item in data["paragraphs"]]}, lambda: client)
    assert not client.calls
    original = client.verify_scene

    def change_during_review(context):
        with factory.begin() as session:
            session.get(TranslationRow, paragraphs[0].id).text = "อลิซยืนเฝ้ารอ"
        return original(context)

    client.verify_scene = change_during_review
    with pytest.raises(RuntimeError, match="changed during review"):
        check_scene(factory, book, 1, data, lambda: client)


def test_scene_cloud_prompts_and_schemas_without_live_calls():
    client = CloudClient("dummy", "fake")
    replies = iter(['{"findings": []}', '{"decisions": []}'])
    prompts = []

    def create(**kwargs):
        prompts.append(kwargs["messages"][0]["content"])
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content=next(replies)))])

    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    assert not client.review_scene({"drafts": []}).findings
    assert not client.verify_scene({"targets": []}).decisions
    assert "whole Thai novel scene" in prompts[0]
    assert "English targets" in prompts[1]
