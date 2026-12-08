from dataclasses import dataclass
import os
from pathlib import Path

from dotenv import load_dotenv
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def resolve_project_path(relative: str | Path) -> Path:
    """Resolve a project-relative path from CWD if present, else from the repository root."""
    path = Path(relative)
    if path.is_absolute():
        return path
    cwd_candidate = Path.cwd() / path
    if cwd_candidate.exists():
        return cwd_candidate
    return PROJECT_ROOT / path


def _parse_int_env(name: str, raw: str, *, minimum: int = 1) -> int:
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {name}: {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {raw!r}")
    return value


def _parse_bool_env(name: str, raw: str) -> bool:
    normalized = raw.strip().lower()
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    raise ValueError(f"Invalid boolean for {name}: {raw!r}")


@dataclass(frozen=True)
class Settings:
    database_url: str = "sqlite:///data/translator.db"
    target_tokens: int = 1000
    max_tokens: int = 1200
    context_tokens: int = 1600
    continuity_summaries: bool = True
    entity_discovery: bool = True
    max_attempts: int = 3
    prompt_version: str = "2"
    cloud_model: str = ""
    cloud_base_url: str = ""
    cloud_api_key: str = ""
    ollama_host: str = "http://localhost:11434"
    ollama_model: str = "qwen3:4b"


def load_settings(path: Path = Path("config/settings.yaml")) -> Settings:
    load_dotenv()
    resolved = resolve_project_path(path)
    values = yaml.safe_load(resolved.read_text(encoding="utf-8")) if resolved.exists() else {}
    merged = dict(values or {})

    for field, name in {
        "database_url": "DATABASE_URL",
        "cloud_model": "CLOUD_MODEL",
        "cloud_base_url": "CLOUD_BASE_URL",
        "cloud_api_key": "CLOUD_API_KEY",
        "ollama_host": "OLLAMA_HOST",
        "ollama_model": "OLLAMA_MODEL",
    }.items():
        if name in os.environ:
            merged[field] = os.environ[name]

    for field, (name, minimum) in {
        "target_tokens": ("TARGET_TOKENS", 1),
        "max_tokens": ("MAX_TOKENS", 1),
        "context_tokens": ("CONTEXT_TOKENS", 0),
        "max_attempts": ("MAX_ATTEMPTS", 1),
    }.items():
        raw = os.environ.get(name)
        if raw is not None and raw.strip() != "":
            merged[field] = _parse_int_env(name, raw, minimum=minimum)

    for field, name in {
        "entity_discovery": "ENTITY_DISCOVERY",
        "continuity_summaries": "CONTINUITY_SUMMARIES",
    }.items():
        raw = os.environ.get(name)
        if raw is not None and raw.strip() != "":
            merged[field] = _parse_bool_env(name, raw)

    return Settings(**merged)
