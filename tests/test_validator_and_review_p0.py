from copy import deepcopy
from dataclasses import replace

import pytest
from sqlalchemy import select

from test_pipeline import FakeCloud, setup
from novel_translator.db.models import Character, Glossary, GlossaryRule, LLMUsage, Paragraph, TranslationRow
from novel_translator.memory.names import approve_name
from novel_translator.pipeline.orchestrator import import_book, translate_book
from novel_translator.pipeline.quality import check_quality
from novel_translator.pipeline.repair import translate_with_repairs
from novel_translator.pipeline.revision import suggest_revision
from novel_translator.pipeline.scene_review import check_scene
from novel_translator.pipeline.validator import validate
from novel_translator.schemas import QualityReport, SceneReport, SceneResolution, TermResolution, TranslationResponse


def _resp(text: str, pid: str = "p1") -> TranslationResponse:
    return TranslationResponse.model_validate({"paragraphs": [{"paragraph_id": pid, "text": text}]})


def test_validator_enforces_capitalized_terms_even_when_lowercase_cooccurs():
    # Mid-sentence capitalized term must be enforced even when lowercase also appears
    with pytest.raises(ValueError, match="Approved term missing"):
        validate(
            _resp("คาถาล้มเหลว แต่เสียงกระซิบยังคงดังก้อง"),
            [("p1", "The spell failed. The Spell whispered.")],
            [("Spell", "มนตรา")],
        )
    # Multi-word title-cased term must be enforced even at sentence start when lowercase co-occurs
    with pytest.raises(ValueError, match="Approved term missing"):
        validate(
            _resp("แกนพลังงานมืดลงแล้วก็สั่นไหว"),
            [("p1", "The shadow core dimmed. Shadow Core pulsed.")],
            [("Shadow Core", "แกนเงา")],
        )
    # Sentence-initial single-word capitalized occurrence alongside lowercase weather rain still passes
    validate(
        _resp("เขาฟังเสียงฝนตก ฝนทำให้เขาอารมณ์เสียเสมอ"),
        [("p1", "He listened to the rain. Rain always put him in a bad mood.")],
        [("Rain", "เรน")],
    )
    # Lowercase glossary term matches capitalized sentence-initial source (aligned with contains_term)
    with pytest.raises(ValueError, match="Approved term missing"):
        validate(
            _resp("เศษแก้วร่วงลงพื้น"),
            [("p1", "Soul shard fell to the stone floor.")],
            [("soul shard", "ผลึกวิญญาณ")],
        )


def test_validator_catches_substantial_english_leak_without_false_positives():
    source = (
        "He stepped into the dark hall. The stone pillars rose into the mist above, "
        "and cold wind carried faint whispers from the abyss below."
    )
    leaked = (
        "เขาก้าวเข้าสู่โถงมืด The stone pillars rose into the mist above, "
        "and cold wind carried faint whispers from the abyss below."
    )
    with pytest.raises(ValueError, match="untranslated English"):
        validate(_resp(leaked), [("p1", source)])

    # Legitimate Thai prose with short English proper names / system labels passes
    validate(
        _resp("ซันนี่เปิดดู [True Name: Lost from Light] แล้วรีบถอยหลังออกจากเงามืดอย่างระมัดระวัง"),
        [("p1", "Sunny checked [True Name: Lost from Light] and quickly stepped back from the dark shadows.")],
    )
    validate(
        _resp("สกิล Shadow Step และ Soul Core ทำงานพร้อมกันในความมืดจนพื้นหินสั่นสะเทือนไปทั่วโถง"),
        [("p1", "Both Shadow Step and Soul Core activated together in the dark, shaking the stone floor across the hall.")],
    )


def test_approved_message_glossary_conflict_still_stops_with_error():
    class UnusedCloud:
        model = "fake"
        usage = (0, 0)

        def translate(self, context):
            raise AssertionError("Should not call provider when approved message conflicts with glossary")

    context = {
        "targets": [("p1", "[Your Spell has awakened.]")],
        "approved_messages": {"p1": "[พลังของคุณตื่นขึ้นแล้ว]"},
        "mandatory_glossary": [("Spell", "มนตรา")],
    }
    with pytest.raises(ValueError, match="Approved term missing"):
        translate_with_repairs(UnusedCloud(), context, max_attempts=2, record_usage=lambda *_: None)


