"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class Settings:
    """Immutable runtime settings loaded from .env and overrides."""

    flask_env: str
    secret_key: str
    app_base_url: str
    is_serverless: bool
    upload_dir: str

    database_url: str
    mysql_host: str
    mysql_port: int
    mysql_database: str
    mysql_user: str

    redis_uri: str
    redis_allowed_prefixes: tuple[str, ...]

    openai_base_url: str
    openai_api_key: str
    llm_model_haiku: str
    llm_model_sonnet: str
    llm_model_opus: str

    heykoala_base_url: str
    heykoala_api_key: str
    heykoala_from_number: str
    heykoala_sip_trunk_id: str
    heykoala_webhook_url: str

    cloudinary_cloud_name: str = ""
    cloudinary_api_key: str = ""
    cloudinary_api_secret: str = ""
    cloudinary_folder: str = "dischargeloop/call-recordings"
    cloudinary_delivery_type: str = "authenticated"

    enable_scheduler: bool = True
    max_call_retries: int = 3
    retry_interval_minutes: int = 30


def _build_database_url() -> str:
    explicit = os.getenv("DATABASE_URL", "").strip()
    if explicit:
        return explicit

    host = os.getenv("MYSQL_HOST", "localhost").strip()
    port = os.getenv("MYSQL_PORT", "3306").strip()
    database = os.getenv("MYSQL_DATABASE", "dischargeloop").strip()
    user = quote_plus(os.getenv("MYSQL_USER", "root").strip())
    password = quote_plus(os.getenv("MYSQL_PASSWORD", ""))
    return f"mysql+pymysql://{user}:{password}@{host}:{port}/{database}?charset=utf8mb4"


def _parse_redis_prefixes(raw: str) -> tuple[str, ...]:
    prefixes = []
    for token in raw.split():
        cleaned = token.rstrip("*").strip()
        if cleaned:
            prefixes.append(cleaned)
    return tuple(prefixes) or ("cache:", "app:")


def load_settings() -> Settings:
    """Build a fresh Settings instance from the current environment."""
    is_serverless = bool(os.getenv("VERCEL"))
    default_uploads = "/tmp/dischargeloop_uploads" if is_serverless else str(BASE_DIR / "uploads")
    app_base_url = os.getenv("APP_BASE_URL", "http://localhost:5000").rstrip("/")
    webhook_url = os.getenv("HEYKOALA_WEBHOOK_URL", "").strip() or f"{app_base_url}/webhooks/heykoala/config"

    use_internal_redis = os.getenv("USE_INTERNAL_REDIS", "").lower() in {"1", "true", "yes"}
    redis_uri = (
        os.getenv("REDIS_APP_INTERNAL_URI", "").strip()
        if use_internal_redis
        else os.getenv("REDIS_APP_PUBLIC_URI", "").strip()
    ) or os.getenv("REDIS_APP_PUBLIC_URI", "").strip()

    enable_sched_env = os.getenv("ENABLE_SCHEDULER")
    if enable_sched_env is not None:
        enable_scheduler = enable_sched_env.lower() in {"1", "true", "yes"}
    else:
        enable_scheduler = not is_serverless and os.getenv("FLASK_ENV", "development") != "testing"

    return Settings(
        flask_env=os.getenv("FLASK_ENV", "development"),
        secret_key=os.getenv("FLASK_SECRET_KEY", "dev-insecure-fallback-change-me"),
        app_base_url=app_base_url,
        is_serverless=is_serverless,
        upload_dir=os.getenv("UPLOAD_DIR", default_uploads),
        database_url=_build_database_url(),
        mysql_host=os.getenv("MYSQL_HOST", "localhost"),
        mysql_port=int(os.getenv("MYSQL_PORT", "3306")),
        mysql_database=os.getenv("MYSQL_DATABASE", "dischargeloop"),
        mysql_user=os.getenv("MYSQL_USER", "root"),
        redis_uri=redis_uri,
        redis_allowed_prefixes=_parse_redis_prefixes(os.getenv("REDIS_APP_ALLOWED_KEYS", "cache:* app:*")),
        openai_base_url=os.getenv("OPENAI_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/"),
        openai_api_key=os.getenv("OPENAI_API_KEY", ""),
        llm_model_haiku=os.getenv("LLM_MODEL_HAIKU", "anthropic/claude-haiku-5.5"),
        llm_model_sonnet=os.getenv("LLM_MODEL_SONNET", "anthropic/claude-sonnet-5.5"),
        llm_model_opus=os.getenv("LLM_MODEL_OPUS", "anthropic/claude-opus-5.5"),
        heykoala_base_url=os.getenv("HEYKOALA_BASE_URL", "https://worker.heykoala.ai").rstrip("/"),
        heykoala_api_key=os.getenv("HEYKOALA_API_KEY", ""),
        heykoala_from_number=os.getenv("HEYKOALA_FROM_NUMBER", ""),
        heykoala_sip_trunk_id=os.getenv("HEYKOALA_SIP_TRUNK_ID", ""),
        heykoala_webhook_url=webhook_url,
        cloudinary_cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME", "").strip(),
        cloudinary_api_key=os.getenv("CLOUDINARY_API_KEY", "").strip(),
        cloudinary_api_secret=os.getenv("CLOUDINARY_API_SECRET", "").strip(),
        cloudinary_folder=os.getenv("CLOUDINARY_FOLDER", "dischargeloop/call-recordings").strip().strip("/") or "dischargeloop/call-recordings",
        cloudinary_delivery_type=os.getenv("CLOUDINARY_DELIVERY_TYPE", "authenticated").strip() or "authenticated",
        enable_scheduler=enable_scheduler,
        max_call_retries=int(os.getenv("MAX_CALL_RETRIES", "3")),
        retry_interval_minutes=int(os.getenv("RETRY_INTERVAL_MINUTES", "30")),
    )
