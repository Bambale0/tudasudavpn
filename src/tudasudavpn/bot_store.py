from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

metadata = sa.MetaData()
users = sa.Table(
    "telegram_users", metadata,
    sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=False),
    sa.Column("registered_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("blocked", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column("broadcast_opt_in", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column("access_revision", sa.BigInteger(), nullable=False, server_default="1"),
    sa.Column("access_epoch", sa.BigInteger(), nullable=False, server_default="1"),
    sa.CheckConstraint("access_epoch > 0", name="ck_telegram_access_epoch"),
    sa.CheckConstraint("access_revision > 0", name="ck_telegram_access_revision"),
    sa.CheckConstraint("id > 0 AND id < 4503599627370496", name="ck_telegram_user_id"),
)
access_events = sa.Table(
    "customer_access_events", metadata,
    sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
    sa.Column("user_id", sa.ForeignKey(users.c.id), nullable=False),
    sa.Column("actor_id", sa.BigInteger(), nullable=False),
    sa.Column("action", sa.String(16), nullable=False),
    sa.Column("access_revision", sa.BigInteger(), nullable=False),
    sa.Column("node_id", sa.Uuid()),
    sa.Column("node_revision", sa.BigInteger()),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.UniqueConstraint("user_id", "access_revision", name="uq_customer_access_revision"),
)
sa.Index("ix_customer_access_user", access_events.c.user_id, access_events.c.id)

