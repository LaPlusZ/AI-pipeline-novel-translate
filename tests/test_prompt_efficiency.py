from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace

from sqlalchemy import select

from test_pipeline import FakeCloud, setup
from novel_translator.db.models import Character, Paragraph, TranslationRow
from novel_translator.llm.clients import CloudClient
from novel_translator.memory.style import save_style
from novel_translator.memory.voice import write_voice
from novel_translator.pipeline import scene_review
from novel_translator.pipeline.orchestrator import import_book, translate_book
from novel_translator.pipeline.repair import translate_with_repairs
from novel_translator.schemas import SceneReport, SceneResolution, TranslationResponse


def _completion(payload: dict):
    return SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))],
    )


def _ollama_reply(payload: dict):
    return SimpleNamespace(
        message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)),
        prompt_eval_count=10,
        eval_count=5,
    )


def _rich_context():
    return {
        "targets": [("p1", "Rain smiled at Sunny."), ("p2", "The rain fell softly.")],
        "glossary": [("Spell", "มนตรา"), ("Sunny", "ซันนี่")],
        "mandatory_glossary": [("Spell", "มนตรา")],
        "characters": [
            {"name": "Sunny", "thai_name": "ซันนี่", "aliases": [], "speech_notes": "พูดห้วน", "voice_rules": []}
        ],
        "previous_summary": "Chapter 1 summary.",
        "rolling_summary": "Chapter 0 summary. Chapter 1 summary.",
        "conditional_glossary": [
            {"term": "Rain", "thai": "เรน", "use_when": "person", "avoid_when": "weather"}
        ],
        "paragraph_glossary": {"p1": [("Rain", "เรน")]},
        "term_decisions": [
            {
                "paragraph_id": "p1", "term": "Rain", "sense": "apply",
                "source_quote": "Rain smiled", "reason": "Rain is acting as a character",
            },
            {
                "paragraph_id": "p2", "term": "Rain", "sense": "other",
                "source_quote": "rain fell", "reason": "Literal weather rain",
            },
        ],
        "reference_before": [("p0", "Before.")],
        "reference_after": [("p3", "After.")],
        "style": {
            "guide": "บรรยายกระชับ",
            "examples": [{"source": "He paused.", "thai": "เขาชะงัก"}],
            "version": 3,
        },
    }


def test_translate_and_verify_scene_deduplicate_user_payload_without_mutating_context():
    client = CloudClient("dummy", "fake")
    captured = []

    def create(**kwargs):
        captured.append(kwargs["messages"])
        if len(captured) == 1:
            return _completion({"paragraphs": [
                {"paragraph_id": "p1", "text": "เรนยิ้มให้ซันนี่"},
                {"paragraph_id": "p2", "text": "ฝนตกลงมาเบา ๆ"},
            ]})
        return _completion({"decisions": [
            {"paragraph_id": "p1", "accepted": False, "text": "", "reason": "ดีแล้ว"}
        ]})

    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    ctx = _rich_context()
    original = deepcopy(ctx)
    client.translate(ctx)
    # Original context dict is not mutated.
    assert ctx == original

    translate_sys, translate_user = captured[0][0]["content"], json.loads(captured[0][1]["content"])
    assert "mandatory_glossary" not in translate_user
    assert "previous_summary" not in translate_user
    assert translate_user["rolling_summary"] == "Chapter 0 summary. Chapter 1 summary."
    assert "conditional_glossary" not in translate_user
    assert translate_user["paragraph_glossary"] == {"p1": [["Rain", "เรน"]]}
    assert translate_user["term_decisions"] == [
        {"paragraph_id": "p1", "term": "Rain", "sense": "apply"},
        {"paragraph_id": "p2", "term": "Rain", "sense": "other"},
    ]
    assert "source_quote" not in json.dumps(translate_user)
    assert "Literal weather rain" not in json.dumps(translate_user)
    # Book style (guide + examples) lives in system; user payload does not repeat heavy examples or version.
    assert "บรรยายกระชับ" in translate_sys
    assert "He paused." in translate_sys and "เขาชะงัก" in translate_sys
    assert "examples" not in translate_user.get("style", {})
    assert "version" not in translate_user.get("style", {})

    # verify_scene applies the same deduplication and promotes style into system.
    verify_ctx = {**ctx, "drafts": {"p1": "เรนยิ้ม"}, "scene_findings": []}
    client.verify_scene(verify_ctx)
    verify_sys, verify_user = captured[1][0]["content"], json.loads(captured[1][1]["content"])
    assert "mandatory_glossary" not in verify_user
    assert "previous_summary" not in verify_user
    assert "conditional_glossary" not in verify_user
    assert "style" not in verify_user
    assert "บรรยายกระชับ" in verify_sys and "เขาชะงัก" in verify_sys
    assert verify_user["term_decisions"] == [
        {"paragraph_id": "p1", "term": "Rain", "sense": "apply"},
        {"paragraph_id": "p2", "term": "Rain", "sense": "other"},
    ]


