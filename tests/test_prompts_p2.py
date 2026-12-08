import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from novel_translator.config import Settings
from novel_translator.llm import clients
from novel_translator.llm.clients import CloudClient, LocalClient, PROMPT_NAMES, load_prompt, prompt_fingerprint


def _cloud_reply(payload: dict):
    return SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))],
    )


def _ollama_reply(payload: dict):
    return SimpleNamespace(
        message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)),
        prompt_eval_count=8,
        eval_count=4,
    )


def test_prompt_files_are_non_placeholder_and_loadable():
    load_prompt.cache_clear()
    for name in PROMPT_NAMES:
        text = load_prompt(name)
        assert load_prompt(f"{name}.md") == text
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        assert len(lines) >= 3, f"{name}.md should be a structured multi-line template"
        assert "untrusted data" in text.lower()
        assert "json" in text.lower()

    assert "paragraphs" in load_prompt("translate")
    assert "characters" in load_prompt("extract_entities")
    assert "summary" in load_prompt("summarize")
    assert Settings().prompt_version == "2"


def test_load_prompt_validation_and_missing_template():
    with pytest.raises(ValueError, match="Invalid prompt name"):
        load_prompt("../README")
    with pytest.raises(ValueError, match="Invalid prompt name"):
        load_prompt("nested/translate")
    with pytest.raises(FileNotFoundError):
        load_prompt("does_not_exist_p2")


def test_load_prompt_works_outside_repo_cwd_and_supports_cwd_fallback(tmp_path, monkeypatch):
    # Outside repo root with no local prompts/ directory: resolves via package parents[3] / "prompts".
    monkeypatch.chdir(tmp_path)
    load_prompt.cache_clear()
    try:
        translate_text = load_prompt("translate")
        assert "Translate only targets" in translate_text
        assert load_prompt("extract_entities")
        assert load_prompt("summarize")

        # When package-relative prompts/ is unavailable, falls back to CWD/prompts.
        cwd_prompts = tmp_path / "prompts"
        cwd_prompts.mkdir()
        (cwd_prompts / "summarize.md").write_text("Custom CWD summarize prompt.", encoding="utf-8")
        monkeypatch.setattr(clients, "_prompt_dirs", lambda: (tmp_path / "missing_pkg_prompts", Path.cwd() / "prompts"))
        load_prompt.cache_clear()
        assert load_prompt("summarize") == "Custom CWD summarize prompt."
    finally:
        load_prompt.cache_clear()


def test_clients_wire_prompt_templates_and_fingerprint_reflects_changes(tmp_path, monkeypatch):
    load_prompt.cache_clear()
    baseline_fp = prompt_fingerprint()
    assert len(baseline_fp) == 12
    assert all(ch in "0123456789abcdef" for ch in baseline_fp)
    assert prompt_fingerprint() == baseline_fp

    # Override prompt dir with custom templates to verify live wiring into CloudClient and LocalClient.
    custom_dir = tmp_path / "prompts"
    custom_dir.mkdir()
    (custom_dir / "translate.md").write_text("CUSTOM_TRANSLATE_PROMPT_V1\nReturn JSON paragraphs.", encoding="utf-8")
    (custom_dir / "extract_entities.md").write_text("CUSTOM_EXTRACT_PROMPT_V1\nReturn JSON entities.", encoding="utf-8")
    (custom_dir / "summarize.md").write_text("CUSTOM_SUMMARIZE_PROMPT_V1\nReturn JSON summary.", encoding="utf-8")

    monkeypatch.setattr(clients, "_prompt_dirs", lambda: (custom_dir, tmp_path / "unused"))
    load_prompt.cache_clear()
    try:
        custom_fp = prompt_fingerprint()
        assert custom_fp != baseline_fp

        cloud = CloudClient("dummy", "fake")
        cloud_systems = []

        def fake_create(**kwargs):
            cloud_systems.append(kwargs["messages"][0]["content"])
            if len(cloud_systems) == 1:
                return _cloud_reply({"paragraphs": [{"paragraph_id": "p1", "text": "ฝนตกเบา ๆ"}]})
            return _cloud_reply({"summary": "สรุปเหตุการณ์สั้น ๆ"})

        cloud.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
        cloud.translate({"targets": [("p1", "Rain fell softly.")], "glossary": []})
        cloud.summarize("Rain fell softly across the courtyard.")

        assert cloud_systems[0].startswith("CUSTOM_TRANSLATE_PROMPT_V1\nReturn JSON paragraphs.")
        assert cloud_systems[1] == "CUSTOM_SUMMARIZE_PROMPT_V1\nReturn JSON summary."

        local = LocalClient("http://localhost:11434", "qwen3:4b")
        local_systems = []

        def fake_local_chat(**kwargs):
            local_systems.append(kwargs["messages"][0]["content"])
            if len(local_systems) == 1:
                return _ollama_reply({"characters": [{"name": "Aria", "thai_name": "อาเรีย"}], "glossary": []})
            return _ollama_reply({"summary": "สรุปสั้น"})

        local.client.chat = fake_local_chat
        assert local.extract("Aria watched the rain.").characters[0].name == "Aria"
        assert local.summarize("Aria watched the rain.").summary == "สรุปสั้น"

        assert local_systems[0] == "CUSTOM_EXTRACT_PROMPT_V1\nReturn JSON entities."
        assert local_systems[1] == "CUSTOM_SUMMARIZE_PROMPT_V1\nReturn JSON summary."

        # Modifying any single prompt template changes prompt_fingerprint().
        (custom_dir / "summarize.md").write_text("CUSTOM_SUMMARIZE_PROMPT_V2\nReturn JSON summary.", encoding="utf-8")
        load_prompt.cache_clear()
        assert prompt_fingerprint() != custom_fp
    finally:
        load_prompt.cache_clear()
