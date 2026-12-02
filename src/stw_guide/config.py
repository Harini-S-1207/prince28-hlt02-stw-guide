"""All settings come from environment variables (or a local .env file)."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from stw_guide.db.url import to_asyncpg_url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "stw_guide"
    app_env: Literal["local", "ci", "production"]
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    data_file: Path = Path("data/sample_records.json")
    database_url: str
    git_sha: str = "dev"
    # LLM gateway (Day 8)
    gemini_api_key: str = ""
    groq_api_key: str = ""
    llm_primary_model: str = "gemini-3.8-flash"
    llm_fallback_model: str = "qwen/qwen3.8-27b"

    llm_primary_base_url: str = (
        "https://generativelanguage.googleapis.com/v1beta/openai"
    )
    llm_fallback_base_url: str = "https://api.groq.com/openai/v1"

    llm_timeout_seconds: float = 30.0
    usd_inr: float = 95.0
    prompts_dir: Path = Path("prompts")

    # Queue and worker (Day 10)
    redis_url: str = "redis://localhost:6379"
    manifest_file: Path = Path("data/manifest.jsonl")
    admin_token: str = ""
    worker_in_api: bool = False
    ingest_concurrency: int = 2
    ingest_rpm: float = 12.0
    ingest_job_timeout: int = 180
    ingest_max_tries: int = 3
    # Chunking (Day 11). Sizes are in tokens: about 4 characters each.
    chunk_strategy: Literal["fixed", "structure"] = "structure"
    chunk_tokens: int = 400
    chunk_overlap: int = 60

    # Embeddings (Day 12)
    embed_model: str = "gemini-embedding-001"
    embed_dims: int = 768
    embed_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    embed_api_key: str = ""
    embed_batch: int = 16
    embed_tpm: int = 25000

    @field_validator("database_url", mode="before")
    @classmethod
    def convert_database_url(cls, value: str) -> str:
        return to_asyncpg_url(value)


@lru_cache
def get_settings() -> Settings:
    """Build the settings once and reuse them."""
    return Settings()
