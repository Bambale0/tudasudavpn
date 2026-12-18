"""First-touch attribution and reviewed, non-cash subscription bonuses."""

import re
from datetime import timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tudasudavpn.bot_store import metadata, plans, users
from tudasudavpn.manual_grants import grants, pending_grant
from tudasudavpn.payments import orders, outbox

referral_rule = sa.Table(
    "referral_rule", metadata,
    sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
    sa.Column("revision", sa.BigInteger(), nullable=False),
    sa.Column("enabled", sa.Boolean(), nullable=False),
    sa.Column("plan_id", sa.ForeignKey(plans.c.id)),
    sa.Column("bonus_days", sa.Integer()),
    sa.Column("hold_days", sa.Integer()),
    sa.Column("updated_by", sa.BigInteger(), nullable=False),
    sa.CheckConstraint("id = 1 AND revision > 0", name="ck_referral_rule_singleton"),
    sa.CheckConstraint(
        "NOT enabled OR (plan_id IS NOT NULL AND bonus_days > 0 AND hold_days >= 0 "
        "AND bonus_days IS NOT NULL AND hold_days IS NOT NULL)",
        name="ck_referral_rule_enabled",
    ),
)
referral_codes = sa.Table(
    "referral_codes", metadata,
    sa.Column("user_id", sa.ForeignKey(users.c.id), primary_key=True, autoincrement=False),
    sa.Column("code", sa.String(32), nullable=False, unique=True),
)
referrals = sa.Table(
    "referrals", metadata,
    sa.Column("invitee_id", sa.ForeignKey(users.c.id), primary_key=True, autoincrement=False),
    sa.Column("inviter_id", sa.ForeignKey(users.c.id), nullable=False),
    sa.Column("plan_id", sa.ForeignKey(plans.c.id), nullable=False),
    sa.Column("bonus_days", sa.Integer(), nullable=False),
    sa.Column("hold_days", sa.Integer(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.CheckConstraint("inviter_id <> invitee_id", name="ck_referral_not_self"),
    sa.CheckConstraint("bonus_days > 0 AND hold_days >= 0", name="ck_referral_terms"),
)
sa.Index("ix_referrals_inviter", referrals.c.inviter_id)
sa.Index("ix_referrals_plan", referrals.c.plan_id)
awards = sa.Table(
    "referral_awards", metadata,
    sa.Column("invitee_id", sa.ForeignKey(referrals.c.invitee_id), primary_key=True,
              autoincrement=False),
    sa.Column("order_id", sa.ForeignKey(orders.c.id), nullable=False, unique=True),
    sa.Column("grant_id", sa.ForeignKey(grants.c.id), nullable=False, unique=True),
    sa.Column("actor_id", sa.BigInteger(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
)


class ReferralConflict(Exception):
    """Stale configuration, ineligible referral or reward."""


def parse_referral(payload: str) -> str | None:
    return payload[2:] if re.fullmatch(r"r_[0-9a-f]{32}", payload) else None


def qualified_order(test_mode: bool = True):
    """Only locally verified, delivered, unrefunded RUB orders qualify."""
    return sa.and_(
        orders.c.provider_test == test_mode,
        orders.c.status == "paid", orders.c.provider_id.is_not(None),
        orders.c.paid_at.is_not(None), orders.c.refunded_kopecks == 0,
        outbox.c.processed_at.is_not(None), outbox.c.review_reason.is_(None),
        outbox.c.refund_reconciled_at.is_(None),
    )


class Referrals:
    def __init__(self, engine: AsyncEngine, *, test_mode: bool = True):
        self.engine = engine
        self.test_mode = test_mode

    async def rule(self):
        async with self.engine.connect() as db:
            return (await db.execute(sa.select(referral_rule))).mappings().one_or_none()

    async def configure(
        self, actor, revision, enabled, plan_id=None, days=None, hold=None, *,
        db: AsyncConnection | None = None,
    ):
        if enabled and (
            type(days) is not int or type(hold) is not int
            or not 1 <= days <= 3650 or not 0 <= hold <= 365
        ):
            raise ReferralConflict
        if db is None:
            async with self.engine.begin() as connection:
                return await self.configure(
                    actor, revision, enabled, plan_id, days, hold, db=connection,
                )
        if enabled and not await db.scalar(sa.select(sa.exists(
            sa.select(1).where(plans.c.id == plan_id, plans.c.published, ~plans.c.admin_only),
        ))):
            raise ReferralConflict
        if revision == 0:
            statement = insert(referral_rule).values(
                id=1, revision=1, enabled=enabled, plan_id=plan_id if enabled else None,
                bonus_days=days if enabled else None, hold_days=hold if enabled else None,
                updated_by=actor,
            ).on_conflict_do_nothing(index_elements=[referral_rule.c.id])
        else:
            changes = {"enabled": enabled, "revision": revision + 1, "updated_by": actor}
            if enabled:
                changes.update(plan_id=plan_id, bonus_days=days, hold_days=hold)
            statement = referral_rule.update().where(
                referral_rule.c.id == 1, referral_rule.c.revision == revision,
            ).values(**changes)
        result = await db.execute(statement.returning(referral_rule.c.id))
        if result.scalar_one_or_none() is None:
            raise ReferralConflict

    async def register(self, user_id: int, code: str | None, protected=frozenset()):
        """Attribution is committed only with the first ever account insertion."""
        async with self.engine.begin() as db:
            new = await db.execute(insert(users).values(
                id=user_id,
            ).on_conflict_do_nothing(index_elements=[users.c.id]).returning(users.c.id))
            if new.scalar_one_or_none() is None or not code or user_id in protected:
                return False
            rule = (await db.execute(sa.select(referral_rule).where(
                referral_rule.c.enabled,
            ))).mappings().one_or_none()
            if rule is None:
                return False
            inviter = await db.scalar(sa.select(referral_codes.c.user_id).join(
                users, users.c.id == referral_codes.c.user_id,
            ).where(referral_codes.c.code == code, ~users.c.blocked))
            if inviter is None or inviter == user_id or inviter in protected:
                return False
            await db.execute(referrals.insert().values(
                invitee_id=user_id, inviter_id=inviter, plan_id=rule["plan_id"],
                bonus_days=rule["bonus_days"], hold_days=rule["hold_days"],
            ))
            return True

    async def code(self, user_id: int, protected=frozenset()) -> str:
        if user_id in protected:
            raise ReferralConflict
        async with self.engine.begin() as db:
            allowed = await db.scalar(sa.select(sa.exists(sa.select(1).where(
                users.c.id == user_id, ~users.c.blocked,
            ))))
            enabled = await db.scalar(sa.select(referral_rule.c.enabled))
            if not allowed or not enabled:
                raise ReferralConflict
            await db.execute(insert(referral_codes).values(
                user_id=user_id, code=uuid4().hex,
            ).on_conflict_do_nothing(index_elements=[referral_codes.c.user_id]))
            return await db.scalar(sa.select(referral_codes.c.code).where(
                referral_codes.c.user_id == user_id,
            ))

    async def stats(self, inviter_id: int | None):
        query = sa.select(
            sa.func.count(referrals.c.invitee_id),
            sa.func.count(awards.c.invitee_id).filter(orders.c.provider_test == self.test_mode),
            sa.func.count().filter(grants.c.processed_at.is_not(None),
                                   orders.c.provider_test == self.test_mode),
            sa.func.count().filter(orders.c.refunded_kopecks > 0,
                                   orders.c.provider_test == self.test_mode),
        ).select_from(referrals.outerjoin(awards).outerjoin(
            grants, grants.c.id == awards.c.grant_id,
        ).outerjoin(orders, orders.c.id == awards.c.order_id))
        if inviter_id is not None:
            query = query.where(referrals.c.inviter_id == inviter_id)
        async with self.engine.connect() as db:
            return (await db.execute(query)).one()

    async def candidates(self, offset: int = 0, limit: int = 8):
        if not 0 <= offset <= 10**8 or not 1 <= limit <= 20:
            raise ValueError
        eligible = sa.select(orders.c.id).join(outbox).where(
            orders.c.user_id == referrals.c.invitee_id, qualified_order(self.test_mode),
            outbox.c.processed_at + referrals.c.hold_days * sa.text("interval '1 day'")
            <= sa.func.now(),
        ).order_by(orders.c.paid_at, orders.c.id).limit(1).correlate(referrals).scalar_subquery()
        query = sa.select(
            referrals.c.invitee_id, referrals.c.inviter_id, referrals.c.bonus_days,
            eligible.label("order_id"),
        ).where(~sa.exists(sa.select(1).where(
            awards.c.invitee_id == referrals.c.invitee_id,
        )).correlate(referrals), eligible.is_not(None)).order_by(
            referrals.c.invitee_id,
        ).offset(offset).limit(limit)
        async with self.engine.connect() as db:
            return (await db.execute(query)).mappings().all()

    async def approve(self, actor: int, invitee: int, order_id: UUID, protected=frozenset()):
        """One bonus per invitee, linked to one order and one standard grant."""
        async with self.engine.begin() as db:
            # Consistent source order -> user -> grant lock ordering.
            order = (await db.execute(sa.select(orders).where(
                orders.c.id == order_id,
            ).with_for_update())).mappings().one_or_none()
            ref = (await db.execute(sa.select(referrals).where(
                referrals.c.invitee_id == invitee,
            ).with_for_update())).mappings().one_or_none()
            if (order is None or ref is None or order["user_id"] != invitee
                    or order["provider_test"] is not self.test_mode):
                raise ReferralConflict
            existing = (await db.execute(sa.select(awards).where(
                awards.c.invitee_id == invitee,
            ))).mappings().one_or_none()
            if existing is not None:
                if existing["order_id"] != order_id:
                    raise ReferralConflict
                return existing["grant_id"]
            inviter = ref["inviter_id"]
            if inviter in protected or invitee in protected:
                raise ReferralConflict
            now = await db.scalar(sa.select(sa.func.clock_timestamp()))
            delivered = await db.scalar(sa.select(outbox.c.processed_at).select_from(
                orders.join(outbox),
            ).where(orders.c.id == order_id, qualified_order(self.test_mode)))
            if delivered is None or delivered + timedelta(days=ref["hold_days"]) > now:
                raise ReferralConflict
            customer = (await db.execute(sa.select(users).where(
                users.c.id == inviter,
            ).with_for_update())).mappings().one()
            friend_allowed = await db.scalar(sa.select(~users.c.blocked).where(
                users.c.id == invitee,
            ))
            if customer["blocked"] or not friend_allowed or await db.scalar(
                sa.select(pending_grant(inviter))
            ):
                raise ReferralConflict
            plan = (await db.execute(sa.select(plans).where(
                plans.c.id == ref["plan_id"], plans.c.published, ~plans.c.admin_only,
            ))).mappings().one_or_none()
            if plan is None:
                raise ReferralConflict
            grant_id = uuid4()
            await db.execute(grants.insert().values(
                id=grant_id, request_key=f"referral:{invitee}", actor_id=actor,
                user_id=inviter, access_revision=customer["access_revision"],
                plan_id=plan["id"], plan_revision=plan["revision"], plan_name=plan["name"],
                duration_days=ref["bonus_days"], confirmed_at=now, next_attempt=now,
            ))
            await db.execute(awards.insert().values(
                invitee_id=invitee, order_id=order_id, grant_id=grant_id, actor_id=actor,
            ))
            return grant_id
