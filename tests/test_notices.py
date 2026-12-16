import asyncio
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import create_async_engine

from tudasudavpn import notice_worker
from tudasudavpn.bot_store import metadata, plans, subscriptions, users
from tudasudavpn.key_message import key_message
from tudasudavpn.notice_worker import NoticeWorker
from tudasudavpn.notices import KINDS, NoticeConflict, jobs, rules
from tudasudavpn.payments import orders, outbox
from tudasudavpn.support import Support, messages


@pytest.mark.parametrize("size", [256, 257])
def test_vpn_key_message_preserves_the_full_key_at_the_clipboard_limit(size):
    key = "vless://" + "a" * (size - len("vless://"))
    result = key_message(key, "VPN готов", [])
    assert key in result["text"]
    buttons = result["reply_markup"].inline_keyboard
    if size == 256:
        assert buttons[0][0].copy_text.text == key
        assert result["protect_content"] is True
    else:
        assert "<pre>" in result["text"]
        assert not buttons
        assert result["protect_content"] is False


def test_notice_worker_starts_with_environment_settings(monkeypatch):
    monkeypatch.setenv("SERVICE_NOTICES_ENABLED", "1")
    monkeypatch.setenv("SERVICE_NOTICES_RATE", "5")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://synthetic/db")
    monkeypatch.setenv("BOT_TOKEN", "12345:synthetic")
    monkeypatch.setenv("ADMIN_IDS", "123")
    engine = Mock(dispose=AsyncMock())
    run = AsyncMock()
    monkeypatch.setattr(notice_worker, "create_async_engine", Mock(return_value=engine))
    monkeypatch.setattr(NoticeWorker, "run", run)

    asyncio.run(notice_worker.main())

    run.assert_awaited_once_with(5)
    engine.dispose.assert_awaited_once()


def test_notice_delivery_observes_distinct_events_renewals_and_refunds():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration database not configured")

    async def scenario():
        engine = create_async_engine(url, hide_parameters=True)
        schema = f"notice_test_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        bot = AsyncMock()
        cipher = Fernet(Fernet.generate_key())
        key = "vless://synthetic@example.invalid:443?security=reality&type=tcp"
        worker = NoticeWorker(isolated, bot, cipher)
        now = datetime.now(timezone.utc)
        paid_at = now - timedelta(minutes=5)
        active_expiry = now + timedelta(days=30)
        reminder_expiry = now + timedelta(hours=23)
        expiry = now - timedelta(minutes=10)
        ready_id, paid_id = uuid4(), uuid4()
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(metadata.create_all)
                await db.execute(users.insert(), [{"id": uid} for uid in range(101, 105)])
                plan_id = (await db.execute(plans.insert().values(
                    name="Example", duration_days=30, price_stars=10, published=True,
                ).returning(plans.c.id))).scalar_one()
                await db.execute(rules.insert(), [
                    {"kind": kind, "offset_hours": 24 if kind == "reminder" else 0,
                     "body": kind if kind == "support_reply" else kind + " {plan}"}
                    for kind in KINDS
                ])
                await db.execute(subscriptions.insert().values(
                    user_id=101, plan_name="Example", expires_at=active_expiry,
                    encrypted_config=cipher.encrypt(key.encode("ascii")),
                ))
                await db.execute(subscriptions.insert(), [
                    {"user_id": 102, "plan_name": "Example", "expires_at": reminder_expiry},
                    {"user_id": 103, "plan_name": "Example", "expires_at": expiry},
                ])
                await db.execute(orders.insert(), [
                    {"id": order_id, "user_id": user_id, "plan_id": plan_id, "plan_revision": 1,
                     "plan_name": "Example", "duration_days": 30, "amount_kopecks": 10000,
                     "status": "paid", "paid_at": paid_at, "return_url": "https://example.invalid"}
                    for order_id, user_id in ((ready_id, 101), (paid_id, 104))
                ])
                await db.execute(outbox.insert().values(
                    order_id=ready_id, processed_at=paid_at, node_revision=1,
                    target_expires_at=active_expiry,
                ))
            for kind in KINDS:
                await worker.notices.edit(
                    999, kind, 1, True, 24 if kind == "reminder" else 0,
                    kind if kind == "support_reply" else kind + " {plan}",
                )
            with pytest.raises(NoticeConflict):
                await worker.notices.edit(999, "payment", 1, False, 0, "Paid {plan}")
            with pytest.raises(ValueError):
                await worker.notices.edit(999, "payment", 2, False, 0, "{secret}")
            await worker.notices.enqueue()
            async with isolated.begin() as db:
                assert await db.scalar(sa.select(sa.func.count()).select_from(jobs)) == 0
                await db.execute(rules.update().values(enabled_since=now - timedelta(hours=2)))
            await asyncio.gather(worker.notices.enqueue(), worker.notices.enqueue())
            async with isolated.begin() as db:
                assert await db.scalar(sa.select(sa.func.count()).select_from(jobs)) == 5
                await db.execute(subscriptions.update().where(subscriptions.c.user_id == 102)
                                 .values(expires_at=active_expiry))
                await db.execute(orders.update().where(orders.c.id == paid_id)
                                 .values(refunded_kopecks=10000))
            for _ in range(6):
                await worker.deliver()
            delivered = bot.send_message.await_args_list
            ready, = (call for call in delivered if call.args[1].startswith("ready Example"))
            assert ready.args[0] == 101
            assert "<code>" + key.replace("&", "&amp;") + "</code>" in ready.args[1]
            assert ready.kwargs["protect_content"] is True
            ready_buttons = ready.kwargs["reply_markup"].inline_keyboard
            assert ready_buttons[0][0].copy_text.text == key
            assert any(row[0].callback_data == "vpn:instructions" for row in ready_buttons)
            assert {call.args for call in delivered if call is not ready} == {
                (101, "payment Example"), (103, "expired Example"),
            }
            async with isolated.begin() as db:
                assert await db.scalar(sa.select(sa.func.count()).select_from(jobs)
                                       .where(jobs.c.status == "skipped")) == 2
                await db.execute(jobs.update().where(jobs.c.kind == "ready")
                                 .values(status="sending"))
            await worker.recover()
            await worker.notices.enqueue()
            await worker.deliver()
            assert bot.send_message.await_count == 3
            async with isolated.begin() as db:
                assert await db.scalar(sa.select(jobs.c.status).where(jobs.c.kind == "ready")) == (
                    "unknown"
                )
        finally:
            async with engine.begin() as db:
                await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            await engine.dispose()

    asyncio.run(scenario())


