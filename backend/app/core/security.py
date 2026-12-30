import hashlib
import hmac
import secrets
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from math import ceil
from threading import Lock
from time import monotonic
from uuid import uuid4

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.audit_actions import AuditRequest, audit_request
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

    def issue(
        self, user_id: int, version: int, *, im_binding: tuple[int, int] | None = None,
    ) -> str:
        now = datetime.now(UTC)
        extra = {"im": list(im_binding)} if im_binding is not None else {}
        return jwt.encode(
            {
                "iss": JWT_ISSUER,
                "sub": str(user_id),
                "ver": version,
                "jti": secrets.token_urlsafe(16),
                "iat": now,
                "exp": now + self._lifetime,
                **extra,
            },
            self._key,
            algorithm="HS256",
        )

    def verify(self, token: str) -> tuple[int, int]:
        session = self.session(token)
        return session.user_id, session.version

    def session(self, token: str) -> "WebSession":
        try:
            payload = jwt.decode(
                token,
                self._key,
                algorithms=["HS256"],
                issuer=JWT_ISSUER,
                options={"require": ["sub", "iss", "iat", "exp", "ver", "jti"]},
            )
            user_id = int(payload["sub"])
            version = payload["ver"]
            if user_id <= 0 or type(version) is not int or version < 0:
                raise ValueError
            identifier = hashlib.sha256(payload["jti"].encode("utf-8")).hexdigest()
            binding = payload.get("im")
            if "im" in payload and (
                not isinstance(binding, list) or len(binding) != 2
                or any(type(value) is not int or not 0 < value <= 2_147_483_647 for value in binding)
            ):
                raise ValueError
            return WebSession(
                user_id, version, identifier, datetime.fromtimestamp(payload["exp"], UTC),
                (binding[0], binding[1]) if binding else None,
            )
        except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError, OSError):
            raise ValueError("登录凭证无效或已过期") from None


@dataclass(frozen=True, slots=True)
class WebSession:
    user_id: int
    version: int
    identifier: str
    expires_at: datetime
    im_binding: tuple[int, int] | None = None


def hash_mcp_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_mcp_token() -> tuple[str, str]:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return token, hash_mcp_token(token)


class SecurityHeaders:
    def __init__(self, app: ASGIApp, settings: Settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        peer = scope.get("client")
        ip = None
        if peer:
            try:
                addr = ip_address(peer[0])
                if isinstance(addr, IPv6Address):
                    addr = addr.ipv4_mapped or addr
                ip = str(addr).split("%", 1)[0]
            except ValueError:
                pass
        trace = AuditRequest(uuid4().hex, ip)

        async def write(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = trace.request_id
                headers["Content-Security-Policy"] = self.settings.security_csp
                headers["X-Frame-Options"] = "DENY"
                headers["X-Content-Type-Options"] = "nosniff"
                if self.settings.security_hsts_enabled and scope["scheme"] == "https":
                    headers["Strict-Transport-Security"] = (
                        f"max-age={self.settings.security_hsts_max_age}"
                    )
            await send(message)

        current = audit_request.set(trace)
        try:
            await self.app(scope, receive, write)
        finally:
            audit_request.reset(current)


@dataclass(slots=True)
class LoginBucket:
    failures: deque[float] = field(default_factory=deque)
    in_flight: int = 0
    locked_until: float = 0
    strikes: int = 0
    last_seen: float = 0


type LoginKey = tuple[str, str]


class LoginGuard:
    """对单个应用实例的认证请求先占位，再运行密码校验。"""

    def __init__(self, settings: Settings):
        self.window = settings.login_window_seconds
        self.limits = {"ip": settings.login_ip_limit, "account": settings.login_account_limit}
        self.base_delay = settings.login_lock_base_seconds
        self.trusted_proxies = tuple(ip_network(value, strict=False) for value in settings.trusted_proxy_cidrs)
        self._limit_keys = 32_768
        self._in_flight = 0
        self._buckets: dict[LoginKey, LoginBucket] = {}
        self._lock = Lock()
        self._sweep_after = 0.0

    def client_ip(self, peer: str, forwarded: list[str]) -> str:
        def parse(value: str) -> IPv4Address | IPv6Address:
            if "%" in value:
                raise ValueError
            address = ip_address(value)
            return (address.ipv4_mapped or address) if isinstance(address, IPv6Address) else address

        try:
            direct = parse(peer)
        except ValueError:
            return "unknown"
        if (
            not any(direct in network for network in self.trusted_proxies)
            or len(forwarded) != 1
            or len(forwarded[0]) > 4096
        ):
            return str(direct)
        try:
            hops = [parse(value.strip()) for value in forwarded[0].split(",")]
        except ValueError:
            return str(direct)
        for hop in reversed(hops):
            if not any(hop in network for network in self.trusted_proxies):
                return str(hop)
        return str(direct)

    def _expire_failures(self, state: LoginBucket, now: float) -> None:
        while state.failures and state.failures[0] <= now - self.window:
            state.failures.popleft()

    def begin(self, keys: tuple[LoginKey, ...]) -> int:
        now = monotonic()
        with self._lock:
            if now >= self._sweep_after:
                self._buckets = {
                    key: value
                    for key, value in self._buckets.items()
                    if value.in_flight
                    or now - max(value.last_seen, value.locked_until) <= max(self.window, 900)
                }
                self._sweep_after = now + min(self.window, 30)
            retry = 0
            for key in keys:
                state = self._buckets.get(key)
                if state is None:
                    continue
                self._expire_failures(state, now)
                if now - max(state.last_seen, state.locked_until) > 900:
                    state.strikes = 0
                if state.locked_until > now:
                    retry = max(retry, ceil(state.locked_until - now))
                elif state.in_flight + len(state.failures) >= self.limits[key[0]]:
                    retry = max(retry, 1)
            if retry:
                return retry
            if self._in_flight >= 16:
                return 1
            if (
                len(self._buckets) + sum(key not in self._buckets for key in keys)
                > self._limit_keys
            ):
                return max(1, ceil(self._sweep_after - now))
            for key in keys:
                state = self._buckets.setdefault(key, LoginBucket())
                state.in_flight += 1
                state.last_seen = now
            self._in_flight += 1
        return 0

    def finish(self, keys: tuple[LoginKey, ...], succeeded: bool | None) -> None:
        now = monotonic()
        with self._lock:
            self._in_flight -= 1
            for key in keys:
                state = self._buckets[key]
                state.in_flight -= 1
                state.last_seen = now
                if succeeded is True and key[0] == "account" and state.locked_until <= now:
                    state.failures.clear()
                    state.strikes = 0
                if succeeded is not False or state.locked_until > now:
                    if not state.in_flight and not state.failures and not state.strikes:
                        self._buckets.pop(key)
                    continue
                self._expire_failures(state, now)
                state.failures.append(now)
                if len(state.failures) >= self.limits[key[0]]:
                    state.locked_until = now + min(900, self.base_delay * 2**state.strikes)
                    state.strikes = min(10, state.strikes + 1)
                    state.failures.clear()
