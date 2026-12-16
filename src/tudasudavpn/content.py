"""Editable copy and a bot-specific welcome photo."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tudasudavpn.bot_store import metadata
from tudasudavpn.device_guides import GUIDES

WELCOME = (
    "Здравствуйте! Это tuda suda VPN.\n\n"
    "Здесь можно посмотреть тарифы, найти свой ключ и настроить VPN на устройстве. "
    "Если подключаетесь впервые, начните с раздела «Как подключиться».\n\n"
    "Есть вопрос об оплате или подключении? Напишите нам через «Поддержку»."
)
INSTRUCTIONS = (
    "Как подключить VPN\n\n"
    "1. Установите VPN-приложение с поддержкой VLESS и REALITY.\n"
    "2. В разделе «Моя подписка» возьмите ключ, QR-код или ссылку подписки, "
    "если она доступна. Добавьте профиль в приложение.\n"
    "3. Включите VPN и откройте знакомый сайт, чтобы проверить соединение.\n\n"
    "Ниже есть отдельные шаги для телефона, компьютера, телевизора и роутера."
)
FAQ = (
    "Частые вопросы\n\n"
    "Где взять ключ?\n"
    "Откройте «Моя подписка». Когда доступ будет готов, там появятся ключ и QR-код.\n\n"
    "Оплата прошла, а ключа ещё нет. Что делать?\n"
    "Проверьте статус заказа на сайте и снова откройте «Моя подписка». "
    "Если доступ так и не появился, напишите в поддержку и укажите номер заказа.\n\n"
    "Что делать, если VPN не подключается?\n"
    "Проверьте срок подписки, интернет и выбранный профиль. "
    "Если ключ менялся, добавьте его заново. "
    "Когда это не помогает, пришлите в поддержку модель устройства и текст ошибки.\n\n"
    "Что делать, если кто-то получил мой ключ?\n"
    "Откройте «Моя подписка» и выберите «Перевыпустить ключ», если кнопка доступна. "
    "Затем добавьте новый ключ на своих устройствах. Если у другого человека оказалась "
    "ссылка подписки, замените и её."
)
LABELS = {
    "welcome": "Приветствие", "photo": "Фото приветствия",
    "instructions": "Инструкция", "faq": "Частые вопросы",
    "catalog_button": "Кнопка «Тарифы»", "subscription_button": "Кнопка «Моя подписка»",
    "instructions_button": "Кнопка «Как подключиться»", "support_button": "Кнопка «Поддержка»",
    "news_button": "Кнопка «Новости»", "faq_button": "Кнопка «Частые вопросы»",
    **{key: f"Инструкция: {label}" for key, (label, _) in GUIDES.items()},
}
LIMITS = {
    "welcome": 800, "instructions": 1400, "faq": 1400, "photo": 512,
    **{key: 3000 for key in GUIDES},
}
content_items = sa.Table(
    "bot_content_items", metadata,
    sa.Column("key", sa.String(32), primary_key=True),
    sa.Column("value", sa.Text()),
    sa.Column("revision", sa.BigInteger(), nullable=False),
    sa.Column("updated_by", sa.BigInteger(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.CheckConstraint("revision > 0", name="ck_bot_content_revision"),
)


class ContentConflict(Exception):
    """Unknown setting, invalid content or stale editor."""


def validate_content(key: str, revision: int, value: str | None, *, photo: bool = False):
    if key not in LABELS or revision < 0 or (value is not None and photo != (key == "photo")):
        raise ContentConflict
    if value is not None:
        value = value.strip()
        multiline = key in {"welcome", "instructions", "faq"} or key in GUIDES
        if (not value or any(not c.isprintable() and not (multiline and c == "\n")
                             for c in value)
                or len(value.encode("utf-16-le")) // 2 > LIMITS.get(key, 48)):
            raise ContentConflict
    return value


class Content:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    async def read(self, *keys: str):
        async with self.engine.connect() as db:
            rows = await db.execute(sa.select(content_items).where(content_items.c.key.in_(keys)))
            return {row["key"]: row for row in rows.mappings()}

    async def set(
        self, actor: int, key: str, revision: int, value: str | None, *, photo: bool = False,
        db: AsyncConnection | None = None,
    ) -> None:
        value = validate_content(key, revision, value, photo=photo)
        if db is None:
            async with self.engine.begin() as connection:
                return await self.set(actor, key, revision, value, photo=photo, db=connection)
        if revision == 0:
            stmt = insert(content_items).values(
                key=key, revision=1, value=value, updated_by=actor,
            ).on_conflict_do_nothing(index_elements=[content_items.c.key])
        else:
            stmt = content_items.update().where(
                content_items.c.key == key, content_items.c.revision == revision,
            ).values(
                value=value, revision=revision + 1, updated_by=actor,
                updated_at=sa.func.now(),
            )
        result = await db.execute(stmt.returning(content_items.c.key))
        if result.scalar_one_or_none() is None:
            raise ContentConflict


def value_or(rows, key: str, fallback: str = "") -> str:
    return (rows.get(key) or {}).get("value") or fallback