def test_quality_normalizes_quotes_and_drops_only_ungrounded_findings(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\n\u201cHe didn\u2019t   stop,\u201d she said.", encoding="utf-8")
    book = import_book(factory, path, settings)
    translate_book(factory, book, 1, 1, settings, FakeCloud(), None)
    with factory.begin() as session:
        p = session.scalar(select(Paragraph))
        pid, stable = p.id, p.stable_id
        session.get(TranslationRow, pid).text = "\u201cเขาไม่หยุด\u201d   เธอบอก"

    class MixedReviewer:
        model = "fake"
        usage = (15, 10)

        def review(self, context):
            return QualityReport(findings=[
                {
                    "paragraph_id": stable,
                    "category": "meaning",
                    "confidence": "possible",
                    "source_quote": '"He didn\'t stop,"',
                    "translation_quote": '"เขาไม่หยุด" เธอบอก',
                    "reason": "ตรวจน้ำเสียง",
                    "suggestion": "ปรับให้กระชับ",
                },
                {
                    "paragraph_id": stable,
                    "category": "omission",
                    "confidence": "likely",
                    "source_quote": "completely invented quote",
                    "translation_quote": "",
                    "reason": "หลุด",
                    "suggestion": "เพิ่ม",
                },
            ])

    result = check_quality(
        factory, book, 1, {"paragraphs": [{"id": pid, "expected": "\u201cเขาไม่หยุด\u201d   เธอบอก"}]},
        lambda: MixedReviewer(),
    )
    assert len(result["findings"]) == 1
    assert result["findings"][0]["category"] == "meaning"


def test_scene_review_preserves_full_scene_context_and_filters_failed_items(tmp_path):
    settings, factory = setup(tmp_path)
    settings = replace(settings, target_tokens=1000, max_tokens=1200)
    path = tmp_path / "story.txt"
    path.write_text(
        "Chapter 1\n\nSunny frowned in silence.\n\nRain smiled softly.\n\n\u201cLet\u2019s go,\u201d he whispered.",
        encoding="utf-8",
    )
    book = import_book(factory, path, settings)
    translate_book(factory, book, 1, 1, settings, FakeCloud(), None)
    with factory.begin() as session:
        # Character with blank thai_name (voice-only) mentioned ONLY in unflagged p1
        session.add(Character(
            book_id=book, name="Sunny", thai_name="", aliases='["Sunless"]',
            speech_notes="พูดห้วน", approved=True, source_chapter=1,
        ))
        g = Glossary(book_id=book, term="Rain", thai="เรน", approved=True, source_chapter=1)
        session.add(g)
        session.flush()
        session.add(GlossaryRule(glossary_id=g.id, use_when="character", avoid_when="weather"))
        paras = list(session.scalars(select(Paragraph).order_by(Paragraph.number)))
        thai_texts = ["ซันนี่ขมวดคิ้วเงียบ ๆ", "เรนยิ้มบาง ๆ", "\u201cไปกันเถอะ\u201d   เขากระซิบ"]
        for p, t in zip(paras, thai_texts):
            session.get(TranslationRow, p.id).text = t
        snapshots = [{"id": p.id, "expected": t} for p, t in zip(paras, thai_texts)]

    seen_calls = {}

    class ResilientSceneClient:
        model = "fake"
        usage = (0, 0)

        def review_scene(self, context):
            seen_calls["thai"] = deepcopy(context)
            self.usage = (10, 5)
            # Flag p2 and p3 (curly/whitespace normalized quote on p3) plus one ungrounded finding
            return SceneReport(findings=[
                {
                    "paragraph_id": paras[1].stable_id,
                    "translation_quote": "ยิ้มบาง ๆ",
                    "category": "rhythm",
                    "confidence": "possible",
                    "related": [],
                    "reason": "สั้นเกินไป",
                    "suggestion": "ปรับจังหวะ",
                },
                {
                    "paragraph_id": paras[2].stable_id,
                    "translation_quote": '"ไปกันเถอะ" เขากระซิบ',
                    "category": "dialogue",
                    "confidence": "possible",
                    "related": [],
                    "reason": "บทสนทนาแข็ง",
                    "suggestion": "ปรับให้ลื่นไหล",
                },
                {
                    "paragraph_id": paras[0].stable_id,
                    "translation_quote": "ข้อความที่ไม่มีจริง",
                    "category": "cohesion",
                    "confidence": "possible",
                    "related": [],
                    "reason": "หลุด",
                    "suggestion": "แก้",
                },
            ])

        def resolve_terms(self, context):
            seen_calls["resolve"] = deepcopy(context)
            self.usage = (6, 4)
            return TermResolution(decisions=[{
                "paragraph_id": paras[1].stable_id,
                "term": "Rain",
                "sense": "apply",
                "source_quote": "Rain smiled",
                "reason": "person name",
            }])

        def verify_scene(self, context):
            seen_calls["verify"] = deepcopy(context)
            self.usage = (20, 10)
            # p2 fails validation (missing resolved term เรน), p3 succeeds -> p3 must still be returned!
            return SceneResolution(decisions=[
                {
                    "paragraph_id": paras[1].stable_id,
                    "accepted": True,
                    "text": "เธอยิ้มอย่างอ่อนโยน",
                    "reason": "ปรับจังหวะ",
                },
                {
                    "paragraph_id": paras[2].stable_id,
                    "accepted": True,
                    "text": "“ไปกันเถอะ” เขาเอ่ยกระซิบ",
                    "reason": "บทสนทนาลื่นขึ้น",
                },
            ])

    result = check_scene(factory, book, 1, {"scene": paras[0].id, "paragraphs": snapshots}, lambda: ResilientSceneClient())

    # Full-scene character Sunny (blank thai_name) preserved with name/aliases in both passes
    assert any(c["name"] == "Sunny" and c["aliases"] == ["Sunless"] for c in seen_calls["thai"]["characters"])
    assert any(c["name"] == "Sunny" for c in seen_calls["verify"]["characters"])
    # resolve_glossary received unflagged neighbor p1 in reference_before and scene_reference
    assert any(pid == paras[0].stable_id for pid, _ in seen_calls["resolve"]["reference_before"])
    assert any(pid == paras[0].stable_id for pid, _ in seen_calls["resolve"]["scene_reference"])
    # Only p3's valid suggestion survives; p2's invalid suggestion and p1's ungrounded finding were dropped cleanly
    assert [s["id"] for s in result["suggestions"]] == [paras[2].id]
    assert result["suggestions"][0]["text"] == "“ไปกันเถอะ” เขาเอ่ยกระซิบ"


def test_revision_retranslate_omits_draft_normalizes_before_validate_and_retries(tmp_path):
    settings, factory = setup(tmp_path)
    path = tmp_path / "story.txt"
    path.write_text("Chapter 1\n\nSunny summoned a Spell.", encoding="utf-8")
    book = import_book(factory, path, settings)
    translate_book(factory, book, 1, 1, settings, FakeCloud(), None)
    with factory.begin() as session:
        approve_name(session, book, "Sunny", "ซันนี่", ["ซันนีย์"])
        session.add(Glossary(book_id=book, term="Spell", thai="มนตรา", approved=True, source_chapter=1))
        p = session.scalar(select(Paragraph))
        pid, stable = p.id, p.stable_id
        session.get(TranslationRow, pid).text = "คำแปลเดิม"

    seen_requests = []

    class RetryingRevisionClient:
        model = "fake"
        usage = (0, 0)

        def translate(self, context):
            seen_requests.append(deepcopy(context))
            self.usage = (8, 4)
            if len(seen_requests) == 1:
                # Missing mandatory glossary term มนตรา -> triggers bounded retry with repair feedback
                return _resp("ซันนีย์เรียกพลังออกมา", stable)
            # Second attempt uses alias ซันนีย์ + มนตรา -> normalize_names turns ซันนีย์ -> ซันนี่ before validate
            return _resp("ซันนีย์อัญเชิญมนตราออกมา", stable)

    result = suggest_revision(
        factory, book, 1, pid,
        {"mode": "retranslate", "draft": "", "expected": "คำแปลเดิม", "instruction": "แปลใหม่ให้กระชับ"},
        lambda: RetryingRevisionClient(),
    )
    assert len(seen_requests) == 2
    assert "draft" not in seen_requests[0]["revision"]
    assert "Approved term missing" in seen_requests[1]["repair"]["errors"][0]["reason"]
    assert result["text"] == "ซันนี่อัญเชิญมนตราออกมา"
    assert (result["input_tokens"], result["output_tokens"]) == (16, 8)
    with factory() as session:
        usages = list(session.scalars(select(LLMUsage).where(LLMUsage.chunk_id.is_(None))))
        assert [(u.input_tokens, u.output_tokens) for u in usages] == [(8, 4), (8, 4)]