key_reissues = sa.Table(
    "vpn_key_reissues", metadata,
    sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
    sa.Column("user_id", sa.ForeignKey(users.c.id), nullable=False),
    sa.Column("key_id", sa.Uuid(), nullable=False),
    sa.Column("node_id", sa.Uuid(), nullable=False),
    sa.Column("node_revision", sa.BigInteger(), nullable=False),
    sa.Column("access_revision", sa.BigInteger(), nullable=False),
    sa.Column("next_attempt", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("processed_at", sa.DateTime(timezone=True)),
    sa.Column("review_reason", sa.String(64)),
)
sa.Index("uq_pending_key_reissue", key_reissues.c.user_id, unique=True,
         postgresql_where=sa.and_(key_reissues.c.processed_at.is_(None),
                                   key_reissues.c.review_reason.is_(None)))
sa.Index("ix_key_reissue_due", key_reissues.c.next_attempt, key_reissues.c.id,
         postgresql_where=sa.and_(key_reissues.c.processed_at.is_(None),
                                   key_reissues.c.review_reason.is_(None)))


def pending_key_reissue(user_id: int):
    return sa.exists(sa.select(1).where(
        key_reissues.c.user_id == user_id, key_reissues.c.processed_at.is_(None),
        key_reissues.c.review_reason.is_(None),
    ))


plans = sa.Table(
    "vpn_plans", metadata,
    sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
    sa.Column("name", sa.String(100), nullable=False),
    sa.Column("duration_days", sa.Integer(), nullable=False),
    sa.Column("price_stars", sa.Integer(), nullable=False),
    sa.Column("price_kopecks", sa.BigInteger()),
    sa.CheckConstraint("price_kopecks > 0", name="ck_vpn_plan_rub_price"),
    sa.Column("published", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column("admin_only", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
    sa.Column("creation_request", sa.String(64)),
    sa.UniqueConstraint("creation_request", name="uq_vpn_plans_creation_request"),
    sa.CheckConstraint("revision > 0", name="ck_vpn_plan_revision"),
    sa.CheckConstraint("length(btrim(name)) > 0", name="ck_vpn_plan_name"),
    sa.CheckConstraint("duration_days > 0 AND price_stars > 0", name="ck_vpn_plan_terms"),
)
plan_events = sa.Table(
    "plan_events", metadata,
    sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
    sa.Column("plan_id", sa.ForeignKey(plans.c.id), nullable=False),
    sa.Column("actor_id", sa.BigInteger(), nullable=False),
    sa.Column("action", sa.String(32), nullable=False),
    sa.Column("details", JSONB(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
)
sa.Index("ix_plan_events_plan_id", plan_events.c.plan_id)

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
    id: int
    revision: int
    price_kopecks: int | None
    admin_only: bool = False


@dataclass(frozen=True)
class PlanTerms:
    name: str
    duration_days: int
    price_stars: int

    def __post_init__(self) -> None:
        if not (1 <= len(self.name) <= 100 and self.name == self.name.strip()
                and self.name.isprintable() and "|" not in self.name):
            raise ValueError("Invalid name")
        for value in (self.duration_days, self.price_stars):
            if type(value) is not int or not 1 <= value <= 2147483647:
                raise ValueError("Invalid plan terms")


class PlanConflict(Exception):
    """Selected tariff changed or no longer exists."""


def plan_columns():
    return (
        plans.c.name, plans.c.duration_days, plans.c.price_stars,
        plans.c.published, plans.c.id, plans.c.revision, plans.c.price_kopecks,
        plans.c.admin_only,
    )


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
    allowed = sa.exists(sa.select(1).select_from(users).where(
        users.c.id == subscriptions.c.user_id, users.c.blocked.is_(False),
    )).correlate(subscriptions)
    return (subscriptions.c.revoked_at.is_(None)
            & (subscriptions.c.expires_at > sa.func.now()) & allowed)


class BotStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def register(self, user_id: int) -> None:
        statement = insert(users).values(id=user_id).on_conflict_do_nothing(index_elements=["id"])
        async with self.engine.begin() as connection:
            await connection.execute(statement)

    async def list_plans(
        self, offset: int, limit: int, *, include_hidden: bool, rub_only: bool = False,
        include_admin_only: bool = False,
    ) -> list[Plan]:
        query = sa.select(*plan_columns()).order_by(plans.c.id).offset(offset).limit(limit)
        if not include_hidden:
            query = query.where(plans.c.published)
            if not include_admin_only:
                query = query.where(~plans.c.admin_only)
        if rub_only:
            query = query.where(plans.c.price_kopecks > 0)
        async with self.engine.connect() as connection:
            return [Plan(*row) for row in await connection.execute(query)]

    async def plan(self, plan_id: int) -> Plan | None:
        async with self.engine.connect() as connection:
            row = (await connection.execute(
                sa.select(*plan_columns()).where(plans.c.id == plan_id)
            )).one_or_none()
        return Plan(*row) if row else None

    @asynccontextmanager
    async def _transaction(self, db: AsyncConnection | None = None):
        if db is not None:
            yield db
        else:
            async with self.engine.begin() as connection:
                yield connection

    async def create_plan(
        self, actor_id: int, message_id: int, terms: PlanTerms, *,
        db: AsyncConnection | None = None,
    ) -> Plan:
        request = f"{actor_id}:{message_id}"
        async with self._transaction(db) as connection:
            statement = insert(plans).values(
                **asdict(terms), creation_request=request,
            ).on_conflict_do_nothing(
                index_elements=[plans.c.creation_request],
            ).returning(*plan_columns())
            row = (await connection.execute(statement)).one_or_none()
            if row is None:
                row = (await connection.execute(
                    sa.select(*plan_columns()).where(plans.c.creation_request == request)
                )).one()
                return Plan(*row)
            result = Plan(*row)
            await connection.execute(plan_events.insert().values(
                plan_id=result.id, actor_id=actor_id, action="create",
                details={"after": asdict(result)},
            ))
            return result

    async def _change_plan(
        self, actor_id: int, plan_id: int, revision: int, action: str, values: dict,
        *, db: AsyncConnection | None = None,
    ) -> Plan:
        async with self._transaction(db) as connection:
            row = (await connection.execute(
                sa.select(*plan_columns()).where(plans.c.id == plan_id).with_for_update()
            )).one_or_none()
            if row is None or row.revision != revision:
                raise PlanConflict
            before = Plan(*row)
            if all(getattr(before, field) == value for field, value in values.items()):
                return before
            statement = plans.update().where(plans.c.id == plan_id).values(
                **values, revision=revision + 1,
            ).returning(*plan_columns())
            after = Plan(*(await connection.execute(statement)).one())
            await connection.execute(plan_events.insert().values(
                plan_id=plan_id, actor_id=actor_id, action=action,
                details={"before": asdict(before), "after": asdict(after)},
            ))
            return after

    async def edit_plan(
        self, actor_id: int, plan_id: int, revision: int, terms: PlanTerms,
        *, db: AsyncConnection | None = None,
    ) -> Plan:
        return await self._change_plan(actor_id, plan_id, revision, "edit", asdict(terms), db=db)

    async def set_rub_price(
        self, actor_id: int, plan_id: int, revision: int, kopecks: int,
        *, db: AsyncConnection | None = None,
    ) -> Plan:
        if type(kopecks) is not int or not 1 <= kopecks <= 2**63 - 1:
            raise ValueError("Invalid RUB price")
        return await self._change_plan(
            actor_id, plan_id, revision, "edit_rub_price", {"price_kopecks": kopecks}, db=db,
        )

    async def set_plan_visibility(
        self, actor_id: int, plan_id: int, revision: int, published: bool,
    ) -> Plan:
        return await self._change_plan(
            actor_id, plan_id, revision, "publish" if published else "hide",
            {"published": published},
        )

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
            sa.select(sa.func.count()).where(plans.c.published, ~plans.c.admin_only)
            .scalar_subquery(),
            sa.select(sa.func.count()).where(active_subscription()).scalar_subquery(),
        )
        async with self.engine.connect() as connection:
            return Overview(*(await connection.execute(query)).one())
