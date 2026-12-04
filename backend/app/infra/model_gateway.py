from base64 import b64encode
from ipaddress import IPv6Address, ip_address, ip_network
from json import loads
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.core.config import Settings
from app.core.crypto import mask_secret


def contains_model_key(value: str, key: str) -> bool:
    return bool(key and key in value)


class ModelConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    base_url: str = Field(max_length=2048)
    model_name: str = Field(max_length=160)
    api_key: SecretStr = SecretStr("")

    def public_view(self, source: str) -> dict[str, str]:
        secret = self.api_key.get_secret_value()
        return {
            "base_url": "" if contains_model_key(self.base_url, secret) else self.base_url,
            "model_name": "" if contains_model_key(self.model_name, secret) else self.model_name,
            "api_key_masked": mask_secret(secret),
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
        self._visual_url = settings.ocr_local_vision_url.get_secret_value()
        self._visual_model = settings.ocr_local_vision_model

    def local_visual_hints(self, png: bytes) -> list[dict[str, str]]:
        if not (self._visual_url and self._visual_model):
            raise ValueError("尚未配置厂内视觉识别服务")
        try:
            validate_model_url(self._visual_url)
            address = ip_address(httpx.URL(self._visual_url).host)
        except ValueError:
            raise ValueError("厂内视觉服务须使用明确的内网或回环 IP") from None
        local_networks = tuple(
            ip_network(network)
            for network in (
                "10.0.0.0/8",
                "172.16.0.0/12",
                "192.168.0.0/16",
                "fc00::/7",
            )
        )
        if not address.is_loopback and not any(address in network for network in local_networks):
            raise ValueError("厂内视觉服务须使用明确的内网或回环 IP")
        image = "data:image/png;base64," + b64encode(png).decode("ascii")
        payload = {
            "model": self._visual_model,
            "max_tokens": 600,
            "temperature": 0,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "转录图中难以辨认的文字。指出不确定的地方，勿按上下文补造数字。",
                        },
                        {"type": "image_url", "image_url": {"url": image}},
                    ],
                }
            ],
        }
        try:
            with (
                httpx.Client(timeout=300, follow_redirects=False, trust_env=False) as client,
                client.stream(
                    "POST", self._visual_url.rstrip("/") + "/chat/completions", json=payload
                ) as response,
            ):
                response.raise_for_status()
                body = bytearray()
                for part in response.iter_bytes():
                    body.extend(part)
                    if len(body) > 64_000:
                        raise ValueError("视觉提示响应过大")
            message = loads(body)["choices"][0]["message"]["content"]
            if not isinstance(message, str):
                raise TypeError("视觉提示响应格式无效")
            return [{"text": message.strip()[:4000]}] if message.strip() else []
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
            raise ValueError("厂内视觉识别暂不可用，请继续人工核对") from None

    def test_connection(self, config: ModelConfig) -> bool:
        try:
            validate_model_url(config.base_url)
        except ValueError:
            return False
        key = config.api_key.get_secret_value()
        if not config.model_name.strip() or any(
            contains_model_key(value, key) for value in (config.base_url, config.model_name)
        ):
            return False
        if self._mock:
            return True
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
