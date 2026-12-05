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
    bootstrap_fde_admin_username: str = ""
    bootstrap_fde_admin_password: SecretStr = SecretStr("")
    duckdb_data_dir: Path = Path("data/duckdb")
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
    llm_mock_mode: bool = False
    ocr_python: Path | None = None
    ocr_models_dir: Path | None = None
    ocr_local_vision_url: SecretStr = SecretStr("")
    ocr_local_vision_model: str = ""
    frontend_dist_dir: Path = Path(__file__).resolve().parents[3] / "frontend" / "dist"
