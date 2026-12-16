"""Observed RUB revenue, refunds and recorded operating expenses."""

import csv
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from io import StringIO

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tudasudavpn.bot_store import metadata, users
from tudasudavpn.payments import orders, refund_observations, rub_text

PERIOD_LABELS = {"day": "День", "week": "Неделя", "month": "Месяц"}
expenses = sa.Table(
    "operating_expenses", metadata,
    sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
    sa.Column("actor_id", sa.BigInteger(), nullable=False),
    sa.Column("message_id", sa.BigInteger(), nullable=False),
    sa.Column("incurred_on", sa.Date(), nullable=False),
    sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
    sa.Column("description", sa.String(160), nullable=False),
    sa.Column("provider_test", sa.Boolean(), nullable=False, server_default=sa.true()),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.CheckConstraint("amount_kopecks > 0", name="ck_expense_amount"),
    sa.UniqueConstraint("actor_id", "message_id", name="uq_expense_request"),
)
sa.Index("ix_operating_expenses_incurred_on", expenses.c.incurred_on)


@dataclass(frozen=True)
class FinanceReport:
    start: datetime
    end: datetime
    gross: int
    refunds: int
    expenses: int
    payments: int
    registrations: int
    converted: int
    prior_buyers: int
    returning_buyers: int
    test_mode: bool = True

    @property
    def operating_balance(self) -> int:
        return self.gross - self.refunds - self.expenses

    def csv_bytes(self) -> bytes:
        stream = StringIO()
        writer = csv.writer(stream)
        writer.writerow(("metric", "value"))
        writer.writerows((
            ("start_utc", self.start.isoformat()), ("end_utc", self.end.isoformat()),
            ("currency", "RUB"), ("mode", "test" if self.test_mode else "live"),
            ("gross", rub_text(self.gross)),
            ("refunds", rub_text(self.refunds)), ("recorded_expenses", rub_text(self.expenses)),
            ("operating_balance", signed_rub(self.operating_balance)),
            ("verified_payments", self.payments), ("registrations", self.registrations),
            ("converted_registrations", self.converted),
            ("previous_period_buyers", self.prior_buyers),
            ("returning_buyers", self.returning_buyers),
        ))
        return stream.getvalue().encode("utf-8-sig")


def signed_rub(value: int) -> str:
    return ("-" if value < 0 else "") + rub_text(abs(value))


def period_bounds(period: str, now: datetime) -> tuple[datetime, datetime]:
    midnight = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "day":
        return midnight - timedelta(days=1), midnight
    if period == "week":
        start = midnight - timedelta(days=midnight.weekday())
        return start - timedelta(days=7), start
    if period == "month":
        start = midnight.replace(day=1)
        return (start - timedelta(days=1)).replace(day=1), start
    raise ValueError("Invalid finance period")


class Finance:
    def __init__(self, engine: AsyncEngine, *, test_mode: bool = True):
        self.engine = engine
        self.test_mode = test_mode

    async def record_expense(
        self, actor: int, message_id: int, incurred_on: date, amount: int, description: str,
        *, db: AsyncConnection | None = None,
    ) -> int:
        description = description.strip()
        if (not 0 < amount < 2**63 or not 1 <= len(description) <= 160
                or not description.isprintable()
                or incurred_on > datetime.now(timezone.utc).date()):
            raise ValueError("Invalid operating expense")
        if db is None:
            async with self.engine.begin() as connection:
                return await self.record_expense(
                    actor, message_id, incurred_on, amount, description, db=connection,
                )
        await db.execute(insert(expenses).values(
            actor_id=actor, message_id=message_id, incurred_on=incurred_on,
            amount_kopecks=amount, description=description, provider_test=self.test_mode,
        ).on_conflict_do_nothing(constraint="uq_expense_request"))
        row = (await db.execute(sa.select(expenses).where(
            expenses.c.actor_id == actor, expenses.c.message_id == message_id,
        ))).mappings().one()
        if (row["incurred_on"], row["amount_kopecks"], row["description"],
                row["provider_test"]) != (incurred_on, amount, description, self.test_mode,
        ):
            raise ValueError("Expense request already used")
        return row["id"]

    async def report(self, period: str, now: datetime | None = None) -> FinanceReport:
        end = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        previous, start = period_bounds(period, end)
        first_seen = sa.select(users.c.id).where(
            users.c.registered_at >= start, users.c.registered_at < end,
        ).cte()
        current = sa.select(orders.c.user_id, orders.c.amount_kopecks).where(
            orders.c.provider_test == self.test_mode,
            orders.c.status == "paid", orders.c.paid_at >= start, orders.c.paid_at < end,
        ).cte()
        prior = sa.select(orders.c.user_id).where(
            orders.c.provider_test == self.test_mode,
            orders.c.status == "paid", orders.c.paid_at >= previous, orders.c.paid_at < start,
        ).distinct().cte()
        observations = refund_observations.c
        previous_total = sa.func.lag(observations.total_kopecks, 1, 0).over(
            partition_by=observations.order_id,
            order_by=(observations.observed_at, observations.total_kopecks),
        )
        deltas = sa.select(
            observations.observed_at, (observations.total_kopecks - previous_total).label("delta"),
        ).select_from(refund_observations.join(orders)).where(
            orders.c.provider_test == self.test_mode,
        ).subquery()
        report = sa.select(
            sa.select(sa.func.coalesce(sa.func.sum(current.c.amount_kopecks), 0)).scalar_subquery(),
            sa.select(sa.func.coalesce(sa.func.sum(deltas.c.delta), 0)).where(
                deltas.c.observed_at >= start, deltas.c.observed_at < end,
            ).scalar_subquery(),
            sa.select(sa.func.coalesce(sa.func.sum(expenses.c.amount_kopecks), 0)).where(
                expenses.c.provider_test == self.test_mode,
                expenses.c.incurred_on.between(start.date(), end.date()),
                expenses.c.created_at < end,
            ).scalar_subquery(),
            sa.select(sa.func.count()).select_from(current).scalar_subquery(),
            sa.select(sa.func.count()).select_from(first_seen).scalar_subquery(),
            sa.select(sa.func.count()).select_from(first_seen).where(sa.exists(
                sa.select(1).where(current.c.user_id == first_seen.c.id),
            )).scalar_subquery(),
            sa.select(sa.func.count()).select_from(prior).scalar_subquery(),
            sa.select(sa.func.count()).select_from(prior).where(sa.exists(
                sa.select(1).where(current.c.user_id == prior.c.user_id),
            )).scalar_subquery(),
        )
        async with self.engine.connect() as db:
            totals = (await db.execute(report)).one()
        return FinanceReport(
            start, end, *(int(value) for value in totals), test_mode=self.test_mode,
        )
