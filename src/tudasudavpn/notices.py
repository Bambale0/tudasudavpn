"""Service notifications with database-managed timing and delivery deduplication."""

import re
from datetime import timedelta, timezone

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tudasudavpn.bot_store import metadata, subscriptions, users
from tudasudavpn.manual_grants import grants
from tudasudavpn.payments import orders, outbox
from tudasudavpn.support import messages, tickets
from tudasudavpn.trials import trials

KINDS = ("payment", "ready", "reminder", "expired", "support_reply")
LABELS = {
    "payment": "Оплата", "ready": "Готовность VPN",
    "reminder": "Окончание скоро", "expired": "Доступ истёк",
    "support_reply": "Ответ поддержки",
}
MAX_OFFSET_HOURS = 30 * 24
rules = sa.Table(
    "service_notice_rules", metadata,
    sa.Column("kind", sa.String(16), primary_key=True),
    sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
    sa.Column("offset_hours", sa.Integer(), nullable=False),
    sa.Column("body", sa.Text(), nullable=False),
    sa.Column("enabled_since", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("updated_by", sa.BigInteger()),
    sa.CheckConstraint(
        "kind IN ('payment','ready','reminder','expired','support_reply')",
        name="ck_service_notice_kind",
    ),
    sa.CheckConstraint(
        "offset_hours BETWEEN 0 AND 720 AND (kind <> 'reminder' OR offset_hours > 0)",
        name="ck_service_notice_offset",
    ),
)
jobs = sa.Table(
    "service_notice_jobs", metadata,
    sa.Column("kind", sa.ForeignKey(rules.c.kind), primary_key=True),
    sa.Column("event_key", sa.String(64), primary_key=True),
    sa.Column("user_id", sa.ForeignKey(users.c.id), primary_key=True, autoincrement=False),
    sa.Column("plan_name", sa.String(100), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True)),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("next_attempt", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
    sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
    sa.CheckConstraint(
        "status IN ('pending','sending','sent','failed','skipped','unknown')",
        name="ck_service_notice_status",
    ),
)
sa.Index("ix_service_notice_due", jobs.c.status, jobs.c.next_attempt)


class NoticeConflict(Exception):
    """A rule changed since it was opened."""


def notice_events(kind: str):
    """Current source events. Upcoming/expired notices are keyed by exact UTC expiry."""
    now = sa.func.now()
    empty_expiry = sa.cast(sa.null(), sa.DateTime(timezone=True))
    if kind == "support_reply":
        return sa.select(
            sa.cast(messages.c.id, sa.String).label("event_key"), tickets.c.user_id,
            sa.literal("").label("plan_name"), empty_expiry.label("expires_at"),
            messages.c.created_at.label("event_at"),
        ).select_from(messages.join(tickets)).where(messages.c.kind == "admin")
    if kind == "payment":
        return sa.select(
            sa.cast(orders.c.id, sa.String).label("event_key"), orders.c.user_id,
            orders.c.plan_name, empty_expiry.label("expires_at"),
            orders.c.paid_at.label("event_at"),
        ).where(orders.c.status == "paid", orders.c.refunded_kopecks == 0)
    if kind == "ready":
        return sa.select(
            ("order:" + sa.cast(orders.c.id, sa.String)).label("event_key"), orders.c.user_id,
            orders.c.plan_name, subscriptions.c.expires_at,
            outbox.c.processed_at.label("event_at"),
        ).select_from(orders.join(outbox).join(
            subscriptions, subscriptions.c.user_id == orders.c.user_id,
        )).where(
            orders.c.status == "paid", orders.c.refunded_kopecks == 0,
            subscriptions.c.revoked_at.is_(None), subscriptions.c.expires_at > now,
            subscriptions.c.expires_at == outbox.c.target_expires_at,
        ).union_all(sa.select(
            ("grant:" + sa.cast(grants.c.id, sa.String)).label("event_key"), grants.c.user_id,
            grants.c.plan_name, subscriptions.c.expires_at,
            grants.c.processed_at.label("event_at"),
        ).select_from(grants.join(
            subscriptions, subscriptions.c.user_id == grants.c.user_id,
        )).where(
            subscriptions.c.revoked_at.is_(None), subscriptions.c.expires_at > now,
            subscriptions.c.expires_at == grants.c.target_expires_at,
        ), sa.select(
            ("trial:" + sa.cast(trials.c.user_id, sa.String)).label("event_key"), trials.c.user_id,
            trials.c.plan_name, subscriptions.c.expires_at,
            trials.c.processed_at.label("event_at"),
        ).select_from(trials.join(
            subscriptions, subscriptions.c.user_id == trials.c.user_id,
        )).where(
            subscriptions.c.revoked_at.is_(None), subscriptions.c.expires_at > now,
            subscriptions.c.expires_at == trials.c.target_expires_at,
        ))
    expiry_key = sa.cast(
        sa.cast(sa.extract("epoch", subscriptions.c.expires_at) * 1_000_000, sa.BigInteger),
        sa.String,
    )
    time_condition = (
        subscriptions.c.expires_at > now if kind == "reminder" else
        subscriptions.c.expires_at <= now
    )
    return sa.select(
        expiry_key.label("event_key"), subscriptions.c.user_id, subscriptions.c.plan_name,
        subscriptions.c.expires_at, subscriptions.c.expires_at.label("event_at"),
    ).where(subscriptions.c.revoked_at.is_(None), time_condition)


def validate_notice(kind: str, revision: int, hours: int, body: str) -> str:
    body = body.strip()
    fields = {"{plan}"} if kind == "payment" else {"{plan}", "{expiry}"}
    if kind == "support_reply":
        fields = set()
    remainder = re.sub(r"\{[^{}]*\}", lambda m: "" if m[0] in fields else m[0], body)
    if (kind not in KINDS or revision < 1 or not 0 <= hours <= MAX_OFFSET_HOURS
            or (kind == "reminder" and hours == 0) or not 1 <= len(body) <= 1000
            or any(c in remainder for c in "{}")
            or any(not c.isprintable() and c != "\n" for c in body)):
        raise ValueError("Invalid notice settings")
    return body


class Notices:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    async def list_rules(self):
        async with self.engine.connect() as db:
            return (await db.execute(sa.select(rules).order_by(rules.c.kind))).mappings().all()

    async def edit(
        self, actor: int, kind: str, revision: int, enabled: bool, hours: int, body: str,
        *, db: AsyncConnection | None = None,
    ) -> None:
        body = validate_notice(kind, revision, hours, body)
        if db is None:
            async with self.engine.begin() as connection:
                return await self.edit(actor, kind, revision, enabled, hours, body, db=connection)
        edited = await db.execute(rules.update().where(
            rules.c.kind == kind, rules.c.revision == revision,
        ).values(
            enabled=enabled, offset_hours=hours, body=body, revision=rules.c.revision + 1,
            updated_by=actor,
            enabled_since=sa.case(
                (sa.and_(sa.literal(enabled), ~rules.c.enabled), sa.func.now()),
                else_=rules.c.enabled_since,
            ),
        ).returning(rules.c.kind))
        if edited.scalar_one_or_none() is None:
            raise NoticeConflict("Notice rule changed")

    async def enqueue(self, limit: int = 50) -> None:
        async with self.engine.begin() as db:
            query = sa.select(rules).where(rules.c.enabled).order_by(rules.c.kind)
            active = await db.execute(query)
            for rule in active.mappings():
                kind = rule["kind"]
                events = notice_events(kind).subquery()
                delay = timedelta(hours=rule["offset_hours"])
                due = events.c.event_at + (-delay if kind == "reminder" else delay)
                existing = sa.exists(sa.select(1).where(
                    jobs.c.kind == kind, jobs.c.event_key == events.c.event_key,
                    jobs.c.user_id == events.c.user_id,
                ))
                batch = sa.select(
                    sa.literal(kind), events.c.event_key, events.c.user_id,
                    events.c.plan_name, events.c.expires_at,
                ).select_from(events.join(users, users.c.id == events.c.user_id)).where(
                    ~users.c.blocked, ~existing, due <= sa.func.now(),
                    due >= sa.func.now() - timedelta(days=1), due >= rule["enabled_since"],
                )
                if kind == "support_reply":
                    # Never resurrect historical ticket replies on enabling this rule.
                    batch = batch.where(events.c.event_at >= rule["enabled_since"])
                batch = batch.order_by(due, events.c.event_key, events.c.user_id).limit(limit)
                await db.execute(insert(jobs).from_select(
                    ["kind", "event_key", "user_id", "plan_name", "expires_at"], batch,
                ).on_conflict_do_nothing())


def render_notice(body: str, job) -> str:
    expiry = job["expires_at"]
    values = {"plan": job["plan_name"], "expiry": (
        expiry.astimezone(timezone.utc).strftime("%d.%m.%Y %H:%M UTC") if expiry else ""
    )}
    return re.sub(r"\{(plan|expiry)\}", lambda match: values[match[1]], body)
