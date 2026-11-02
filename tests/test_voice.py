import pytest
from test_pipeline import setup
from novel_translator.db.models import Book, Character
from novel_translator.memory.context import build_context
from novel_translator.memory.voice import read_voice, write_voice


def test_approved_voice_rules_are_scoped_to_book_and_chapter(tmp_path):
    settings, factory = setup(tmp_path)
    rules = [{"counterpart": "Cassie", "self": "ฉัน", "other": "เธอ", "tone": "สุภาพ", "start": 2, "end": 3}]
    notes = write_voice("พูดห้วน", rules)
    assert read_voice("legacy notes") == ("legacy notes", [])
    assert read_voice(notes) == ("พูดห้วน", rules)
    for change in ({"start": True}, {"end": 1}, {"counterpart": ""}):
        with pytest.raises(ValueError):
            write_voice("voice", [{**rules[0], **change}])
    with factory.begin() as session:
        session.add(Book(id=1, title="story", source_path="story", source_hash="x"))
        session.add(Character(book_id=1, name="Sunny", thai_name="ซันนี่", speech_notes=notes,
                              approved=True, source_chapter=1))
        session.add(Character(book_id=1, name="Pending", speech_notes=notes, approved=False, source_chapter=1))
    with factory() as session:
        for number in (1, 2, 3, 4):
            context = build_context(session, 1, number, [("p", "He spoke to Pending.")], [("before", "Sunny paused.")], [], 5000)
            assert len(context["characters"]) == 1
            assert context["characters"][0]["speech_notes"] == "พูดห้วน"
            assert bool(context["characters"][0]["voice_rules"]) == (2 <= number <= 3)
        assert build_context(session, 2, 2, [("p", "Sunny")], [], [], 5000)["characters"] == []
