import base64
import hashlib
import hmac
import json
import struct
from datetime import UTC, datetime
from xml.etree import ElementTree

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from httpx import Headers, QueryParams

from app.modules.im.provider import CardClick, Credentials, IdentityDenied, external_id


def timestamp(value: str | None, *, milliseconds: bool = False) -> datetime:
    size = 13 if milliseconds else 10
    if value is None or len(value) != size or not value.isascii() or not value.isdecimal():
        raise IdentityDenied()
    at = datetime.fromtimestamp(int(value) / (1000 if milliseconds else 1), UTC)
    if abs((datetime.now(UTC) - at).total_seconds()) > 300:
        raise IdentityDenied()
    return at


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def decode_key(value: str) -> bytes:
    key = base64.b64decode(value + "=", altchars=b"-_", validate=True)
    if len(value) != 43 or len(key) != 32:
        raise ValueError("EncodingAESKey 格式无效")
    return key


def decoded(key: bytes, iv: bytes, encrypted: bytes, block_bits: int) -> bytes:
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    unpad = padding.PKCS7(block_bits).unpadder()
    return unpad.update(decryptor.update(encrypted) + decryptor.finalize()) + unpad.finalize()


def text_field(value: object, *, max_length: int = 512) -> str:
    if not isinstance(value, str) or not value or len(value) > max_length:
        raise IdentityDenied()
    return value


def check(received: object, expected: str) -> None:
    if not isinstance(received, str) or not hmac.compare_digest(
        received.encode(), expected.encode()
    ):
        raise IdentityDenied()


def feishu(config: Credentials, body: bytes, headers: Headers) -> CardClick | str:
    try:
        envelope = json.loads(body)
        # 飞书注册时的 URL 验证仅返回挑战串，绝不产生业务处置。
        if envelope.get("type") == "url_verification":
            check(envelope.get("token"), config.token)
            return text_field(envelope["challenge"])
        signature = headers.get("x-lark-signature")
        at = None
        if signature is not None:
            stamp = text_field(headers.get("x-lark-request-timestamp"), max_length=10)
            at = timestamp(stamp)
            nonce = text_field(headers.get("x-lark-request-nonce"))
            proof = hashlib.sha256((stamp + nonce + config.key).encode() + body).hexdigest()
            check(signature, proof)
        encrypted = base64.b64decode(envelope["encrypt"], validate=True)
        key = hashlib.sha256(config.key.encode()).digest()
        message = json.loads(decoded(key, encrypted[:16], encrypted[16:], 128))
        if message.get("type") == "url_verification":
            check(message.get("token"), config.token)
            return text_field(message["challenge"])
        if at is None:
            raise IdentityDenied()
        header = message["header"]
        check(header["token"], config.token)
        if (
            message["schema"] != "2.0"
            or header["event_type"] != "card.action.trigger"
            or header["app_id"] != config.app
            or header["tenant_key"] != config.tenant
        ):
            raise IdentityDenied()
        timestamp(header["create_time"], milliseconds=True)
        event = message["event"]
        operator = event["operator"]
        action = event["action"]
        value, form = action["value"], action.get("form_value") or {}
        if (
            operator["tenant_key"] != config.tenant
            or not isinstance(value, dict)
            or not isinstance(form, dict)
        ):
            raise IdentityDenied()
        return CardClick(
            "fs:" + digest(text_field(header["event_id"]) + ":" + hashlib.sha256(body).hexdigest()),
            external_id(event["context"]["open_message_id"]),
            external_id(operator["open_id"]),
            text_field(value["action"]),
            at,
            value,
            form,
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        raise IdentityDenied() from None


def dingtalk(config: Credentials, body: bytes, headers: Headers) -> CardClick | str:
    try:
        stamp = text_field(headers.get("x-ddpaas-signature-timestamp"), max_length=13)
        at = timestamp(stamp, milliseconds=True)
        proof = base64.b64encode(
            hmac.digest(config.token.encode(), stamp.encode(), "sha256")
        ).decode()
        check(headers.get("x-ddpaas-signature"), proof)
        payload = json.loads(body)
        if payload.get("type") == "check_url":
            return text_field(payload["content"])
        if payload["type"] != "actionCallback":
            raise IdentityDenied()
        message = json.loads(payload["content"])
        data = message["cardPrivateData"]
        (action,) = data["actionIds"]
        # 厂商协议在信封中携带身份，旧协议只在 content 中携带。两处同时出现时必须相同。
        fields: dict[str, str] = {}
        for field in ("corpId", "outTrackId", "userId"):
            if field in payload and field in message and payload[field] != message[field]:
                raise IdentityDenied()
            fields[field] = text_field(payload.get(field, message.get(field)))
        if fields["corpId"] != config.tenant or not isinstance(data["actionIds"], list):
            raise IdentityDenied()
        values = data.get("params") or {}
        if not isinstance(values, dict):
            raise IdentityDenied()
        return CardClick(
            "dd:" + hashlib.sha256(stamp.encode() + b":" + body).hexdigest(),
            external_id(fields["outTrackId"]),
            external_id(fields["userId"]),
            text_field(action),
            at,
            values,
            {},
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        raise IdentityDenied() from None


def xml(data: bytes) -> ElementTree.Element:
    text = data.decode("utf-8")
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise IdentityDenied()
    root = ElementTree.fromstring(text)
    if root.tag != "xml":
        raise IdentityDenied()
    return root


def wecom_payload(
    config: Credentials, encrypted: str, query: QueryParams
) -> tuple[bytes, datetime]:
    stamp = text_field(query.get("timestamp"), max_length=10)
    at = timestamp(stamp)
    nonce = text_field(query.get("nonce"))
    proof = hashlib.sha1(
        "".join(sorted((config.token, stamp, nonce, encrypted))).encode()
    ).hexdigest()
    check(query.get("msg_signature"), proof)
    key = decode_key(config.key)
    frame = decoded(key, key[:16], base64.b64decode(encrypted, validate=True), 256)
    if len(frame) < 20:
        raise IdentityDenied()
    size = struct.unpack("!I", frame[16:20])[0]
    if not size or frame[20 + size :] != config.tenant.encode():
        raise IdentityDenied()
    return frame[20 : 20 + size], at


def wecom(config: Credentials, body: bytes, query: QueryParams) -> CardClick | str:
    try:
        if not body:
            echo = text_field(query.get("echostr"), max_length=2048)
            challenge, _at = wecom_payload(config, echo, query)
            return challenge.decode()
        envelope = xml(body)
        encrypted = text_field(envelope.findtext("Encrypt"), max_length=65_536)
        clear, at = wecom_payload(config, encrypted, query)
        message = xml(clear)
        if (
            envelope.findtext("ToUserName") != config.tenant
            or message.findtext("ToUserName") != config.tenant
            or message.findtext("AgentID") != config.app
            or message.findtext("MsgType") != "event"
            or message.findtext("Event") != "template_card_event"
        ):
            raise IdentityDenied()
        timestamp(message.findtext("CreateTime"))
        credential = text_field(message.findtext("ResponseCode"))
        return CardClick(
            "wx:" + digest(credential),
            external_id(message.findtext("TaskId")),
            external_id(message.findtext("FromUserName")),
            text_field(message.findtext("EventKey")),
            at,
            {},
            {},
            credential,
        )
    except (ElementTree.ParseError, KeyError, TypeError, ValueError):
        raise IdentityDenied() from None
