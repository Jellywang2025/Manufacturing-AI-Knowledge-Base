from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    database_url: SecretStr


class Settings(DatabaseSettings):
    app_secret_encryption_key: SecretStr
    jwt_signing_key: SecretStr | None = None
    jwt_ttl_minutes: int = Field(default=480, ge=1, le=1440)
    cors_allowed_origins: list[str] = Field(default_factory=list)
    security_csp: str = "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:"
    security_hsts_enabled: bool = False
    security_hsts_max_age: int = Field(default=31536000, ge=1)
    login_window_seconds: int = Field(default=60, ge=5, le=3600)
    login_ip_limit: int = Field(default=16, ge=2, le=1000)
    login_account_limit: int = Field(default=6, ge=2, le=1000)
    login_lock_base_seconds: int = Field(default=15, ge=1, le=300)
    trusted_proxy_cidrs: list[str] = Field(default_factory=list)
    bootstrap_fde_admin_username: str = ""
    bootstrap_fde_admin_password: SecretStr = SecretStr("")
    duckdb_data_dir: Path = Path("data/duckdb")
    ingestion_source_dir: Path | None = None
    storage_backend: Literal["local", "minio"] = "local"
    storage_local_root: Path = Path("data/objects")
    minio_endpoint: str = "minio:9000"
    minio_access_key: SecretStr = SecretStr("")
    minio_secret_key: SecretStr = SecretStr("")
    minio_secure: bool = False
    minio_bucket: str = "knowledge"
    default_llm_base_url: SecretStr = SecretStr("")
    default_llm_api_key: SecretStr = SecretStr("")
    default_llm_model: str = ""
    default_embedding_model: str = ""
    worker_embedding_enabled: bool = False
    worker_embedding_url: str = ""
    worker_embedding_token: SecretStr = SecretStr("")
    worker_embedding_model_dir: Path | None = None
    worker_embedding_port: int = Field(default=8001, ge=1, le=65535)
    llm_mock_mode: bool = False
    ocr_python: Path | None = None
    ocr_models_dir: Path | None = None
    ocr_local_vision_url: SecretStr = SecretStr("")
    ocr_local_vision_model: str = ""
    worker_offline_ocr: bool = False
    worker_date_timeout_seconds: int = Field(default=120, ge=1, le=300)
    worker_backup_interval_seconds: int = Field(default=0, ge=0, le=31 * 86_400)
    worker_backup_root: Path = Path("backups")
    sqlite_inline_worker: bool = False
    frontend_dist_dir: Path = Path(__file__).resolve().parents[3] / "frontend" / "dist"
