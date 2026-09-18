"""Runtime configuration loaded from environment variables / .env."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # DeepSeek exposes an OpenAI-compatible API.
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"
    deepseek_reasoner_model: str = "deepseek-reasoner"
    use_reasoner_for_healing: bool = True
    llm_temperature: float = 0.0
    llm_timeout: int = 300
    llm_max_retries: int = 3

    github_token: str = ""

    neo4j_uri: str = ""
    neo4j_user: str = "neo4j"
    neo4j_password: str = ""

    workspace_dir: Path = Path(".migration_workspace")

    sandbox_timeout: int = 600
    sandbox_mem_limit: str = "1g"
    sandbox_network: bool = False
    max_heal_attempts: int = 3

    # Upper bound for the per-file prompt context (AST boundary truncation).
    max_context_chars: int = 24_000
    max_files_per_step: int = 8


@lru_cache
def get_settings() -> Settings:
    return Settings()
