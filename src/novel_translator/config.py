from dataclasses import dataclass
import os
from pathlib import Path

from dotenv import load_dotenv
import yaml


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
    values = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    values = values or {}
    return Settings(**{**values, **{field: os.environ[name] for field, name in {
        "database_url": "DATABASE_URL", "cloud_model": "CLOUD_MODEL",
        "cloud_base_url": "CLOUD_BASE_URL", "cloud_api_key": "CLOUD_API_KEY",
        "ollama_host": "OLLAMA_HOST", "ollama_model": "OLLAMA_MODEL",
    }.items() if name in os.environ}})

