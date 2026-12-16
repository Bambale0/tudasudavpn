import asyncio
import os
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tudasudavpn.bot_store import metadata, plans, users
from tudasudavpn.manual_grants import grants
from tudasudavpn.payments import orders, outbox
from tudasudavpn.referrals import ReferralConflict, Referrals, parse_referral, referrals


def test_referral_payload():
    code = uuid4().hex
    assert parse_referral(f"r_{code}") == code
    assert parse_referral("r_123") is None
    assert parse_referral(f"r_{code} extra") is None


def test_attribution_and_bonus_uniqueness():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration database not configured")

    async def scenario():
        engine = create_async_engine(url, hide_parameters=True)
        schema = f"referral_test_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        service = Referrals(isolated)
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(metadata.create_all)
                await db.execute(users.insert(), [{"id": 101}, {"id": 102}, {"id": 103}])
                plan_id = (await db.execute(plans.insert().values(
                    name="Example", duration_days=30, price_stars=100,
                    price_kopecks=100000, published=True,
                ).returning(plans.c.id))).scalar_one()
            with pytest.raises(ReferralConflict):
                await service.code(101)
            await service.configure(999, 0, True, plan_id, 7, 0)
            code = await service.code(101)
            assert code == await service.code(101)
            other = await service.code(102)
            assert not await service.register(101, code)
            assert not await service.register(103, code)
            assert not await service.register(104, code, {104})
            results = await asyncio.gather(
                service.register(105, code), service.register(105, other),
            )
            assert sorted(results) == [False, True]
            async with isolated.connect() as db:
                inviter = await db.scalar(sa.select(referrals.c.inviter_id).where(
                    referrals.c.invitee_id == 105,
                ))
            await service.configure(999, 1, True, plan_id, 20, 0)
            with pytest.raises(ReferralConflict):
                await service.configure(999, 1, False)
            order_id = uuid4()
            async with isolated.begin() as db:
                await db.execute(orders.insert().values(
                    id=order_id, user_id=105, plan_id=plan_id, plan_revision=1,
                    plan_name="Example", duration_days=30, amount_kopecks=100000,
                    status="paid", paid_at=sa.func.now(), provider_id=uuid4(),
                    return_url="https://example.invalid",
                ))
                await db.execute(outbox.insert().values(order_id=order_id))
            assert not await service.candidates()
            with pytest.raises(ReferralConflict):
                await service.approve(999, 105, order_id)
            async with isolated.begin() as db:
                await db.execute(outbox.update().where(outbox.c.order_id == order_id).values(
                    processed_at=sa.func.now(),
                ))
            row, = await service.candidates()
            assert row["bonus_days"] == 7
            live = Referrals(isolated, test_mode=False)
            assert not await live.candidates()
            with pytest.raises(ReferralConflict):
                await live.approve(999, 105, order_id)
            with pytest.raises(ReferralConflict):
                await service.approve(999, 105, order_id, {inviter})
            grant_ids = await asyncio.gather(
                service.approve(999, 105, order_id), service.approve(999, 105, order_id),
            )
            assert grant_ids[0] == grant_ids[1]
            assert not await service.candidates()
            assert tuple(await service.stats(inviter)) == (1, 1, 0, 0)
            async with isolated.begin() as db:
                grant = (await db.execute(sa.select(grants))).mappings().one()
                assert grant["user_id"] == inviter and grant["duration_days"] == 7
                assert await db.scalar(sa.select(sa.func.count()).select_from(orders)) == 1
                await db.execute(orders.update().where(orders.c.id == order_id).values(
                    refunded_kopecks=100000,
                ))
            assert tuple(await service.stats(inviter)) == (1, 1, 0, 1)
        finally:
            try:
                async with engine.begin() as db:
                    await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(scenario())
