import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError

from app.core.config import Settings

TOKEN_PREFIX = "mcp_"
JWT_ISSUER = "manufacturing-knowledge-center"
_password_hasher = PasswordHasher()
_dummy_password_hash = _password_hasher.hash(secrets.token_urlsafe(32))


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def verify_password(password: str, password_hash: str | None) -> bool:
    try:
        return _password_hasher.verify(password_hash or _dummy_password_hash, password)
    except (VerificationError, ValueError):
        return False


class SessionTokens:
    def __init__(self, settings: Settings):
        signing_key = settings.jwt_signing_key
        if signing_key and signing_key.get_secret_value():
            self._key = signing_key.get_secret_value().encode("utf-8")
            if len(self._key) < 32:
                raise ValueError("JWT_SIGNING_KEY 至少需要 32 字节")
        else:
            self._key = hmac.digest(
                settings.app_secret_encryption_key.get_secret_value().encode("ascii"),
                b"makb/web-session/v1",
                "sha256",
            )
        self._lifetime = timedelta(minutes=settings.jwt_ttl_minutes)

    def issue(self, user_id: int, version: int) -> str:
        now = datetime.now(UTC)
        return jwt.encode(
            {
                "iss": JWT_ISSUER,
                "sub": str(user_id),
                "ver": version,
                "iat": now,
                "exp": now + self._lifetime,
            },
            self._key,
            algorithm="HS256",
        )

    def verify(self, token: str) -> tuple[int, int]:
        try:
            payload = jwt.decode(
                token,
                self._key,
                algorithms=["HS256"],
                issuer=JWT_ISSUER,
                options={"require": ["sub", "iss", "iat", "exp", "ver"]},
            )
            user_id = int(payload["sub"])
            version = payload["ver"]
            if user_id <= 0 or type(version) is not int or version < 0:
                raise ValueError
            return user_id, version
        except (jwt.InvalidTokenError, ValueError):
            raise ValueError("登录凭证无效或已过期") from None


def hash_mcp_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_mcp_token() -> tuple[str, str]:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return token, hash_mcp_token(token)
