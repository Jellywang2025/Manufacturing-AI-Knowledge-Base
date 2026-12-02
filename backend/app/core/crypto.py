from cryptography.fernet import Fernet, InvalidToken


class CredentialCipher:
    def __init__(self, key: str):
        try:
            self._fernet = Fernet(key.encode("ascii"))
        except ValueError:
            raise ValueError("APP_SECRET_ENCRYPTION_KEY 必须是有效的 Fernet 密钥") from None

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, value: str) -> str:
        try:
            return self._fernet.decrypt(value.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError):
            raise ValueError("无法读取已加密的凭据") from None


def mask_secret(value: str) -> str:
    if not value:
        return ""
    return "****" + (value[-4:] if len(value) > 4 else "")
