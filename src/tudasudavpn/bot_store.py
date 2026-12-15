from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

metadata = sa.MetaData()
users = sa.Table(
    "telegram_users", metadata,
    sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=False),
    sa.Column("registered_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.CheckConstraint("id > 0 AND id < 4503599627370496", name="ck_telegram_user_id"),
)
plans = sa.Table(
    "vpn_plans", metadata,
    sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
    sa.Column("name", sa.String(100), nullable=False),
    sa.Column("duration_days", sa.Integer(), nullable=False),
    sa.Column("price_stars", sa.Integer(), nullable=False),
    sa.Column("published", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.CheckConstraint("length(btrim(name)) > 0", name="ck_vpn_plan_name"),
    sa.CheckConstraint("duration_days > 0 AND price_stars > 0", name="ck_vpn_plan_terms"),
)
subscriptions = sa.Table(
    "vpn_subscriptions", metadata,
    sa.Column("user_id", sa.ForeignKey(users.c.id), primary_key=True, autoincrement=False),
    sa.Column("plan_name", sa.String(100), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("revoked_at", sa.DateTime(timezone=True)),
    sa.Column("encrypted_config", sa.LargeBinary()),
)
settings = sa.Table(
    "bot_settings", metadata,
    sa.Column("name", sa.String(64), primary_key=True),
    sa.Column("value", sa.String(1000), nullable=False),
)


@dataclass(frozen=True)
class Plan:
    name: str
    duration_days: int
    price_stars: int
    published: bool


@dataclass(frozen=True)
class Subscription:
    plan_name: str
    expires_at: datetime
    active: bool
    has_config: bool


@dataclass(frozen=True)
class Overview:
    users: int
    published_plans: int
    active_subscriptions: int


def active_subscription():
    return subscriptions.c.revoked_at.is_(None) & (subscriptions.c.expires_at > sa.func.now())


class BotStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def register(self, user_id: int) -> None:
        statement = insert(users).values(id=user_id).on_conflict_do_nothing(index_elements=["id"])
        async with self.engine.begin() as connection:
            await connection.execute(statement)

    async def list_plans(self, offset: int, limit: int, *, include_hidden: bool) -> list[Plan]:
        query = sa.select(
            plans.c.name, plans.c.duration_days, plans.c.price_stars, plans.c.published,
        ).order_by(plans.c.id).offset(offset).limit(limit)
        if not include_hidden:
            query = query.where(plans.c.published)
        async with self.engine.connect() as connection:
            return [Plan(*row) for row in await connection.execute(query)]

    async def subscription(self, user_id: int) -> Subscription | None:
        query = sa.select(
            subscriptions.c.plan_name, subscriptions.c.expires_at,
            active_subscription(), subscriptions.c.encrypted_config.is_not(None),
        ).where(subscriptions.c.user_id == user_id)
        async with self.engine.connect() as connection:
            row = (await connection.execute(query)).one_or_none()
        return Subscription(*row) if row else None

    async def active_config(self, user_id: int) -> bytes | None:
        query = sa.select(subscriptions.c.encrypted_config).where(
            subscriptions.c.user_id == user_id, active_subscription(),
        )
        async with self.engine.connect() as connection:
            return await connection.scalar(query)

    async def support_contact(self) -> str | None:
        query = sa.select(settings.c.value).where(settings.c.name == "support_contact")
        async with self.engine.connect() as connection:
            return await connection.scalar(query)

    async def overview(self) -> Overview:
        query = sa.select(
            sa.select(sa.func.count()).select_from(users).scalar_subquery(),
            sa.select(sa.func.count()).where(plans.c.published).scalar_subquery(),
            sa.select(sa.func.count()).where(active_subscription()).scalar_subquery(),
        )
        async with self.engine.connect() as connection:
            return Overview(*(await connection.execute(query)).one())
