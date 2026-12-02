from ipaddress import IPv6Address, ip_address
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, SecretStr

from app.core.config import Settings
from app.core.crypto import mask_secret


class ModelConfig(BaseModel):
    base_url: str = Field(max_length=2048)
    model_name: str = Field(max_length=160)
    api_key: SecretStr = SecretStr("")

    def public_view(self, source: str) -> dict[str, str]:
        secret = self.api_key.get_secret_value()
        mask = mask_secret(secret)
        return {
            "base_url": self.base_url.replace(secret, mask) if len(secret) > 4 else self.base_url,
            "model_name": self.model_name.replace(secret, mask)
            if len(secret) > 4
            else self.model_name,
            "api_key_masked": mask,
            "source": source,
        }


def validate_model_url(value: str) -> None:
    try:
        parts = urlsplit(value)
        port = parts.port
        if (
            parts.scheme in {"http", "https"}
            and parts.hostname
            and not parts.username
            and "@" not in parts.netloc
            and "?" not in value
            and "#" not in value
            and not any(character.isspace() or ord(character) < 32 for character in value)
            and "\\" not in value
            and (port is None or port > 0)
        ):
            url = httpx.URL(value)
            if _valid_model_host(url.host):
                return
    except (ValueError, httpx.InvalidURL):
        pass
    raise ValueError("模型服务地址必须为有效的 HTTP 或 HTTPS 地址，且不能内嵌凭据")


def _valid_model_host(host: str) -> bool:
    try:
        address = ip_address(host)
    except ValueError:
        return bool(host)
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    # 厂内 HTTP 模型允许内网和回环地址，链路本地及未指定地址不可配置。
    return not (address.is_link_local or address.is_unspecified)


def model_origin(value: str) -> tuple[str, str, int | None]:
    url = httpx.URL(value)
    return url.scheme, url.host, url.port


class ModelGateway:
    def __init__(self, settings: Settings):
        base_url = settings.default_llm_base_url.get_secret_value()
        if base_url:
            validate_model_url(base_url)
        self.default = ModelConfig(
            base_url=base_url,
            model_name=settings.default_llm_model,
            api_key=settings.default_llm_api_key,
        )
        self._mock = settings.llm_mock_mode

    def test_connection(self, config: ModelConfig) -> bool:
        try:
            validate_model_url(config.base_url)
        except ValueError:
            return False
        if not config.model_name.strip():
            return False
        if self._mock:
            return True
        key = config.api_key.get_secret_value()
        if len(key) > 4 and key in config.base_url:
            return False
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        try:
            with (
                httpx.Client(timeout=5, follow_redirects=False, trust_env=False) as client,
                client.stream(
                    "GET", config.base_url.rstrip("/") + "/models", headers=headers
                ) as response,
            ):
                return response.is_success
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            return False
