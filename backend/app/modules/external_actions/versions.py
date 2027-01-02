"""持久化业务键和端口使用的事实版本。"""

from hashlib import sha256
from json import dumps


def stamp(value: object) -> str:
    return sha256(
        dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()
    ).hexdigest()