def test_payload_keeps_distinct_previous_summary_and_unresolved_conditional_glossary():
    client = CloudClient("dummy", "fake")
    seen_users = []

    def create(**kwargs):
        seen_users.append(json.loads(kwargs["messages"][1]["content"]))
        return _completion({"paragraphs": [{"paragraph_id": "p1", "text": "ฝนตก"}]})

    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    # 1. rolling_summary was truncated and no longer contains previous_summary -> keep previous_summary.
    # 2. paragraph_glossary absent -> keep conditional_glossary.
    client.translate({
        "targets": [("p1", "Rain fell.")],
        "glossary": [],
        "mandatory_glossary": [],
        "previous_summary": "Chapter 2 unique ending.",
        "rolling_summary": "Chapter 1 truncated...",
        "conditional_glossary": [{"term": "Rain", "thai": "เรน", "use_when": "name", "avoid_when": "weather"}],
    })
    assert seen_users[0]["previous_summary"] == "Chapter 2 unique ending."
    assert seen_users[0]["rolling_summary"] == "Chapter 1 truncated..."
    assert len(seen_users[0]["conditional_glossary"]) == 1

    # 3. paragraph_glossary present but empty (all senses resolved to "other") -> omit conditional_glossary & empty paragraph_glossary.
    client.translate({
        "targets": [("p1", "Rain fell.")],
        "glossary": [],
        "conditional_glossary": [{"term": "Rain", "thai": "เรน", "use_when": "name", "avoid_when": "weather"}],
        "paragraph_glossary": {},
        "term_decisions": [
            {"paragraph_id": "p1", "term": "Rain", "sense": "other", "source_quote": "Rain fell", "reason": "weather"}
        ],
    })
    assert "conditional_glossary" not in seen_users[1]
    assert "paragraph_glossary" not in seen_users[1]
    assert seen_users[1]["term_decisions"] == [{"paragraph_id": "p1", "term": "Rain", "sense": "other"}]


def test_stable_system_prefix_is_identical_across_normal_repair_and_revision_chunks():
    style = {
        "guide": "รักษาน้ำเสียงเสียดสี",
        "examples": [{"source": "He sighed.", "thai": "เขาถอนหายใจ"}],
        "version": 1,
    }
    cloud = CloudClient("dummy", "fake")
    cloud_systems = []
    cloud_users = []

    def fake_create(**kwargs):
        cloud_systems.append(kwargs["messages"][0]["content"])
        cloud_users.append(json.loads(kwargs["messages"][1]["content"]))
        targets = cloud_users[-1]["targets"]
        return _completion({"paragraphs": [{"paragraph_id": pid, "text": "ภาษาไทย"} for pid, _ in targets]})

    cloud.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))

    cloud.translate({"targets": [("p1", "Chunk one.")], "glossary": [], "style": style})
    cloud.translate({
        "targets": [("p1", "Chunk one.")], "glossary": [], "style": style,
        "repair": {"errors": [{"paragraph_id": "p1", "reason": "empty"}]},
    })
    cloud.translate({"targets": [("p2", "Chunk two.")], "glossary": [], "style": style})
    cloud.translate({
        "targets": [("p2", "Chunk two.")], "glossary": [], "style": style,
        "revision": {"mode": "polish", "draft": "ภาษาไทย", "instruction": "กระชับ"},
    })

    # All 4 calls share an identical byte-for-byte cacheable system prefix.
    assert len(set(cloud_systems)) == 1
    assert "รักษาน้ำเสียงเสียดสี" in cloud_systems[0]
    assert "เขาถอนหายใจ" in cloud_systems[0]
    assert "repair" in cloud_users[1] and "repair" not in cloud_users[0]
    assert "revision" in cloud_users[3] and "revision" not in cloud_users[0]

    # Ollama structured JSON path also maintains a stable system prefix across normal & repair chunks.
    ollama = CloudClient("ollama", "qwen3:4b", "http://localhost:11434/v1/")
    ollama_systems = []

    def fake_ollama(**kwargs):
        ollama_systems.append(kwargs["messages"][0]["content"])
        payload = json.loads(kwargs["messages"][1]["content"])
        return _ollama_reply({"paragraphs": [{"paragraph_id": pid, "text": "ภาษาไทย"} for pid, _ in payload["targets"]]})

    ollama.local_client.chat = fake_ollama
    ollama.translate({"targets": [("p1", "One.")], "glossary": [], "style": style})
    ollama.translate({
        "targets": [("p1", "One.")], "glossary": [], "style": style,
        "repair": {"errors": [{"paragraph_id": "p1", "reason": "missing term"}]},
    })
    assert len(set(ollama_systems)) == 1
    assert "รักษาน้ำเสียงเสียดสี" in ollama_systems[0]


