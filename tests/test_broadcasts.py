import asyncio
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage
from sqlalchemy.ext.asyncio import create_async_engine

from tudasudavpn.bot_store import metadata, subscriptions, users
from tudasudavpn.broadcast_worker import BroadcastWorker
from tudasudavpn.broadcasts import BroadcastConflict, Broadcasts, recipients


def test_broadcast_snapshot_consent_cancel_and_delivery():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration database not configured")

    async def scenario():
        engine = create_async_engine(url, hide_parameters=True)
        schema = f"broadcast_test_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(metadata.create_all)
                await db.execute(users.insert(), [
                    {"id": 101}, {"id": 102}, {"id": 103}, {"id": 104},
                ])
                await db.execute(subscriptions.insert().values(
                    user_id=101, plan_name="Example",
                    expires_at=datetime.now(timezone.utc) + timedelta(days=1),
                ))
            service = Broadcasts(isolated)
            for user in (101, 102, 103):
                await service.consent(user, True)
            async with isolated.begin() as db:
                await db.execute(users.update().where(users.c.id == 103).values(blocked=True))
            first = await service.draft(999, 1, "active", "Example")
            assert first == await service.draft(999, 1, "active", "Example")
            assert (await service.card(999, first))[1] == {"pending": 1}
            bot = AsyncMock()
            worker = BroadcastWorker(isolated, bot, frozenset({999}))
            await worker.deliver()
            bot.send_message.assert_not_awaited()
            with pytest.raises(BroadcastConflict):
                await service.change(888, first, "confirm")
            await service.change(999, first, "confirm")
            await service.change(999, first, "confirm")
            await worker.deliver()
            await worker.deliver()
            assert bot.send_message.await_count == 1
            assert bot.send_message.await_args.args[0] == 101
            row, counts = await service.card(999, first)
            assert row["status"] == "complete" and counts == {"sent": 1}
            second = await service.draft(999, 2, "inactive", "Another")
            assert (await service.card(999, second))[1] == {"pending": 1}
            await service.consent(102, False)
            await service.consent(104, True)
            await service.change(999, second, "confirm")
            await worker.deliver()
            assert (await service.card(999, second))[1] == {"skipped": 1}
            assert bot.send_message.await_count == 1
            third = await service.draft(999, 3, "all", "Canceled")
            await service.change(999, third, "cancel")
            with pytest.raises(BroadcastConflict):
                await service.change(999, third, "confirm")
            assert (await service.card(999, third))[1] == {"skipped": 2}
            fourth = await service.draft(999, 4, "all", "Crash")
            await service.change(999, fourth, "confirm")
            claimed = await worker.claim()
            assert claimed[0] == fourth
            await worker.recover()
            assert (await service.card(999, fourth))[1] == {"unknown": 1, "pending": 1}
            bot.send_message.side_effect = TimeoutError
            await worker.deliver()
            assert (await service.card(999, fourth))[1] == {"unknown": 2}
            await worker.deliver()
            assert bot.send_message.await_count == 2
            fifth = await service.draft(999, 5, "all", "Retry")
            await service.change(999, fifth, "confirm")
            bot.send_message.side_effect = TelegramRetryAfter(
                method=SendMessage(chat_id=101, text="Example"),
                message="Synthetic rate limit", retry_after=60,
            )
            assert await worker.deliver() == 60
            assert (await service.card(999, fifth))[1] == {"pending": 2}
            restarted = BroadcastWorker(isolated, bot, frozenset({999}))
            assert await restarted.deliver() > 0
            assert bot.send_message.await_count == 3
            async with isolated.begin() as db:
                await db.execute(recipients.update().where(
                    recipients.c.campaign_id == fifth,
                ).values(next_attempt=sa.func.now()))
            bot.send_message.side_effect = None
            await restarted.deliver()
            await restarted.deliver()
            assert (await service.card(999, fifth))[1] == {"sent": 2}
            async with isolated.connect() as db:
                assert await db.scalar(sa.select(sa.func.count()).select_from(
                    recipients,
                ).where(recipients.c.status == "sending")) == 0
        finally:
            try:
                async with engine.begin() as db:
                    await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(scenario())
