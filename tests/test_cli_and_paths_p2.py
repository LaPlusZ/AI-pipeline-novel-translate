import json
from pathlib import Path
import subprocess

import pytest
from typer.testing import CliRunner

from novel_translator import cli
from novel_translator import config as config_mod
from novel_translator.config import PROJECT_ROOT, Settings, load_settings, resolve_project_path
from novel_translator.db.session import session_factory
from novel_translator.pipeline.orchestrator import import_book, translate_book
from novel_translator.schemas import TranslationResponse


class _FakeCloud:
    model = "fake-cloud"
    usage = (5, 10)

    def translate(self, context):
        return TranslationResponse.model_validate({
            "paragraphs": [{"paragraph_id": pid, "text": "ข้อความภาษาไทยสำหรับทดสอบ"} for pid, _ in context["targets"]]
        })


def _clear_setting_env(monkeypatch):
    for key in (
        "DATABASE_URL",
        "CLOUD_MODEL",
        "CLOUD_BASE_URL",
        "CLOUD_API_KEY",
        "OLLAMA_HOST",
        "OLLAMA_MODEL",
        "TARGET_TOKENS",
        "MAX_TOKENS",
        "CONTEXT_TOKENS",
        "MAX_ATTEMPTS",
        "ENTITY_DISCOVERY",
        "CONTINUITY_SUMMARIES",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config_mod, "load_dotenv", lambda: None)


def test_resolve_project_path_from_outside_cwd_and_cwd_override(tmp_path, monkeypatch):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    monkeypatch.chdir(outside)

    resolved_settings = resolve_project_path("config/settings.yaml")
    assert resolved_settings == PROJECT_ROOT / "config/settings.yaml"
    assert resolved_settings.is_file()

    resolved_worker = resolve_project_path("cloudflare/reader-worker.js")
    assert resolved_worker == PROJECT_ROOT / "cloudflare/reader-worker.js"
    assert resolved_worker.is_file()

    # CWD-local file takes precedence when present.
    local_cfg = outside / "config" / "settings.yaml"
    local_cfg.parent.mkdir(parents=True)
    local_cfg.write_text("target_tokens: 777\n", encoding="utf-8")
    assert resolve_project_path("config/settings.yaml") == local_cfg

    # Absolute path is returned as-is.
    abs_target = tmp_path / "custom.yaml"
    assert resolve_project_path(abs_target) == abs_target


def test_load_settings_from_temp_cwd_and_env_overrides(tmp_path, monkeypatch):
    _clear_setting_env(monkeypatch)
    outside = tmp_path / "work"
    outside.mkdir()
    monkeypatch.chdir(outside)

    base = load_settings()
    assert base.target_tokens == 1000
    assert base.max_tokens == 1200
    assert base.context_tokens == 1600
    assert base.max_attempts == 3
    assert base.entity_discovery is True
    assert base.continuity_summaries is True

    # Blank env values preserve YAML defaults.
    monkeypatch.setenv("TARGET_TOKENS", "   ")
    monkeypatch.setenv("ENTITY_DISCOVERY", "")
    unchanged = load_settings()
    assert unchanged.target_tokens == 1000
    assert unchanged.entity_discovery is True

    # Explicit overrides take effect.
    monkeypatch.setenv("TARGET_TOKENS", "650")
    monkeypatch.setenv("MAX_TOKENS", "900")
    monkeypatch.setenv("CONTEXT_TOKENS", "0")
    monkeypatch.setenv("MAX_ATTEMPTS", "5")
    monkeypatch.setenv("ENTITY_DISCOVERY", "false")
    monkeypatch.setenv("CONTINUITY_SUMMARIES", "0")
    overridden = load_settings()
    assert overridden.target_tokens == 650
    assert overridden.max_tokens == 900
    assert overridden.context_tokens == 0
    assert overridden.max_attempts == 5
    assert overridden.entity_discovery is False
    assert overridden.continuity_summaries is False

    # Truthy variants work as expected.
    monkeypatch.setenv("ENTITY_DISCOVERY", "yes")
    monkeypatch.setenv("CONTINUITY_SUMMARIES", "ON")
    re_enabled = load_settings()
    assert re_enabled.entity_discovery is True
    assert re_enabled.continuity_summaries is True


def test_load_settings_rejects_invalid_env_overrides(tmp_path, monkeypatch):
    _clear_setting_env(monkeypatch)
    monkeypatch.chdir(tmp_path)

    monkeypatch.setenv("TARGET_TOKENS", "not-a-number")
    with pytest.raises(ValueError, match="TARGET_TOKENS"):
        load_settings()

    monkeypatch.setenv("TARGET_TOKENS", "0")
    with pytest.raises(ValueError, match="TARGET_TOKENS"):
        load_settings()

    monkeypatch.delenv("TARGET_TOKENS")
    monkeypatch.setenv("ENTITY_DISCOVERY", "maybe")
    with pytest.raises(ValueError, match="ENTITY_DISCOVERY"):
        load_settings()


