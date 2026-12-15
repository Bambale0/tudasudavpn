"""A single sender per database; ambiguous Telegram outcomes are never resent."""

import asyncio
import logging
import os
from datetime import timedelta

import sqlalchemy as sa
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import LinkPreviewOptions
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from tudasudavpn.bot_store import users
from tudasudavpn.broadcasts import campaigns, recipients
from tudasudavpn.config import Settings

log = logging.getLogger(__name__)
# Dedicated advisory lock namespace for this worker, not a business parameter.
LOCK_ID = 834197620315


class BroadcastWorker:
    def __init__(self, engine: AsyncEngine, bot: Bot, admin_ids: frozenset[int]):
        self.engine = engine
        self.bot = bot
        self.admin_ids = admin_ids

    async def recover(self):
        # Called only by the holder of the singleton lock. A crash may have
        # happened after Telegram accepted the message but before local commit.
        async with self.engine.begin() as db:
            await db.execute(recipients.update().where(
                recipients.c.status == "sending",
            ).values(status="unknown"))

    async def _finish(self, db):
        outstanding = sa.exists(sa.select(1).select_from(recipients).where(
            recipients.c.campaign_id == campaigns.c.id,
            recipients.c.status.in_(("pending", "sending")),
        )).correlate(campaigns)
        await db.execute(campaigns.update().where(
            campaigns.c.status == "queued", ~outstanding,
        ).values(status="complete", finished_at=sa.func.now()))

    async def claim(self):
        async with self.engine.begin() as db:
            row = (await db.execute(sa.select(campaigns).where(
                campaigns.c.status == "queued",
            ).where(sa.exists(sa.select(1).select_from(recipients).where(
                recipients.c.campaign_id == campaigns.c.id,
                recipients.c.status == "pending", recipients.c.next_attempt <= sa.func.now(),
            )).correlate(campaigns)).order_by(
                campaigns.c.created_at, campaigns.c.id,
            ).limit(1).with_for_update(skip_locked=True))).mappings().one_or_none()
            if row is None:
                await self._finish(db)
                return None
            if row["actor_id"] not in self.admin_ids:
                await db.execute(campaigns.update().where(campaigns.c.id == row["id"]).values(
                    status="canceled", finished_at=sa.func.now(),
                ))
                await db.execute(recipients.update().where(
                    recipients.c.campaign_id == row["id"], recipients.c.status == "pending",
                ).values(status="skipped"))
                return None
            target = (await db.execute(sa.select(recipients).where(
                recipients.c.campaign_id == row["id"], recipients.c.status == "pending",
                recipients.c.next_attempt <= sa.func.now(),
            ).order_by(recipients.c.next_attempt, recipients.c.user_id)
                .limit(1).with_for_update())).mappings().one_or_none()
            if target is None:
                await self._finish(db)
                return None
            allowed = await db.scalar(sa.select(users.c.broadcast_opt_in & ~users.c.blocked)
                                      .where(users.c.id == target["user_id"]))
            condition = (recipients.c.campaign_id == row["id"]) & (
                recipients.c.user_id == target["user_id"])
            if not allowed:
                await db.execute(recipients.update().where(condition).values(status="skipped"))
                return None
            await db.execute(recipients.update().where(condition).values(
                status="sending", attempts=recipients.c.attempts + 1,
            ))
            return row["id"], target["user_id"], row["body"], target["attempts"] + 1

    async def deliver(self) -> float:
        async with self.engine.connect() as db:
            # Persisted retry-after gates the whole broadcast sender even after restart.
            retry = await db.scalar(sa.select(sa.func.max(recipients.c.next_attempt)).where(
                recipients.c.status == "pending", recipients.c.attempts > 0,
            ))
            if retry is not None:
                now = await db.scalar(sa.select(sa.func.clock_timestamp()))
                if retry > now:
                    return (retry - now).total_seconds()
        claimed = await self.claim()
        if claimed is None:
            return 0
        campaign_id, user_id, body, attempts = claimed
        status, wait = "unknown", 0
        try:
            # Final eligibility check minimizes, but cannot eliminate, the
            # race between an external send and opt-out/cancellation.
            async with self.engine.connect() as db:
                allowed = await db.scalar(sa.select(sa.exists(
                    sa.select(1).select_from(campaigns.join(
                        recipients, campaigns.c.id == recipients.c.campaign_id,
                    ).join(users, users.c.id == recipients.c.user_id)).where(
                        campaigns.c.id == campaign_id, campaigns.c.status == "queued",
                        users.c.id == user_id, users.c.broadcast_opt_in, ~users.c.blocked,
                        recipients.c.status == "sending",
                    )
                )))
            if not allowed:
                status = "skipped"
            else:
                await self.bot.send_message(
                    user_id, body + "\n\nОтписаться от новостей: /stop_updates",
                    parse_mode=None, link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                status = "sent"
        except TelegramRetryAfter as exc:
            wait = max(1, exc.retry_after)
            status = "pending" if attempts < 5 else "failed"
        except (TelegramForbiddenError, TelegramBadRequest):
            status = "failed"
        except Exception:
            log.warning("Broadcast delivery outcome uncertain for campaign %s", campaign_id)
        async with self.engine.begin() as db:
            campaign_status = await db.scalar(sa.select(campaigns.c.status).where(
                campaigns.c.id == campaign_id,
            ).with_for_update())
            if status == "pending" and campaign_status != "queued":
                status = "skipped"
            await db.execute(recipients.update().where(
                recipients.c.campaign_id == campaign_id, recipients.c.user_id == user_id,
                recipients.c.status == "sending",
            ).values(status=status, next_attempt=sa.func.now() + timedelta(seconds=wait)))
            await self._finish(db)
        return wait

    async def run(self, rate: int):
        if not 1 <= rate <= 20:
            raise ValueError("Invalid broadcast rate")
        # A session lock avoids two senders for this bot/database. The lock
        # connection stays checked out; never return it locked to the pool.
        async with self.engine.connect() as lock:
            acquired = await lock.scalar(sa.select(sa.func.pg_try_advisory_lock(LOCK_ID)))
            backend_pid = await lock.scalar(sa.select(sa.func.pg_backend_pid()))
            await lock.commit()
            if not acquired:
                raise RuntimeError("Broadcast worker already running")
            try:
                await self.recover()
                while True:
                    # Fail closed if the dedicated lock session is lost.
                    if await lock.scalar(sa.select(sa.func.pg_backend_pid())) != backend_pid:
                        raise RuntimeError("Broadcast lock session lost")
                    await lock.commit()
                    wait = await self.deliver()
                    await asyncio.sleep(max(1 / rate, wait))
            finally:
                try:
                    await lock.execute(sa.select(sa.func.pg_advisory_unlock(LOCK_ID)))
                    await lock.commit()
                except Exception:
                    await lock.invalidate()


async def main():
    if os.environ.get("BROADCAST_ENABLED") != "1":
        raise RuntimeError("Broadcast worker disabled")
    settings = Settings.from_env()
    rate = int(os.environ.get("BROADCAST_RATE", "5"))
    engine = create_async_engine(os.environ["DATABASE_URL"], hide_parameters=True)
    try:
        async with Bot(settings.bot_token) as bot:
            await BroadcastWorker(engine, bot, settings.admin_ids).run(rate)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
