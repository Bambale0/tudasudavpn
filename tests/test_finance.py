import asyncio
import csv
import os
from datetime import datetime, timedelta, timezone
from io import StringIO
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tudasudavpn.bot_store import metadata, plans, users
from tudasudavpn.finance import Finance, expenses, period_bounds
from tudasudavpn.payments import orders, refund_observations


def test_utc_finance_periods_across_month_and_year():
    now = datetime(2026, 1, 1, 4, tzinfo=timezone(timedelta(hours=3)))
    previous, start = period_bounds("month", now)
    assert previous == datetime(2025, 12, 1, tzinfo=timezone.utc)
    assert start == datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert period_bounds("week", now)[1] == datetime(2025, 12, 29, tzinfo=timezone.utc)


def test_finance_counts_refund_deltas_expenses_and_distinct_buyers():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration database not configured")

    async def scenario():
        engine = create_async_engine(url, hide_parameters=True)
        schema = f"finance_test_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        service = Finance(isolated)
        end = datetime(2026, 4, 15, 12, tzinfo=timezone.utc)
        current = end - timedelta(hours=2)
        prior = current - timedelta(days=1)
        prior_order, current_order = uuid4(), uuid4()
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(metadata.create_all)
                await db.execute(users.insert(), [
                    {"id": 101, "registered_at": prior}, {"id": 102, "registered_at": current},
                    {"id": 103, "registered_at": current}, {"id": 104, "registered_at": prior},
                ])
                plan_id = (await db.execute(plans.insert().values(
                    name="Example", duration_days=30, price_stars=10, published=True,
                ).returning(plans.c.id))).scalar_one()
                await db.execute(orders.insert(), [
                    {"id": key, "user_id": buyer, "plan_id": plan_id, "plan_revision": 1,
                     "plan_name": "Example", "duration_days": 30, "amount_kopecks": amount,
                     "status": "paid", "paid_at": verified, "return_url": "https://example.invalid"}
                    for key, buyer, amount, verified in (
                        (prior_order, 101, 1000, prior), (uuid4(), 104, 1000, prior),
                        (uuid4(), 101, 1000, current), (current_order, 102, 2000, current),
                    )
                ])
                await db.execute(refund_observations.insert(), [
                    {"order_id": prior_order, "total_kopecks": 300, "observed_at": prior},
                    {"order_id": prior_order, "total_kopecks": 900, "observed_at": current},
                    {"order_id": current_order, "total_kopecks": 500, "observed_at": current},
                ])
            first, second = await asyncio.gather(*(
                service.record_expense(999, 20, current.date(), 3500, "Test host")
                for _ in range(2)
            ))
            assert first == second
            with pytest.raises(ValueError):
                await service.record_expense(999, 20, current.date(), 500, "Duplicate")
            async with isolated.begin() as db:
                await db.execute(expenses.update().values(created_at=current))
            report = await service.report("day", end)
            assert (report.gross, report.refunds, report.expenses) == (3000, 1100, 3500)
            assert report.operating_balance == -1600
            assert (report.payments, report.registrations, report.converted) == (2, 2, 1)
            assert (report.prior_buyers, report.returning_buyers) == (2, 1)
            live = Finance(isolated, test_mode=False)
            empty_live = await live.report("day", end)
            assert (empty_live.gross, empty_live.refunds, empty_live.expenses) == (0, 0, 0)
            live_order = uuid4()
            async with isolated.begin() as db:
                await db.execute(orders.insert().values(
                    id=live_order, user_id=102, plan_id=plan_id, plan_revision=1,
                    plan_name="Example", duration_days=30, amount_kopecks=7000,
                    status="paid", paid_at=current, return_url="https://example.invalid",
                    provider_test=False, provider_shop_id="live-shop",
                ))
                await db.execute(refund_observations.insert().values(
                    order_id=live_order, total_kopecks=1000, observed_at=current,
                ))
            await live.record_expense(999, 21, current.date(), 500, "Live host")
            async with isolated.begin() as db:
                await db.execute(expenses.update().where(
                    expenses.c.provider_test.is_(False),
                ).values(created_at=current))
            live_report = await live.report("day", end)
            assert (live_report.gross, live_report.refunds, live_report.expenses) == (
                7000, 1000, 500,
            )
            assert (await service.report("day", end)).gross == 3000
            entries = dict(csv.reader(StringIO(report.csv_bytes().decode("utf-8-sig"))))
            assert entries["operating_balance"] == "-16.00"
            assert entries["currency"] == "RUB"
        finally:
            async with engine.begin() as db:
                await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            await engine.dispose()

    asyncio.run(scenario())
