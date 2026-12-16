"""Read-only dashboard for the private administrator menu."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from tudasudavpn.bot_store import active_subscription, plans, subscriptions, users
from tudasudavpn.control_store import nodes
from tudasudavpn.payments import orders


@dataclass(frozen=True)
class Dashboard:
    users: int
    published_plans: int
    active: int
    expired: int
    today_gross: int
    month_gross: int
    healthy_nodes: int
    total_nodes: int


def display_rub(kopecks: int) -> str:
    whole, fraction = divmod(kopecks, 100)
    grouped = f"{whole:,}".replace(",", " ")
    return f"{grouped},{fraction:02d}" if fraction else grouped


async def dashboard(
    engine: AsyncEngine, *, test_mode: bool, freshness: int,
) -> Dashboard:
    # Use the same UTC calendar boundaries as Finance. Count only verified payments.
    now = datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month = today.replace(day=1)
    cutoff = now - timedelta(seconds=freshness)

    def revenue(start: datetime):
        return sa.select(sa.func.coalesce(sa.func.sum(orders.c.amount_kopecks), 0)).where(
            orders.c.provider_test == test_mode, orders.c.status == "paid",
            orders.c.paid_at >= start, orders.c.paid_at < now,
        ).scalar_subquery()

    registered = sa.and_(
        nodes.c.test_fulfillment == test_mode, nodes.c.token_digest.is_not(None),
    )
    healthy = sa.and_(
        registered, nodes.c.desired_revision > 0,
        nodes.c.applied_revision == nodes.c.desired_revision,
        nodes.c.last_seen >= cutoff, nodes.c.last_ack_at >= cutoff,
    )
    query = sa.select(
        sa.select(sa.func.count()).select_from(users).scalar_subquery(),
        sa.select(sa.func.count()).where(plans.c.published).scalar_subquery(),
        sa.select(sa.func.count()).where(active_subscription()).scalar_subquery(),
        sa.select(sa.func.count()).where(
            subscriptions.c.revoked_at.is_(None), subscriptions.c.expires_at <= now,
        ).scalar_subquery(),
        revenue(today), revenue(month),
        sa.select(sa.func.count()).where(healthy).scalar_subquery(),
        sa.select(sa.func.count()).where(registered).scalar_subquery(),
    )
    async with engine.connect() as db:
        return Dashboard(*(int(value) for value in (await db.execute(query)).one()))