def test_books_cli_lists_imported_books_and_empty_state(tmp_path, monkeypatch):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'books.db').as_posix()}",
        target_tokens=10,
        max_tokens=20,
    )
    factory = session_factory(settings.database_url)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    runner = CliRunner()

    empty_result = runner.invoke(cli.app, ["books"])
    assert empty_result.exit_code == 0
    assert "No books imported." in empty_result.stdout

    first = tmp_path / "Silver Tower.txt"
    first.write_text("Chapter 1\n\nA quiet dusk.\n\nChapter 2\n\nThe gates opened.", encoding="utf-8")
    first_id = import_book(factory, first, settings)
    translate_book(factory, first_id, 1, 1, settings, _FakeCloud(), None)

    second = tmp_path / "Lantern Road.txt"
    second.write_text("Chapter 1\n\nA lone traveler walked east.", encoding="utf-8")
    second_id = import_book(factory, second, settings)

    result = runner.invoke(cli.app, ["books"])
    assert result.exit_code == 0
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 2
    assert f"ID {first_id}" in lines[0]
    assert "Silver Tower" in lines[0]
    assert "chapters: 2" in lines[0]
    assert "chunks: 1/2" in lines[0]
    assert "slug: Silver_Tower" in lines[0]

    assert f"ID {second_id}" in lines[1]
    assert "Lantern Road" in lines[1]
    assert "chapters: 1" in lines[1]
    assert "chunks: 0/1" in lines[1]
    assert "slug: Lantern_Road" in lines[1]


def test_deploy_reader_outside_cwd_uses_temp_config_and_cleans_up(tmp_path, monkeypatch):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'deploy.db').as_posix()}",
        target_tokens=10,
        max_tokens=20,
    )
    factory = session_factory(settings.database_url)
    source = tmp_path / "chronicle.txt"
    source.write_text("Chapter 1\n\nMorning fog drifted across the harbor.", encoding="utf-8")
    book_id = import_book(factory, source, settings)
    translate_book(factory, book_id, 1, 1, settings, _FakeCloud(), None)

    outside = tmp_path / "external_cwd"
    outside.mkdir()
    monkeypatch.chdir(outside)

    seen_files: list[Path] = []
    captured: dict = {}

    def fake_run(args, check):
        if "--config" in args:
            cfg = Path(args[args.index("--config") + 1])
            seen_files.append(cfg)
            captured["config"] = json.loads(cfg.read_text(encoding="utf-8"))
        if "--file" in args:
            mig = Path(args[args.index("--file") + 1])
            seen_files.append(mig)
            captured["migrations"] = mig.read_text(encoding="utf-8")

    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "npx")
    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    output = tmp_path / "output"
    site = tmp_path / "site"
    cli.deploy_reader(
        book_id=book_id,
        worker="sample-reader",
        output=output,
        site=site,
        sync_database_id="12345678-1234-1234-1234-123456789abc",
    )

    assert Path(captured["config"]["main"]).resolve() == (PROJECT_ROOT / "cloudflare/reader-worker.js").resolve()
    assert "CREATE TABLE" in captured["migrations"].upper()
    assert not (output / "reader-sync-wrangler.json").exists()
    assert not (output / "reader-sync-migrations.sql").exists()
    assert seen_files and all(not path.exists() for path in seen_files)


def test_deploy_reader_cleans_up_temp_config_when_wrangler_fails(tmp_path, monkeypatch):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'deploy_fail.db').as_posix()}",
        target_tokens=10,
        max_tokens=20,
    )
    factory = session_factory(settings.database_url)
    source = tmp_path / "chronicle.txt"
    source.write_text("Chapter 1\n\nWaves struck the breakwater.", encoding="utf-8")
    book_id = import_book(factory, source, settings)
    translate_book(factory, book_id, 1, 1, settings, _FakeCloud(), None)

    seen_files: list[Path] = []

    def failing_run(args, check):
        if "--config" in args:
            seen_files.append(Path(args[args.index("--config") + 1]))
        if "--file" in args:
            seen_files.append(Path(args[args.index("--file") + 1]))
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "npx")
    monkeypatch.setattr(cli.subprocess, "run", failing_run)

    output = tmp_path / "output"
    with pytest.raises(subprocess.CalledProcessError):
        cli.deploy_reader(
            book_id=book_id,
            worker="sample-reader",
            output=output,
            site=tmp_path / "site",
            sync_database_id="12345678-1234-1234-1234-123456789abc",
        )

    assert not (output / "reader-sync-wrangler.json").exists()
    assert not (output / "reader-sync-migrations.sql").exists()
    assert seen_files and all(not path.exists() for path in seen_files)
