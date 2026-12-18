"""One durable, non-commercial trial claim per Telegram account."""

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tudasudavpn.bot_store import metadata, plans, subscriptions, users
from tudasudavpn.manual_grants import grants
from tudasudavpn.payments import orders

trial_rule = sa.Table(
    "vpn_trial_rule", metadata,
    sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
    sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
    sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column("plan_id", sa.ForeignKey(plans.c.id)),
    sa.Column("duration_days", sa.Integer()),
    sa.Column("updated_by", sa.BigInteger()),
    sa.CheckConstraint("id = 1", name="ck_trial_rule_singleton"),
    sa.CheckConstraint("duration_days > 0", name="ck_trial_rule_duration"),
    sa.CheckConstraint(
        "NOT enabled OR (plan_id IS NOT NULL AND duration_days IS NOT NULL)",
        name="ck_trial_rule_enabled",
    ),
)
trials = sa.Table(
    "vpn_trials", metadata,
    sa.Column("user_id", sa.ForeignKey(users.c.id), primary_key=True, autoincrement=False),
    sa.Column("plan_id", sa.ForeignKey(plans.c.id), nullable=False),
    sa.Column("plan_name", sa.String(100), nullable=False),
    sa.Column("duration_days", sa.Integer(), nullable=False),
    sa.Column("access_revision", sa.BigInteger(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("next_attempt", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("node_revision", sa.BigInteger()),
    sa.Column("target_expires_at", sa.DateTime(timezone=True)),
    sa.Column("processed_at", sa.DateTime(timezone=True)),
    sa.Column("review_reason", sa.String(64)),
    sa.CheckConstraint("duration_days > 0", name="ck_trial_duration"),
    sa.CheckConstraint(
        "(node_revision IS NULL AND target_expires_at IS NULL) OR "
        "(node_revision > 0 AND target_expires_at IS NOT NULL)",
        name="ck_trial_target",
    ),
)
sa.Index("ix_trial_due", trials.c.next_attempt, trials.c.user_id, postgresql_where=sa.and_(
    trials.c.processed_at.is_(None), trials.c.review_reason.is_(None),
))


class TrialConflict(Exception):
    """Disabled trial, an ineligible account or a stale rule revision."""


def has_access_history(user_id: int):
    return sa.or_(
        sa.exists(sa.select(1).where(subscriptions.c.user_id == user_id)),
        sa.exists(sa.select(1).where(orders.c.user_id == user_id, orders.c.status == "paid")),
        sa.exists(sa.select(1).where(
            grants.c.user_id == user_id, grants.c.confirmed_at.is_not(None),
        )),
    )


class Trials:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    async def rule(self):
        async with self.engine.connect() as db:
            return (await db.execute(sa.select(trial_rule))).mappings().one_or_none()

    async def configure(
        self, actor: int, revision: int, enabled: bool, plan_id: int | None, days: int | None,
        *, db: AsyncConnection | None = None,
    ) -> None:
        if enabled and (plan_id is None or days is None or not 1 <= days <= 2**31 - 1):
            raise TrialConflict
        if db is None:
            async with self.engine.begin() as connection:
                return await self.configure(actor, revision, enabled, plan_id, days, db=connection)
        rule = (await db.execute(sa.select(trial_rule).where(
            trial_rule.c.id == 1,
        ).with_for_update())).mappings().one_or_none()
        if rule is None or rule["revision"] != revision:
            raise TrialConflict
        if enabled and not await db.scalar(sa.select(sa.exists(
            sa.select(1).where(plans.c.id == plan_id, plans.c.published, ~plans.c.admin_only),
        ))):
            raise TrialConflict
        await db.execute(trial_rule.update().where(trial_rule.c.id == 1).values(
            enabled=enabled, plan_id=plan_id if enabled else rule["plan_id"],
            duration_days=days if enabled else rule["duration_days"],
            revision=revision + 1, updated_by=actor,
        ))

    async def request(self, user_id: int) -> str:
        async with self.engine.begin() as db:
            customer = (await db.execute(sa.select(users).where(
                users.c.id == user_id,
            ).with_for_update())).mappings().one_or_none()
            if customer is None or customer["blocked"]:
                raise TrialConflict
            prior = (await db.execute(sa.select(trials).where(
                trials.c.user_id == user_id,
            ))).mappings().one_or_none()
            if prior is not None:
                return "review" if prior["review_reason"] else (
                    "used" if prior["processed_at"] else "pending"
                )
            rule = (await db.execute(sa.select(trial_rule, plans.c.name).join(
                plans, plans.c.id == trial_rule.c.plan_id,
            ).where(trial_rule.c.enabled, plans.c.published, ~plans.c.admin_only)
            )).mappings().one_or_none()
            if rule is None or await db.scalar(sa.select(has_access_history(user_id))):
                raise TrialConflict
            await db.execute(trials.insert().values(
                user_id=user_id, plan_id=rule["plan_id"], plan_name=rule["name"],
                duration_days=rule["duration_days"], access_revision=customer["access_revision"],
            ))
            return "pending"

    async def pending(self, user_id: int) -> bool:
        async with self.engine.connect() as db:
            return bool(await db.scalar(sa.select(sa.exists(sa.select(1).where(
                trials.c.user_id == user_id, trials.c.processed_at.is_(None),
                trials.c.review_reason.is_(None),
            )))))