def test_support_notice_deduplicates_without_exposing_ticket_body():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration database not configured")

    async def scenario():
        engine = create_async_engine(url, hide_parameters=True)
        schema = f"support_notice_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        bot = AsyncMock()
        worker = NoticeWorker(isolated, bot)
        support = Support(isolated)
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(metadata.create_all)
                await db.execute(users.insert(), [{"id": uid} for uid in (101, 102)])
                await db.execute(rules.insert().values(
                    kind="support_reply", offset_hours=0, body="Ответ поддержки",
                ))
            old = await support.open(101, 1, "Тема", "Первое обращение")
            await support.reply(999, 2, old, 1, "Старый ответ", admin=True)
            async with isolated.begin() as db:
                await db.execute(messages.update().values(
                    created_at=sa.func.now() - timedelta(hours=2),
                ))
            await worker.notices.edit(999, "support_reply", 1, True, 0, "Ответ поддержки")
            with pytest.raises(ValueError):
                await worker.notices.edit(999, "support_reply", 2, True, 0, "{plan}")
            await worker.notices.enqueue()
            async with isolated.connect() as db:
                assert await db.scalar(sa.select(sa.func.count()).select_from(jobs)) == 0
            await support.reply(101, 3, old, 2, "Уточнение", admin=False)
            await support.reply(999, 4, old, 3, "Личный текст ответа", admin=True)
            second = await support.open(102, 5, "Другая тема", "Вопрос")
            await support.reply(999, 6, second, 1, "Другой текст", admin=True)
            await asyncio.gather(worker.notices.enqueue(), worker.notices.enqueue())
            async with isolated.begin() as db:
                assert await db.scalar(sa.select(sa.func.count()).select_from(jobs)) == 2
                await db.execute(users.update().where(users.c.id == 102).values(blocked=True))
            for _ in range(3):
                await worker.deliver()
            bot.send_message.assert_awaited_once()
            call = bot.send_message.await_args
            assert call.args == (101, "Ответ поддержки")
            button = call.kwargs["reply_markup"].inline_keyboard[0][0]
            assert button.callback_data == "vpn:tickets:0"
            await worker.notices.enqueue()
            await worker.deliver()
            assert bot.send_message.await_count == 1
            async with isolated.connect() as db:
                statuses = dict((await db.execute(sa.select(jobs.c.user_id, jobs.c.status))).all())
                assert statuses == {101: "sent", 102: "skipped"}
        finally:
            async with engine.begin() as db:
                await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            await engine.dispose()

    asyncio.run(scenario())