def test_targeted_repair_scopes_neighbor_references_and_paragraph_glossary():
    targets = [
        ("p1", "Rain arrived early."),
        ("p2", "Sunny stood by the door."),
        ("p3", "The lantern flickered."),
        ("p4", "Rain spoke softly."),
        ("p5", "The wind howled outside."),
        ("p6", "Echo answered in the dark."),
    ]
    context = {
        "targets": targets,
        "reference_before": [("pre1", "Old before 1."), ("pre2", "Old before 2.")],
        "reference_after": [("post1", "Old after 1."), ("post2", "Old after 2.")],
        "glossary": [("Sunny", "ซันนี่")],
        "mandatory_glossary": [],
        "paragraph_glossary": {
            "p1": [("Rain", "เรน")],
            "p4": [("Rain", "เรน")],
            "p6": [("Echo", "เอคโค")],
        },
        "term_decisions": [
            {"paragraph_id": "p1", "term": "Rain", "sense": "apply", "source_quote": "Rain arrived", "reason": "name"},
            {"paragraph_id": "p4", "term": "Rain", "sense": "apply", "source_quote": "Rain spoke", "reason": "name"},
            {"paragraph_id": "p6", "term": "Echo", "sense": "apply", "source_quote": "Echo answered", "reason": "name"},
        ],
    }

    class RepairCloud:
        model = "fake"
        usage = (10, 5)

        def __init__(self):
            self.requests = []

        def translate(self, req):
            self.requests.append(deepcopy(req))
            if len(self.requests) == 1:
                # p4 omits required resolved term "เรน"; all other paragraphs are valid.
                return TranslationResponse.model_validate({"paragraphs": [
                    {"paragraph_id": "p1", "text": "เรนมาถึงเร็ว"},
                    {"paragraph_id": "p2", "text": "ซันนี่ยืนอยู่ข้างประตู"},
                    {"paragraph_id": "p3", "text": "ตะเกียงสั่นไหว"},
                    {"paragraph_id": "p4", "text": "เธอพูดเบา ๆ"},
                    {"paragraph_id": "p5", "text": "ลมพัดหวนอยู่ด้านนอก"},
                    {"paragraph_id": "p6", "text": "เอคโคตอบกลับในความมืด"},
                ]})
            return TranslationResponse.model_validate({"paragraphs": [
                {"paragraph_id": "p4", "text": "เรนพูดเบา ๆ"},
            ]})

    cloud = RepairCloud()
    result = translate_with_repairs(cloud, context, max_attempts=2, record_usage=lambda *_: None)
    assert len(result.paragraphs) == 6
    assert len(cloud.requests) == 2

    retry_req = cloud.requests[1]
    assert [pid for pid, _ in retry_req["targets"]] == ["p4"]
    # Neighbors sliced immediately around p4: [p2, p3] before and [p5, p6] after.
    assert [pid for pid, _ in retry_req["reference_before"]] == ["p2", "p3"]
    assert [pid for pid, _ in retry_req["reference_after"]] == ["p5", "p6"]
    # paragraph_glossary and term_decisions filtered strictly to pending ID p4.
    assert retry_req["paragraph_glossary"] == {"p4": [("Rain", "เรน")]}
    assert [d["paragraph_id"] for d in retry_req["term_decisions"]] == ["p4"]


