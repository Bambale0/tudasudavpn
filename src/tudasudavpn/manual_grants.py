"""Auditable, confirmed manual entitlement requests; no payment rows are created."""

from datetime import timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tudasudavpn.access_policy import revoked_after
from tudasudavpn.bot_store import metadata, plans, users

grants = sa.Table(
    "manual_grants", metadata,
    sa.Column("id", sa.Uuid(), primary_key=True),
    sa.Column("request_key", sa.String(64), nullable=False, unique=True),
    sa.Column("actor_id", sa.BigInteger(), nullable=False),
    sa.Column("user_id", sa.ForeignKey(users.c.id), nullable=False),
    sa.Column("access_revision", sa.BigInteger(), nullable=False),
    sa.Column("plan_id", sa.ForeignKey(plans.c.id), nullable=False),
    sa.Column("plan_revision", sa.BigInteger(), nullable=False),
    sa.Column("plan_name", sa.String(100), nullable=False),
    sa.Column("duration_days", sa.Integer(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("confirmed_at", sa.DateTime(timezone=True)),
    sa.Column("canceled_at", sa.DateTime(timezone=True)),
    sa.Column("next_attempt", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("node_revision", sa.BigInteger()),
    sa.Column("target_expires_at", sa.DateTime(timezone=True)),
    sa.Column("processed_at", sa.DateTime(timezone=True)),
    sa.Column("review_reason", sa.String(64)),
    sa.CheckConstraint("duration_days > 0", name="ck_grant_duration"),
    sa.CheckConstraint("access_revision > 0 AND plan_revision > 0", name="ck_grant_revisions"),
    sa.CheckConstraint(
        "(node_revision IS NULL AND target_expires_at IS NULL) OR "
        "(node_revision > 0 AND target_expires_at IS NOT NULL)", name="ck_grant_target",
    ),
)
sa.Index("ix_manual_grants_user", grants.c.user_id)
sa.Index("ix_manual_grants_plan", grants.c.plan_id)
sa.Index("ix_manual_grants_due", grants.c.next_attempt, grants.c.id)


class GrantConflict(Exception):
    """Invalid, stale, expired or unauthorized manual request."""


def pending_grant(user_id: int):
    return sa.exists(sa.select(1).select_from(grants).where(
        grants.c.user_id == user_id, grants.c.confirmed_at.is_not(None),
        grants.c.processed_at.is_(None),
        ~revoked_after(user_id, grants.c.access_revision + sa.case(
            (grants.c.node_revision.is_not(None), 1), else_=0,
        )),
    ))


def prepared_grant(user_id: int):
    return sa.exists(sa.select(1).where(
        grants.c.user_id == user_id, grants.c.node_revision.is_not(None),
        grants.c.processed_at.is_(None),
        ~revoked_after(user_id, grants.c.access_revision + 1),
    ))


class ManualGrants:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    async def draft(
        self, actor: int, message_id: int, user_id: int, revision: int,
        plan_id: int, days: int | None = None, *,
        db: AsyncConnection | None = None, plan_revision: int | None = None,
    ):
        if days is not None and (type(days) is not int or not 1 <= days <= 2147483647):
            raise GrantConflict
        key = f"{actor}:{message_id}"
        if db is None:
            async with self.engine.begin() as connection:
                return await self.draft(
                    actor, message_id, user_id, revision, plan_id, days,
                    db=connection, plan_revision=plan_revision,
                )
        prior = (await db.execute(sa.select(grants).where(
            grants.c.request_key == key,
        ))).mappings().one_or_none()
        if prior is not None:
            if (prior["user_id"] != user_id or prior["access_revision"] != revision
                    or prior["plan_id"] != plan_id
                    or (plan_revision is not None and prior["plan_revision"] != plan_revision)
                    or (days is not None and prior["duration_days"] != days)):
                raise GrantConflict
            return prior
        customer = (await db.execute(sa.select(users).where(
            users.c.id == user_id,
        ))).mappings().one_or_none()
        plan = (await db.execute(sa.select(plans).where(
            plans.c.id == plan_id,
        ))).mappings().one_or_none()
        if (customer is None or customer["blocked"]
                or customer["access_revision"] != revision or plan is None
                or (plan_revision is not None and plan["revision"] != plan_revision)):
            raise GrantConflict
        statement = insert(grants).values(
            id=uuid4(), request_key=key, actor_id=actor, user_id=user_id,
            access_revision=revision, plan_id=plan_id, plan_revision=plan["revision"],
            plan_name=plan["name"], duration_days=days or plan["duration_days"],
        ).on_conflict_do_nothing(index_elements=[grants.c.request_key])
        await db.execute(statement)
        result = (await db.execute(sa.select(grants).where(
            grants.c.request_key == key,
        ))).mappings().one()
        if (result["user_id"] != user_id or result["access_revision"] != revision
                or result["plan_id"] != plan_id
                or (plan_revision is not None and result["plan_revision"] != plan_revision)
                or (days is not None and result["duration_days"] != days)):
            raise GrantConflict
        return result

    async def confirm(self, actor: int, grant_id: UUID, *, protected_ids=frozenset()):
        async with self.engine.begin() as db:
            row = (await db.execute(sa.select(grants).where(
                grants.c.id == grant_id,
            ).with_for_update())).mappings().one_or_none()
            if (row is None or row["actor_id"] != actor or row["canceled_at"] is not None
                    or row["user_id"] in protected_ids):
                raise GrantConflict
            if row["confirmed_at"] is not None:
                return row
            now = await db.scalar(sa.select(sa.func.clock_timestamp()))
            if row["created_at"] < now - timedelta(minutes=10):
                raise GrantConflict
            customer = (await db.execute(sa.select(users).where(
                users.c.id == row["user_id"],
            ).with_for_update())).mappings().one()
            if (customer["blocked"] or customer["access_revision"] != row["access_revision"]
                    or await db.scalar(sa.select(pending_grant(row["user_id"])))):
                raise GrantConflict
            await db.execute(grants.update().where(grants.c.id == grant_id).values(
                confirmed_at=now, next_attempt=now,
            ))
            return (await db.execute(sa.select(grants).where(
                grants.c.id == grant_id,
            ))).mappings().one()

    async def cancel(self, actor: int, grant_id: UUID):
        async with self.engine.begin() as db:
            row = (await db.execute(sa.select(grants).where(
                grants.c.id == grant_id,
            ).with_for_update())).mappings().one_or_none()
            if row is None or row["actor_id"] != actor or row["confirmed_at"] is not None:
                raise GrantConflict
            if row["canceled_at"] is None:
                await db.execute(grants.update().where(grants.c.id == grant_id).values(
                    canceled_at=sa.func.clock_timestamp(),
                ))
            return row["user_id"]

    async def pending(self, user_id: int) -> bool:
        async with self.engine.connect() as db:
            return bool(await db.scalar(sa.select(pending_grant(user_id))))
