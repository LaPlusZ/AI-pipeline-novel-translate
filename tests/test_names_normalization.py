"""Tests for global single-pass character name normalization and export QA consistency."""

import json

from novel_translator.config import Settings
from novel_translator.db.models import Character
from novel_translator.db.session import session_factory
from novel_translator.export.qa import check_export
from novel_translator.export.txt_writer import export_book
from novel_translator.memory.names import approve_name, normalize_names
from novel_translator.pipeline.orchestrator import import_book, translate_book
from novel_translator.schemas import TranslationResponse


def _character(name: str, thai_name: str, aliases: list[str] | None = None, approved: bool = True) -> Character:
    return Character(
        book_id=1,
        name=name,
        thai_name=thai_name,
        aliases=json.dumps(aliases or [], ensure_ascii=False),
        approved=approved,
        source_chapter=1,
    )


def test_thai_suffix_variant_does_not_duplicate_on_repeated_calls():
    chars = [_character("Sunny", "คุณซันนี่", ["ซันนี่"])]
    first = normalize_names("ซันนี่พบคุณซันนี่ที่ประตู", chars)
    assert first == "คุณซันนี่พบคุณซันนี่ที่ประตู"
    assert normalize_names(first, chars) == first
    assert normalize_names(normalize_names(first, chars), chars) == first


def test_thai_infix_and_prefix_variants_are_idempotent():
    chars = [_character("Hero", "ท่านอารินผู้กล้า", ["อาริน", "ท่านอาริน"])]
    text = "อารินพูดกับท่านอารินและท่านอารินผู้กล้า"
    normalized = normalize_names(text, chars)
    assert normalized == "ท่านอารินผู้กล้าพูดกับท่านอารินผู้กล้าและท่านอารินผู้กล้า"
    assert normalize_names(normalized, chars) == normalized


def test_cross_character_alias_cannot_mutate_another_characters_canonical_name():
    kai = _character("Kai", "ไคย์", ["ไค"])
    kairos = _character("Kairos", "ไครอส", [])
    # Verify both character orderings protect Kairos's canonical Thai name.
    for order in ([kai, kairos], [kairos, kai]):
        result = normalize_names("ไครอสคุยกับไคและไคย์", order)
        assert result == "ไครอสคุยกับไคย์และไคย์"
        assert normalize_names(result, order) == result


def test_ascii_word_boundaries_and_unapproved_characters():
    chars = [
        _character("Rain", "เรน", ["Raine"]),
        _character("Sun", "ซัน", ["Sunny"]),
        _character("Ghost", "โกสต์", ["วิญญาณ"], approved=False),
    ]
    text = "rain fell on Sunday; Rain met Sunny and Ghost walked by. Brain stayed."
    assert normalize_names(text, chars) == "rain fell on Sunday; เรน met ซัน and Ghost walked by. Brain stayed."


def test_backslash_in_canonical_name_is_treated_literally():
    chars = [_character("Unit", r"หน่วย\1", ["ยูนิต"])]
    assert normalize_names("ยูนิตพร้อม", chars) == r"หน่วย\1พร้อม"


def test_export_and_check_export_stay_consistent_for_suffix_and_overlapping_names(tmp_path):
    settings = Settings(database_url=f"sqlite:///{(tmp_path / 'names.db').as_posix()}", target_tokens=50, max_tokens=100)
    factory = session_factory(settings.database_url)
    source = tmp_path / "story.txt"
    source.write_text("Chapter 1\n\nKairos met Kai and Sunny.", encoding="utf-8")
    book_id = import_book(factory, source, settings)

    class FixedCloud:
        model = "fake"
        usage = (5, 5)

        def translate(self, context):
            return TranslationResponse.model_validate({
                "paragraphs": [
                    {"paragraph_id": pid, "text": "ไครอสพบไคและคุณซันนี่พร้อมซันนี่"}
                    for pid, _ in context["targets"]
                ]
            })

    translate_book(factory, book_id, 1, 1, settings, FixedCloud(), None)
    with factory.begin() as session:
        approve_name(session, book_id, "Kai", "ไคย์", ["ไค"])
        approve_name(session, book_id, "Kairos", "ไครอส", [])
        approve_name(session, book_id, "Sunny", "คุณซันนี่", ["ซันนี่"])

    exported = export_book(factory, book_id, tmp_path / "out")
    body = exported[0].read_text(encoding="utf-8")
    assert "ไครอสพบไคย์และคุณซันนี่พร้อมคุณซันนี่" in body
    assert "คุณคุณซันนี่" not in body
    assert "ไคย์รอส" not in body
    assert check_export(factory, book_id, exported[0].parent) == []

    # Writing a variant manually into the exported file is still caught by check_export.
    exported[0].write_text("บทที่ 1\n\nไครอสพบซันนี่\n", encoding="utf-8")
    issues = check_export(factory, book_id, exported[0].parent)
    assert issues == ["chapter 1 line 3: name spelling for 'Sunny'; use 'คุณซันนี่'"]