def test_check_scene_avoids_build_context_in_pass_one_and_calls_once_when_flagged(tmp_path, monkeypatch):
    settings, factory = setup(tmp_path)
    settings = replace(settings, target_tokens=1000, max_tokens=1200, continuity_summaries=False)
    path = tmp_path / "scene.txt"
    path.write_text("Chapter 1\n\nAlice waited quietly.\n\nShe waited silently.", encoding="utf-8")
    book = import_book(factory, path, settings)
    translate_book(factory, book, 1, 1, settings, FakeCloud(), None)
    save_style(factory, book, {
        "guide": "ภาษาสละสลวย",
        "examples": [{"source": "Alice waited.", "thai": "อลิซเฝ้ารอ"}],
        "version": 0,
    })
    with factory.begin() as session:
        notes = write_voice("พูดสุภาพ", [{"counterpart": "Bob", "self": "ฉัน", "other": "คุณ", "tone": "สุภาพ", "start": 1, "end": 2}])
        session.add(Character(
            book_id=book, name="Alice", thai_name="อลิซ", aliases='["Ally"]',
            speech_notes=notes, approved=True, source_chapter=1,
        ))
        paras = list(session.scalars(select(Paragraph).order_by(Paragraph.number)))
        session.get(TranslationRow, paras[0].id).text = "อลิซรออย่างเงียบงัน"
        session.get(TranslationRow, paras[1].id).text = "เธอรออย่างเงียบเชียบ"
        snapshots = [
            {"id": paras[0].id, "expected": "อลิซรออย่างเงียบงัน"},
            {"id": paras[1].id, "expected": "เธอรออย่างเงียบเชียบ"},
        ]

    build_calls = []
    real_build_context = scene_review.build_context

    def spy_build_context(*args, **kwargs):
        build_calls.append((args, kwargs))
        return real_build_context(*args, **kwargs)

    monkeypatch.setattr(scene_review, "build_context", spy_build_context)

    class SpySceneClient:
        model = "fake"
        usage = (5, 5)

        def __init__(self, findings):
            self.findings = findings
            self.thai_context = None
            self.verify_context = None

        def review_scene(self, ctx):
            self.thai_context = deepcopy(ctx)
            return SceneReport(findings=self.findings)

        def verify_scene(self, ctx):
            self.verify_context = deepcopy(ctx)
            return SceneResolution(decisions=[{
                "paragraph_id": paras[1].stable_id,
                "accepted": True,
                "text": "เธอเฝ้ารอเงียบ ๆ",
                "reason": "ปรับคำซ้ำ",
            }])

    # Case 1: No findings -> pass 1 builds lightweight style + characters without calling build_context at all.
    clean_client = SpySceneClient(findings=[])
    scene_review.check_scene(factory, book, 1, {"scene": paras[0].id, "paragraphs": snapshots}, lambda: clean_client)
    assert len(build_calls) == 0
    assert clean_client.thai_context["style"] == {"guide": "ภาษาสละสลวย", "examples": ["อลิซเฝ้ารอ"]}
    assert len(clean_client.thai_context["characters"]) == 1
    assert clean_client.thai_context["characters"][0]["name"] == "Alice"
    assert clean_client.thai_context["characters"][0]["speech_notes"] == "พูดสุภาพ"
    assert len(clean_client.thai_context["characters"][0]["voice_rules"]) == 1

    # Case 2: Flagged paragraph -> build_context called exactly ONCE (for pass 2 only).
    flagged_client = SpySceneClient(findings=[{
        "paragraph_id": paras[1].stable_id,
        "translation_quote": "รออย่างเงียบเชียบ",
        "category": "repetition",
        "confidence": "possible",
        "related": [],
        "reason": "คำซ้ำ",
        "suggestion": "ปรับถ้อยคำ",
    }])
    result = scene_review.check_scene(factory, book, 1, {"scene": paras[0].id, "paragraphs": snapshots}, lambda: flagged_client)
    assert len(build_calls) == 1
    assert len(result["suggestions"]) == 1
    assert any(c["name"] == "Alice" for c in flagged_client.verify_context["characters"])
