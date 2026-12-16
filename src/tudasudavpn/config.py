from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import quote

from cryptography.fernet import Fernet, InvalidToken


def decrypt_vless_config(cipher: Fernet, encrypted: bytes | None) -> str | None:
    if encrypted is None:
        return None
    try:
        config = cipher.decrypt(encrypted)
    except InvalidToken:
        return None
    if (8 < len(config) <= 1024 and config.startswith(b"vless://")
            and all(33 <= byte <= 126 for byte in config)):
        return config.decode("ascii")
    return None


def branded_vless_uri(uri: str, title: str) -> str:
    """Change only the display fragment; preserve the actual connection exactly."""
    return uri.partition("#")[0] + "#" + quote(title, safe="")


def parse_admin_ids(raw: str) -> frozenset[int]:
    if not raw.strip():
        return frozenset()
    ids = set()
    for part in raw.split(","):
        value = part.strip()
        if not value.isascii() or not value.isdecimal():
            raise ValueError("ADMIN_IDS must contain comma-separated positive integer IDs")
        user_id = int(value)
        if not 0 < user_id < 2**52:
            raise ValueError("ADMIN_IDS contains an invalid Telegram user ID")
        ids.add(user_id)
    return frozenset(ids)


@dataclass(frozen=True)
class Settings:
    bot_token: str = field(repr=False)
    admin_ids: frozenset[int]

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Settings":
        token = env.get("BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("BOT_TOKEN is required")
        return cls(bot_token=token, admin_ids=parse_admin_ids(env.get("ADMIN_IDS", "")))


def can_admin(user_id: int | None, chat_type: str, admin_ids: frozenset[int]) -> bool:
    return chat_type == "private" and user_id is not None and user_id in admin_ids
