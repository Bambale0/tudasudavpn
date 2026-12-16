"""Reconcile and deliver service notifications without ambiguous resends."""

import asyncio
import logging
import os
from datetime import timedelta
from html import escape

import sqlalchemy as sa
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
)
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from tudasudavpn.bot_store import active_subscription, subscriptions, users
from tudasudavpn.config import Settings, decrypt_vless_config
from tudasudavpn.notices import Notices, jobs, notice_events, render_notice, rules

log = logging.getLogger(__name__)
LOCK_ID = 834197620316


class NoticeWorker:
    def __init__(self, engine: AsyncEngine, bot: Bot, cipher: Fernet | None = None):
        self.engine = engine
        self.bot = bot
        self.notices = Notices(engine)
        self.cipher = cipher

    async def recover(self):
        async with self.engine.begin() as db:
            await db.execute(jobs.update().where(jobs.c.status == "sending").values(
                status="unknown",
            ))

    async def deliver(self) -> float:
        async with self.engine.begin() as db:
            now = await db.scalar(sa.select(sa.func.clock_timestamp()))
            await db.execute(jobs.update().where(
                jobs.c.status == "pending", jobs.c.created_at < now - timedelta(days=1),
            ).values(status="skipped"))
            retry = await db.scalar(sa.select(sa.func.max(jobs.c.next_attempt)).where(
                jobs.c.status == "pending", jobs.c.attempts > 0,
            ))
            if retry is not None and retry > now:
                return (retry - now).total_seconds()
            job = (await db.execute(sa.select(jobs).where(
                jobs.c.status == "pending", jobs.c.next_attempt <= now,
            ).order_by(jobs.c.next_attempt, jobs.c.kind, jobs.c.event_key, jobs.c.user_id)
                .limit(1).with_for_update(skip_locked=True))).mappings().one_or_none()
            if job is None:
                return 0
            match = sa.and_(*(jobs.c[name] == job[name]
                              for name in ("kind", "event_key", "user_id")))
            events = notice_events(job["kind"]).subquery()
            body = await db.scalar(sa.select(rules.c.body).where(
                rules.c.kind == job["kind"], rules.c.enabled,
                sa.exists(sa.select(1).select_from(
                    events.join(users, users.c.id == events.c.user_id),
                ).where(
                    events.c.event_key == job["event_key"], events.c.user_id == job["user_id"],
                    ~users.c.blocked,
                )),
            ))
            if body is None:
                await db.execute(jobs.update().where(match).values(status="skipped"))
                return 0
            config = None
            if job["kind"] == "ready" and self.cipher is not None:
                encrypted = await db.scalar(sa.select(subscriptions.c.encrypted_config).where(
                    subscriptions.c.user_id == job["user_id"], active_subscription(),
                    subscriptions.c.expires_at == job["expires_at"],
                ))
                config = decrypt_vless_config(self.cipher, encrypted)
            await db.execute(jobs.update().where(match).values(
                status="sending", attempts=jobs.c.attempts + 1,
            ))
        status, wait = "unknown", 0
        try:
            extra = {}
            text = render_notice(body, job)
            parse_mode = None
            if job["kind"] == "support_reply":
                extra["reply_markup"] = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="Мои обращения", callback_data="vpn:tickets:0"),
                ]])
            elif job["kind"] == "ready":
                buttons = [
                    [InlineKeyboardButton(text="Android", callback_data="vpn:guide:android"),
                     InlineKeyboardButton(text="iPhone и iPad", callback_data="vpn:guide:ios")],
                    [InlineKeyboardButton(text="Windows", callback_data="vpn:guide:windows"),
                     InlineKeyboardButton(text="macOS", callback_data="vpn:guide:macos")],
                    [InlineKeyboardButton(text="Все инструкции", callback_data="vpn:instructions"),
                     InlineKeyboardButton(text="Моя подписка", callback_data="vpn:subscription")],
                ]
                if config is not None:
                    parse_mode = "HTML"
                    text = (f"{escape(text)}\n\nВаш ключ VPN\n<code>{escape(config)}</code>\n\n"
                            "Добавьте ключ в VPN-приложение. Выберите своё устройство ниже, "
                            "чтобы открыть инструкцию. Храните ключ у себя.")
                    if len(config) <= 256:
                        buttons.insert(0, [InlineKeyboardButton(
                            text="Скопировать ключ", copy_text=CopyTextButton(text=config),
                        )])
                    else:
                        buttons.insert(0, [InlineKeyboardButton(
                            text="Скачать ключ", callback_data="vpn:config",
                        )])
                extra["protect_content"] = True
                extra["reply_markup"] = InlineKeyboardMarkup(inline_keyboard=buttons)
            await self.bot.send_message(
                job["user_id"], text, parse_mode=parse_mode,
                link_preview_options=LinkPreviewOptions(is_disabled=True), **extra,
            )
            status = "sent"
        except TelegramRetryAfter as exc:
            wait = max(1, exc.retry_after)
            status = "pending" if job["attempts"] + 1 < 5 else "failed"
        except (TelegramBadRequest, TelegramForbiddenError):
            status = "failed"
        except Exception:
            log.warning("Service notice outcome uncertain for kind %s", job["kind"])
        async with self.engine.begin() as db:
            await db.execute(jobs.update().where(match, jobs.c.status == "sending").values(
                status=status, next_attempt=sa.func.now() + timedelta(seconds=wait),
            ))
        return wait

    async def run(self, rate: int):
        if not 1 <= rate <= 10:
            raise ValueError("Invalid service notice rate")
        async with self.engine.connect() as lock:
            acquired = await lock.scalar(sa.select(sa.func.pg_try_advisory_lock(LOCK_ID)))
            backend_pid = await lock.scalar(sa.select(sa.func.pg_backend_pid()))
            await lock.commit()
            if not acquired:
                raise RuntimeError("Service notice worker already running")
            try:
                await self.recover()
                next_scan = 0.0
                loop = asyncio.get_running_loop()
                while True:
                    if await lock.scalar(sa.select(sa.func.pg_backend_pid())) != backend_pid:
                        raise RuntimeError("Service notice lock session lost")
                    await lock.commit()
                    if loop.time() >= next_scan:
                        await self.notices.enqueue()
                        next_scan = loop.time() + 15
                    wait = await self.deliver()
                    await asyncio.sleep(max(1 / rate, wait))
            finally:
                try:
                    await lock.execute(sa.select(sa.func.pg_advisory_unlock(LOCK_ID)))
                    await lock.commit()
                except Exception:
                    await lock.invalidate()


async def main():
    if os.environ.get("SERVICE_NOTICES_ENABLED") != "1":
        raise RuntimeError("Service notice worker disabled")
    settings = Settings.from_env(os.environ)
    rate = int(os.environ.get("SERVICE_NOTICES_RATE", "5"))
    key = os.environ.get("VPN_CONFIG_KEY", "").strip()
    cipher = Fernet(key) if key else None
    engine = create_async_engine(os.environ["DATABASE_URL"], hide_parameters=True)
    try:
        async with Bot(settings.bot_token) as bot:
            await NoticeWorker(engine, bot, cipher).run(rate)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
