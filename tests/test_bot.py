import asyncio
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, GetMe, SendMessage, SendPhoto
from aiogram.types import ForceReply, Message, Update, User
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import create_async_engine

from tudasudavpn.admin_drafts import drafts
from tudasudavpn.bot import build_router, keyboard, paired_rows
from tudasudavpn.bot_store import (
    BotStore,
    Plan,
    PlanConflict,
    PlanTerms,
    key_reissues,
    metadata,
    plan_events,
    plans,
    settings,
    subscriptions,
    users,
)
from tudasudavpn.broadcasts import campaigns, recipients
from tudasudavpn.config import Settings, branded_vless_uri
from tudasudavpn.content import PROFILE_TITLE, Content, content_items
from tudasudavpn.control_store import metadata as control_metadata
from tudasudavpn.control_store import nodes, settings_events
from tudasudavpn.device_guides import DEVICE_GUIDES, GUIDES, ROUTER_GUIDES
from tudasudavpn.finance import expenses
from tudasudavpn.fulfillment import metadata as assignment_metadata
from tudasudavpn.lava_billing import LavaBilling
from tudasudavpn.manual_grants import GrantConflict, ManualGrants, grants
from tudasudavpn.notices import jobs, rules
from tudasudavpn.operations import QUEUE_LABELS, Operations
from tudasudavpn.payments import Billing, PaymentError, orders, outbox, refund_observations
from tudasudavpn.promotions import promotions
from tudasudavpn.referrals import referral_rule
from tudasudavpn.subscription_links import SubscriptionLinks
from tudasudavpn.support import Support, messages, tickets
from tudasudavpn.trials import trial_rule, trials

USER = 123456789012
ADMIN = USER + 1
SECOND_USER = USER + 2


class Telegram:
    def __init__(self, bot, dispatcher, api):
        self.bot = bot
        self.dispatcher = dispatcher
        self.api = api
        self.prompt_id = 10000

    async def answer_api(self, bot, method, **kwargs):
        if isinstance(method, GetMe):
            return User(id=bot.id, is_bot=True, first_name="Test bot", username="synthetic_bot")
        if isinstance(method, SendMessage) and isinstance(method.reply_markup, ForceReply):
            self.prompt_id += 1
            return Message.model_validate({
                "message_id": self.prompt_id, "date": 1700000000,
                "chat": {"id": method.chat_id, "type": "private"},
                "from": {"id": bot.id, "is_bot": True, "first_name": "Test bot"},
                "text": method.text,
            }, context={"bot": bot})
        return True

    async def send(
        self, value, *, user=USER, chat_type="private", chat_id=None, message_id=1, photo=None,
        reply_to=None, reply_sender=None, reply_text="Test prompt", plain_text=False,
    ):
        self.api.reset_mock()
        actor = {"id": user, "is_bot": False, "first_name": "Test"}
        message = {
            "message_id": message_id,
            "date": 1700000000,
            "chat": {
                "id": chat_id if chat_id is not None else user,
                "type": chat_type,
            },
        }
        if photo is not None:
            payload = {"message": {**message, "from": actor, "caption": value, "photo": [photo]}}
            if reply_to is not None:
                payload["message"]["reply_to_message"] = {
                    **message, "message_id": reply_to,
                    "from": {"id": self.bot.id, "is_bot": True, "first_name": "Prompt"},
                    "text": "Test prompt",
                }
        elif reply_to is not None:
            reply = {**message, "message_id": reply_to, "from": {
                "id": self.bot.id if reply_sender is None else reply_sender,
                "is_bot": reply_sender is None, "first_name": "Prompt",
            }, "text": reply_text}
            payload = {"message": {**message, "from": actor, "text": value,
                                   "reply_to_message": reply}}
        elif value.startswith("/") or plain_text:
            payload = {"message": {**message, "from": actor, "text": value}}
        else:
            payload = {"callback_query": {
                "id": "test", "from": actor, "chat_instance": "test",
                "message": message, "data": value,
            }}
        await self.dispatcher.feed_update(
            self.bot, Update.model_validate({"update_id": 1, **payload}),
        )
        return [call.args[1] for call in self.api.await_args_list]


def telegram(bot, store, cipher=None, *, test_billing=None, subscription_links=None,
             live_billing=None, payment_test=True, lava_billing=None, lava_admin_only=False):
    dispatcher = Dispatcher()
    dispatcher.include_router(build_router(
        Settings("unused", frozenset({ADMIN})), store, cipher,
        subscription_links=subscription_links, test_billing=test_billing,
        live_billing=live_billing, payment_test=payment_test, lava_billing=lava_billing,
        lava_admin_only=lava_admin_only,
    ))
    api = AsyncMock(return_value=True)
    client = Telegram(bot, dispatcher, api)
    api.side_effect = client.answer_api
    bot.session.make_request = api
    return client


def test_menu_rows_keep_long_labels_and_pair_pagination():
    short = ("Поддержка", "support")
    long = ("Подключить любое другое устройство", "instructions")
    assert paired_rows(short, long) == [(short,), (long,)]
    markup = keyboard(
        ("Пользователи", "admin:users:0"),
        ("Назад", "admin:users:3"),
        ("Далее", "admin:users:5"),
        ("Админ-меню", "admin"),
    )
    assert [[button.callback_data for button in row] for row in markup.inline_keyboard] == [
        ["vpn:admin:users:0"],
        ["vpn:admin:users:3", "vpn:admin:users:5"],
        ["vpn:admin"],
    ]


def test_staging_checkout_buttons_are_private_and_retry_the_same_order():
    async def scenario():
        store = AsyncMock(spec=BotStore)
        store.list_plans.return_value = [Plan(
            id=6, name="Базовая", duration_days=30, price_stars=1,
            published=True, revision=2, price_kopecks=100_000,
        )]
        billing = Mock(spec=Billing)
        order = {
            "status": "pending", "checkout_url": "https://checkout.example.invalid/",
            "plan_name": "Базовая", "amount_kopecks": 100_000,
        }
        billing.reconcile.side_effect = [PaymentError(), order, order]
        async with Bot("12345:synthetic") as bot:
            client = telegram(bot, store, test_billing=billing)
            _, catalog = await client.send("vpn:catalog:0")
            button = catalog.reply_markup.inline_keyboard[0][0]
            assert button.text == "Оформить · Базовая"
            assert "ссылку на оплату в ЮKassa" in catalog.text
            pay = button.callback_data
            assert pay == "vpn:test_pay:6:2"
            denied, = await client.send(pay, user=ADMIN, chat_type="group", chat_id=-1)
            assert denied.show_alert
            denied, = await client.send(pay, chat_id=SECOND_USER)
            assert denied.show_alert
            billing.create_order.assert_not_called()
            responses = await client.send(pay, message_id=10)
            assert "ту же кнопку" in responses[-1].text
            responses = await client.send(pay, message_id=10)
            assert responses[-1].text.startswith("Заказ готов к оплате")
            assert responses[-1].reply_markup.inline_keyboard[0][0].url == order["checkout_url"]
            await client.send(pay, user=SECOND_USER, message_id=10)
        first, retry, second = (call.args for call in billing.create_order.call_args_list)
        assert first == retry
        assert first[0] != second[0]
        assert first[1:] == (USER, 6, 2, "https://t.me/synthetic_bot")
        assert second[1] == SECOND_USER

    asyncio.run(scenario())


def test_live_checkout_buttons_initialize_only_live_orders():
    async def scenario():
        store = AsyncMock(spec=BotStore)
        store.list_plans.return_value = [Plan(
            id=6, name="Базовая", duration_days=30, price_stars=1,
            published=True, revision=2, price_kopecks=100_000,
        )]
        billing = Mock(spec=Billing)
        billing.test_mode = False
        order = {
            "status": "pending", "checkout_url": "https://checkout.example.invalid/",
            "plan_name": "Базовая", "amount_kopecks": 100_000,
        }
        billing.reconcile.side_effect = [PaymentError(), order, order]
        async with Bot("12345:synthetic") as bot:
            client = telegram(bot, store, live_billing=billing, payment_test=False)
            _, catalog = await client.send("vpn:catalog:0")
            pay = catalog.reply_markup.inline_keyboard[0][0].callback_data
            assert pay == "vpn:live_pay:6:2"
            denied, = await client.send("vpn:test_pay:6:2")
            assert denied.show_alert
            denied, = await client.send(pay, chat_type="group", chat_id=-1)
            assert denied.show_alert
            denied, = await client.send(pay, chat_id=SECOND_USER)
            assert denied.show_alert
            billing.create_order.assert_not_called()
            responses = await client.send(pay, message_id=10)
            assert "ту же кнопку" in responses[-1].text
            responses = await client.send(pay, message_id=10)
            assert responses[-1].reply_markup.inline_keyboard[0][0].url == order["checkout_url"]
            await client.send(pay, user=SECOND_USER, message_id=10)
            first, retry, second = (call.args for call in billing.create_order.call_args_list)
            assert first == retry
            assert first[0] != second[0]
            assert first[1:] == (USER, 6, 2, "https://t.me/synthetic_bot")
            billing.reset_mock()
            client = telegram(bot, store, live_billing=billing)
            denied, = await client.send(pay)
            assert denied.show_alert
            billing.create_order.assert_not_called()

    asyncio.run(scenario())


def test_disabled_checkout_keeps_purchase_button_without_creating_order():
    async def scenario():
        store = AsyncMock(spec=BotStore)
        store.list_plans.return_value = [Plan(
            id=6, name="Базовая", duration_days=30, price_stars=1,
            published=True, revision=2, price_kopecks=100_000,
        )]
        async with Bot("12345:synthetic") as bot:
            client = telegram(bot, store, payment_test=False)
            _, catalog = await client.send("vpn:catalog:0")
            assert "временно недоступна" in catalog.text
            button = catalog.reply_markup.inline_keyboard[0][0]
            assert button.text == "Оформить · Базовая"
            assert button.callback_data == "vpn:lava_pay:6:2"
            unavailable, = await client.send(button.callback_data)
            assert unavailable.show_alert and "временно недоступна" in unavailable.text
            denied, = await client.send(button.callback_data, chat_type="group", chat_id=-1)
            assert denied.show_alert and denied.text == "Доступ запрещён."
            denied, = await client.send("vpn:live_pay:6:2")
            assert denied.show_alert
            store.register.assert_not_awaited()

    asyncio.run(scenario())


def test_admin_checks_every_entry_point():
    async def scenario():
        store = AsyncMock(spec=BotStore)
        async with Bot("12345:synthetic") as bot:
            client = telegram(bot, store)
            assert (await client.send("/admin"))[0].text == "Доступ запрещён."
            assert await client.send("/admin", user=ADMIN, chat_type="group", chat_id=-1) == []
            for action in ("vpn:admin", "vpn:admin:overview", "vpn:admin:catalog:0",
                           "vpn:admin:keys", "vpn:admin:masters", "vpn:admin:settings",
                           "vpn:admin:reviews:0", "vpn:admin:queues",
                           "vpn:admin:notices", "vpn:admin:notices:reminder", "vpn:admin:trial"):
                for context in (
                    {},
                    {"user": ADMIN, "chat_type": "group", "chat_id": -1},
                    {"user": ADMIN, "chat_id": USER},
                ):
                    response, = await client.send(action, **context)
                    assert isinstance(response, AnswerCallbackQuery)
                    assert response.show_alert
            for action in ("vpn:admin:users:0", "vpn:admin:user:123",
                           "vpn:admin:commit:123:1:block"):
                denied, = await client.send(action)
                assert denied.show_alert
            denied, = await client.send("/grant 123 1 1")
            assert denied.text == "Доступ запрещён."
            denied, = await client.send("/notice_edit payment 1 on 0 | Test")
            assert denied.text == "Доступ запрещён."
            denied, = await client.send("/trial_settings 1 on 1 7")
            assert denied.text == "Доступ запрещён."
            for action in ("vpn:admin:finance:day", "vpn:admin:financecsv:day"):
                denied, = await client.send(action)
                assert denied.show_alert
            denied, = await client.send("/expense 2026-04-15 100 | Test")
            assert denied.text == "Доступ запрещён."
            denied, = await client.send("vpn:admin:tickets:0")
            assert denied.show_alert
            denied, = await client.send("/ticket_reply 1 1 | Test")
            assert denied.text == "Доступ запрещён."
            denied, = await client.send("/content_edit welcome 0 | Test")
            assert denied.text == "Доступ запрещён."
            denied, = await client.send("vpn:admin:content:welcome")
            assert denied.show_alert
            denied, = await client.send("vpn:admin:promos")
            assert denied.show_alert
            denied, = await client.send("/promo_add FIRST 15% 1 5 -")
            assert denied.text == "Доступ запрещён."
            denied, = await client.send(f"vpn:admin:grantok:{uuid4().hex}")
            assert denied.show_alert
            for action in ("vpn:admin:nodes:0", f"vpn:admin:node:{uuid4().hex}",
                           f"vpn:admin:nc:{uuid4().hex}:1"):
                denied, = await client.send(action)
                assert denied.show_alert
            denied, = await client.send(f"/node_edit {uuid4().hex} 1 10 | Test")
            assert denied.text == "Доступ запрещён."
            denied, = await client.send("/broadcast all Test")
            assert denied.text == "Доступ запрещён."
            for action in ("vpn:admin:broadcasts", f"vpn:admin:bcgo:{uuid4().hex}",
                           f"vpn:admin:bcstop:{uuid4().hex}"):
                denied, = await client.send(action)
                assert denied.show_alert
            denied, = await client.send("/ref_config 0 on 1 7 14")
            assert denied.text == "Доступ запрещён."
            denied, = await client.send("vpn:admin:referrals:0")
            assert denied.show_alert
            denied, = await client.send(f"vpn:admin:refc:123:{uuid4().hex}")
            assert denied.show_alert
            denied, = await client.send("/user 123")
            assert denied.text == "Доступ запрещён."
            store.overview.assert_not_awaited()
            store.list_plans.assert_not_awaited()
            for action in ("vpn:admin:new", "vpn:admin:plan:1", "vpn:admin:apply:1:1:1",
                           "vpn:admin:pe:1:1", "vpn:admin:pr:1:1", "vpn:admin:find",
                           f"vpn:admin:gs:{uuid4().hex}:1", f"vpn:admin:ne:{uuid4().hex}:1",
                           "vpn:admin:bnew:all", f"vpn:admin:dsave:{uuid4().hex}",
                           "vpn:admin:promo_new", "vpn:admin:ps:TEST:1:0",
                           "vpn:admin:rf:0:1", "vpn:admin:nt:reminder:1",
                           "vpn:admin:ns:reminder:1:1", "vpn:admin:tr:1:1",
                           "vpn:admin:ce:welcome:0", "vpn:admin:cr:photo:0",
                           "vpn:admin:ta:1:1"):
                response, = await client.send(action)
                assert response.show_alert
            for command in ("/plan_create A | 30 | 10", "/plan_edit 1 1 | A | 30 | 10"):
                response, = await client.send(command)
                assert response.text == "Доступ запрещён."
            store.create_plan.assert_not_awaited()
            store.edit_plan.assert_not_awaited()
            store.plan.assert_not_awaited()
            store.set_plan_visibility.assert_not_awaited()

    asyncio.run(scenario())


@pytest.fixture
def database_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration database not configured")
    return url


def test_private_menu_with_postgres(database_url):
    async def scenario():
        engine = create_async_engine(database_url, hide_parameters=True)
        schema = f"bot_test_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        cipher = Fernet(Fernet.generate_key())
        config = b"vless://synthetic@example.invalid"
        expiry = datetime.now(timezone.utc) + timedelta(days=1)
        try:
            async with engine.begin() as connection:
                await connection.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as connection:
                await connection.run_sync(metadata.create_all)
                await connection.run_sync(control_metadata.create_all)
                await connection.execute(plans.insert(), [
                    {"name": f"Тариф {i}", "price_stars": i + 1, "duration_days": 10,
                     "price_kopecks": 100000 * (i + 1) if i < 9 else None,
                     "published": i != 9}
                    for i in range(11)
                ])
                await connection.execute(
                    settings.insert().values(name="support_contact", value="@test_support"),
                )
            store = BotStore(isolated)
            async with Bot("12345:synthetic") as bot:
                client = telegram(bot, store, cipher)
                assert await client.send("/start", chat_type="group", chat_id=-1) == []
                await asyncio.gather(*(store.register(USER) for _ in range(6)))
                home, = await client.send("/start")
                assert isinstance(home, SendMessage)
                home_rows = home.reply_markup.inline_keyboard
                assert [len(row) for row in home_rows] == [1, 2, 2, 1]
                assert home_rows[0][0].style == "primary"
                assert [button.callback_data for row in home_rows for button in row] == [
                    "vpn:catalog:0", "vpn:subscription", "vpn:instructions", "vpn:support",
                    "vpn:news", "vpn:faq",
                ]
                _, faq = await client.send("vpn:faq")
                assert "Где взять ключ?" in faq.text
                assert faq.reply_markup.inline_keyboard[1][1].callback_data == "vpn:support"
                _, news = await client.send("vpn:news")
                news_rows = news.reply_markup.inline_keyboard
                assert [len(row) for row in news_rows] == [2, 1]
                assert [button.callback_data for row in news_rows for button in row] == [
                    "vpn:news:on", "vpn:news:off", "vpn:home",
                ]
                for action, expected in (("vpn:news:on", True), ("vpn:news:off", False)):
                    await client.send(action)
                    async with isolated.connect() as connection:
                        consent = sa.select(users.c.broadcast_opt_in).where(users.c.id == USER)
                        assert await connection.scalar(consent) is expected
                await client.send("/start", user=SECOND_USER)
                _, first = await client.send("vpn:catalog:0")
                assert "Тариф 0" in first.text and "Тариф 8" not in first.text
                assert "1000.00 ₽" in first.text and "⭐" not in first.text
                first_actions = [
                    b.callback_data for row in first.reply_markup.inline_keyboard for b in row
                ]
                assert len([action for action in first_actions if ":lava_pay:" in action]) == 8
                assert "vpn:catalog:1" in first_actions
                _, second = await client.send("vpn:catalog:1")
                assert "Тариф 8" in second.text and "Тариф 9" not in second.text
                assert "Тариф 10" not in second.text
                _, support = await client.send("vpn:support")
                assert "@test_support" in support.text and "Мои обращения" in support.text
                _, instructions = await client.send("vpn:instructions")
                assert "Выберите устройство" in instructions.text
                _, empty = await client.send("vpn:subscription")
                assert empty.text.startswith("У вас пока нет подписки.")

                async with isolated.begin() as connection:
                    await connection.execute(subscriptions.insert().values(
                        user_id=USER, plan_name="Тариф 0", expires_at=expiry,
                        encrypted_config=cipher.encrypt(config),
                    ))
                    user_count = sa.select(sa.func.count()).select_from(users)
                    assert await connection.scalar(user_count) == 2

                _, subscription = await client.send("vpn:subscription")
                assert "Активна" in subscription.text
                assert PROFILE_TITLE in subscription.text
                assert subscription.reply_markup.inline_keyboard[0][0].callback_data == "vpn:config"
                service = SubscriptionLinks(isolated, cipher, "https://vpn.example.invalid")
                linked_client = telegram(bot, store, cipher, subscription_links=service)
                _, linked = await linked_client.send("vpn:subscription")
                assert linked.reply_markup.inline_keyboard[0][0].callback_data == "vpn:sub_link"
                assert "Happ" in linked.text and "LOCAL" in linked.text
                _, link_message = await linked_client.send("vpn:sub_link")
                assert link_message.reply_markup.inline_keyboard[0][0].copy_text.text.startswith(
                    "https://vpn.example.invalid/v1/subscriptions/",
                )
                client = telegram(bot, store, cipher)
                _, key_message = await client.send("vpn:config")
                assert isinstance(key_message, SendMessage)
                assert key_message.protect_content is True
                assert config.decode("ascii") in key_message.text
                assert key_message.reply_markup.inline_keyboard[0][0].copy_text.text == (
                    branded_vless_uri(config.decode("ascii"), PROFILE_TITLE)
                )
                assert PROFILE_TITLE in key_message.text
                _, photo = await client.send("vpn:qr")
                assert isinstance(photo, SendPhoto)
                assert photo.photo.data.startswith(b"\x89PNG") and photo.protect_content
                assert PROFILE_TITLE in photo.caption
                _, denied = await client.send("vpn:config", user=SECOND_USER)
                assert denied.text.startswith("Конфигурация сейчас недоступна.")
                forbidden, = await client.send("vpn:qr", chat_type="group", chat_id=-1)
                assert forbidden.show_alert

                now = datetime.now(timezone.utc)
                async with isolated.begin() as connection:
                    await connection.execute(subscriptions.insert().values(
                        user_id=SECOND_USER, plan_name="Expired",
                        expires_at=now - timedelta(days=1),
                    ))
                    plan_id = await connection.scalar(sa.select(plans.c.id).limit(1))
                    await connection.execute(orders.insert(), [
                        {"id": uuid4(), "user_id": USER, "plan_id": plan_id,
                         "plan_revision": 1, "plan_name": "Example", "duration_days": 30,
                         "amount_kopecks": amount, "status": status, "paid_at": paid_at,
                         "return_url": "https://example.invalid", "provider_test": test,
                         "provider_shop_id": "test-shop" if test else "live-shop"}
                        for amount, status, paid_at, test in (
                            (150000, "paid", now, True), (250000, "paid", now, False),
                            (999999, "pending", None, False),
                            (999999, "paid", now - timedelta(days=40), False),
                        )
                    ])
                    await connection.execute(nodes.insert(), [
                        {"id": uuid4(), "token_digest": bytes([i]) * 32,
                         "test_fulfillment": test, "desired_revision": 1,
                         "applied_revision": applied, "snapshot": b"synthetic",
                         "last_seen": seen, "last_ack_at": seen}
                        for i, test, applied, seen in (
                            (1, True, 1, now), (2, False, 1, now),
                            (3, False, 0, now - timedelta(minutes=5)),
                        )
                    ])
                admin, = await client.send("/admin", user=ADMIN)
                admin_rows = admin.reply_markup.inline_keyboard
                assert [len(row) for row in admin_rows] == [2] * 8
                assert [b.text for row in admin_rows[:6] for b in row] == [
                    "👥 Клиенты", "🔑 Управление ключами",
                    "💰 Финансы", "📊 Статистика",
                    "💎 Тарифы", "🖥 Серверы",
                    "🎁 Промокоды", "📣 Рассылка",
                    "💬 Поддержка", "🔔 Уведомления",
                    "🧑‍💻 Мастера", "⚙️ Настройки",
                ]
                assert all(b.style == "success" for row in admin_rows[:6] for b in row)
                assert "Добро пожаловать, Test!" in admin.text
                assert "Всего клиентов: 2" in admin.text
                assert "Активных подписок: 1" in admin.text
                assert "Истекших подписок: 1" in admin.text
                assert "Выручка за сегодня: 1 500 ₽" in admin.text
                assert "Выручка за месяц: 1 500 ₽" in admin.text
                assert "Серверы: 1 из 1" in admin.text
                _, returned = await client.send("vpn:admin", user=ADMIN)
                assert returned.text == admin.text
                assert returned.reply_markup == admin.reply_markup
                for route, expected in (
                    ("keys", {"vpn:admin:users:0", "vpn:admin:find"}),
                    ("masters", {"vpn:admin:new", "vpn:admin:promo_new"}),
                    ("settings", {"vpn:admin:content", "vpn:admin:trial",
                                  "vpn:admin:referrals:0"}),
                ):
                    _, section = await client.send(f"vpn:admin:{route}", user=ADMIN)
                    assert expected <= {
                        b.callback_data for row in section.reply_markup.inline_keyboard
                        for b in row
                    }
                live_client = telegram(bot, store, cipher, payment_test=False)
                live_admin, = await live_client.send("/admin", user=ADMIN)
                assert "Выручка за сегодня: 2 500 ₽" in live_admin.text
                assert "Выручка за месяц: 2 500 ₽" in live_admin.text
                assert "Серверы: 1 из 2" in live_admin.text
                assert live_admin.reply_markup == admin.reply_markup
                client = telegram(bot, store, cipher)
                _, overview = await client.send("vpn:admin:overview", user=ADMIN)
                assert "Пользователи: 2" in overview.text
                assert "Опубликованные тарифы: 10" in overview.text
                assert "Активные подписки: 1" in overview.text
                _, catalog = await client.send("vpn:admin:catalog:1", user=ADMIN)
                assert "Тариф 9 · 10 дн. · цена в рублях не задана · скрыт" in catalog.text

                for change in (
                    {"expires_at": expiry - timedelta(days=2)},
                    {"expires_at": expiry, "revoked_at": datetime.now(timezone.utc)},
                ):
                    async with isolated.begin() as connection:
                        await connection.execute(
                            subscriptions.update().where(subscriptions.c.user_id == USER)
                            .values(**change),
                        )
                    _, denied = await client.send("vpn:qr")
                    assert denied.text.startswith("Конфигурация сейчас недоступна.")
                    _, inactive = await client.send("vpn:subscription")
                    assert "Неактивна" in inactive.text
                    inactive_actions = inactive.reply_markup.inline_keyboard
                    assert [b.callback_data for row in inactive_actions for b in row] == [
                        "vpn:catalog:0", "vpn:support", "vpn:home",
                    ]

                async with isolated.begin() as connection:
                    await connection.execute(plans.insert().values(
                        name="Контрольная оплата", price_stars=1, duration_days=1,
                        price_kopecks=10000, published=True, admin_only=True,
                    ))
                _, public = await client.send("vpn:catalog:1")
                assert "Контрольная оплата" not in public.text
                _, admin_catalog = await client.send("vpn:catalog:1", user=ADMIN)
                assert "Контрольная оплата" in admin_catalog.text
                assert "100.00 ₽" in admin_catalog.text
        finally:
            try:
                async with engine.begin() as connection:
                    await connection.execute(sa.schema.DropSchema(schema, cascade=True,
                                                                 if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(scenario())


def test_support_ticket_access_reply_and_close_in_private_telegram(database_url):
    async def scenario():
        engine = create_async_engine(database_url, hide_parameters=True)
        schema = f"support_test_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        try:
            async with engine.begin() as connection:
                await connection.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as connection:
                await connection.run_sync(metadata.create_all)
            async with Bot("12345:synthetic") as bot:
                client = telegram(bot, BotStore(isolated))
                assert await client.send(
                    "/ticket Connection | Group message", chat_type="group", chat_id=-1,
                ) == []
                rejected, = await client.send("/ticket Secret | vless://synthetic@example.invalid")
                assert "не сохранено" in rejected.text
                opened, = await client.send("/ticket Connection | Client cannot connect")
                assert "#1 · Connection" in opened.text and "Client cannot connect" in opened.text
                duplicate, = await client.send("/ticket Connection | Client cannot connect")
                assert duplicate.text == opened.text
                _, forbidden = await client.send("vpn:ticket:1:0", user=SECOND_USER)
                assert forbidden.text == "Обращение недоступно."
                _, queue = await client.send("vpn:admin:tickets:0", user=ADMIN)
                assert queue.reply_markup.inline_keyboard[0][0].callback_data == (
                    "vpn:admin:ticket:1:0"
                )
                replied, = await client.send("/ticket_reply 1 1 | Check the selected profile",
                                             user=ADMIN, message_id=2)
                assert "Check the selected profile" in replied.text
                _, stale = await client.send("vpn:tclose:1:1")
                assert "уже изменилось" in stale.text
                _, view = await client.send("vpn:ticket:1:0")
                assert "Check the selected profile" in view.text
                _, closed = await client.send("vpn:tclose:1:2")
                assert "Закрыто" in closed.text
                _, queue = await client.send("vpn:admin:tickets:0", user=ADMIN)
                assert queue.text.startswith("Открытых обращений нет.")
        finally:
            async with engine.begin() as connection:
                await connection.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            await engine.dispose()

    asyncio.run(scenario())


def test_bot_editor_updates_copy_menu_and_welcome_photo(database_url):
    async def scenario():
        engine = create_async_engine(database_url, hide_parameters=True)
        schema = f"content_test_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        try:
            async with engine.begin() as connection:
                await connection.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as connection:
                await connection.run_sync(metadata.create_all)
            async with Bot("12345:synthetic") as bot:
                client = telegram(bot, BotStore(isolated))
                initial, = await client.send("/start")
                assert "tuda suda VPN" in initial.text and "Как подключиться" in initial.text
                for key, value in (("welcome", "Hello"), ("faq", "Common answers"),
                                   ("catalog_button", "Choose a plan")):
                    saved, = await client.send(f"/content_edit {key} 0 | {value}", user=ADMIN)
                    assert saved.text == "Содержимое обновлено."
                stale, = await client.send("/content_edit welcome 0 | Wrong", user=ADMIN)
                assert "не сохранено" in stale.text
                home, = await client.send("/start")
                assert home.text == "Hello"
                assert home.reply_markup.inline_keyboard[0][0].text == "Choose a plan"
                assert home.reply_markup.inline_keyboard[-1][0].callback_data == "vpn:faq"
                _, faq = await client.send("vpn:faq")
                assert faq.text == "Common answers"
                saved, = await client.send("/content_photo 0", user=ADMIN, photo={
                    "file_id": "test-photo-id", "file_unique_id": "test-photo", "width": 200,
                    "height": 100,
                })
                assert saved.text == "Содержимое обновлено."
                media, = await client.send("/start")
                assert isinstance(media, SendPhoto) and media.caption == "Hello"
                assert media.photo == "test-photo-id"
                await client.send("/content_reset photo 1", user=ADMIN)
                restored, = await client.send("/start")
                assert isinstance(restored, SendMessage) and restored.text == "Hello"
        finally:
            async with engine.begin() as connection:
                await connection.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            await engine.dispose()

    asyncio.run(scenario())


def test_admin_plan_lifecycle(database_url):
    async def scenario():
        engine = create_async_engine(database_url, hide_parameters=True)
        schema = f"plan_test_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        try:
            async with engine.begin() as connection:
                await connection.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as connection:
                await connection.run_sync(metadata.create_all)
            store = BotStore(isolated)
            async with Bot("12345:synthetic") as bot:
                client = telegram(bot, store)
                command = "/plan_create Старт | 30 | 100"
                for _ in range(2):
                    created, = await client.send(command, user=ADMIN)
                    assert "Скрыт" in created.text
                plan, = await store.list_plans(0, 10, include_hidden=True)
                assert not await store.list_plans(0, 10, include_hidden=False)
                _, confirmation = await client.send(
                    f"vpn:admin:vis:{plan.id}:1:1", user=ADMIN,
                )
                assert "Подтвердить" in confirmation.reply_markup.inline_keyboard[0][0].text
                assert not await store.list_plans(0, 10, include_hidden=False)
                _, published = await client.send(
                    f"vpn:admin:apply:{plan.id}:1:1", user=ADMIN,
                )
                assert "Опубликован" in published.text
                assert len(await store.list_plans(0, 10, include_hidden=False)) == 1
                _, stale = await client.send(f"vpn:admin:apply:{plan.id}:1:1", user=ADMIN)
                assert "Тариф изменился" in stale.text
                edited, = await client.send(
                    f"/plan_edit {plan.id} 2 | Стандарт | 60 | 180", user=ADMIN,
                )
                assert "60 дн. · 180 ⭐" in edited.text
                _, hidden = await client.send(
                    f"vpn:admin:apply:{plan.id}:3:0", user=ADMIN,
                )
                assert "Скрыт" in hidden.text
                assert not await store.list_plans(0, 10, include_hidden=False)
                with pytest.raises(PlanConflict):
                    await store.edit_plan(ADMIN, plan.id, 2, PlanTerms("Stale", 1, 1))
            async with isolated.connect() as connection:
                actions = (await connection.execute(
                    sa.select(plan_events.c.action).order_by(plan_events.c.id)
                )).scalars().all()
                assert actions == ["create", "publish", "edit", "hide"]
        finally:
            try:
                async with engine.begin() as connection:
                    await connection.execute(sa.schema.DropSchema(schema, cascade=True,
                                                                 if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("name,days,price", [
    ("", 1, 1), ("x\ny", 1, 1), ("x|y", 1, 1), ("X", 0, 1),
    ("X", 1, -1), ("X", 1, 2147483648),
])
def test_invalid_plan_terms(name, days, price):
    with pytest.raises(ValueError):
        PlanTerms(name, days, price)


def test_manual_grant_confirmation_is_actor_bound(database_url):
    async def scenario():
        engine = create_async_engine(database_url, hide_parameters=True)
        schema = f"grant_test_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(metadata.create_all)
                await db.execute(users.insert().values(id=USER))
                plan_id = (await db.execute(plans.insert().values(
                    name="Example", duration_days=30, price_stars=100,
                ).returning(plans.c.id))).scalar_one()
            service = ManualGrants(isolated)
            first = await service.draft(ADMIN, 123, USER, 1, plan_id, 7)
            repeated = await service.draft(ADMIN, 123, USER, 1, plan_id, 7)
            assert first["id"] == repeated["id"]
            canceled = await service.draft(ADMIN, 125, USER, 1, plan_id, 7)
            assert await service.cancel(ADMIN, canceled["id"]) == USER
            assert await service.cancel(ADMIN, canceled["id"]) == USER
            with pytest.raises(GrantConflict):
                await service.confirm(ADMIN, canceled["id"])
            assert not await service.pending(USER)
            with pytest.raises(GrantConflict):
                await service.confirm(SECOND_USER, first["id"])
            with pytest.raises(GrantConflict):
                await service.confirm(ADMIN, first["id"], protected_ids={USER})
            await service.confirm(ADMIN, first["id"])
            await service.confirm(ADMIN, first["id"])
            with pytest.raises(GrantConflict):
                await service.cancel(ADMIN, first["id"])
            assert await service.pending(USER)
            second = await service.draft(ADMIN, 124, USER, 1, plan_id, 7)
            with pytest.raises(GrantConflict):
                await service.confirm(ADMIN, second["id"])
            async with isolated.connect() as db:
                assert await db.scalar(sa.select(sa.func.count()).select_from(grants).where(
                    grants.c.confirmed_at.is_not(None),
                )) == 1
        finally:
            try:
                async with engine.begin() as db:
                    await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(scenario())


def test_guided_tariffs_search_and_broadcast(database_url):
    async def scenario():
        engine = create_async_engine(database_url, hide_parameters=True)
        schema = f"guided_test_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        store = BotStore(isolated)
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(control_metadata.create_all)
                await db.run_sync(metadata.create_all)
                await db.run_sync(assignment_metadata.create_all)
            async with Bot("12345:synthetic") as bot:
                client = telegram(bot, store)

                async def reply(value, msg, prompt=None, **context):
                    return await client.send(
                        value, user=ADMIN, message_id=msg,
                        reply_to=prompt if prompt is not None else client.prompt_id,
                        **context,
                    )

                _, name = await client.send("vpn:admin:new", user=ADMIN)
                assert isinstance(name.reply_markup, ForceReply)
                first = client.prompt_id
                assert await reply("Ignored", 80, reply_sender=USER) == []
                assert await client.send("Ignored", user=USER, reply_to=first) == []
                days, = await reply("Стандарт", 81)
                assert "срок" in days.text
                invalid, = await reply("0", 82)
                assert "Неверное" in invalid.text
                stale, = await reply("Other", 83, prompt=first)
                assert "устарел" in stale.text
                stars, = await reply("30", 84)
                assert "Stars" in stars.text
                preview, = await reply("100", 85)
                save, cancel = [r[0].callback_data for r in preview.reply_markup.inline_keyboard]
                assert "30 дн. · 100" in preview.text
                assert not await store.list_plans(0, 10, include_hidden=True)
                denied, = await client.send(save, user=USER)
                assert denied.show_alert
                _, created = await client.send(save, user=ADMIN)
                assert "Скрыт" in created.text
                _, repeat = await client.send(save, user=ADMIN)
                assert "устарел" in repeat.text
                plan, = await store.list_plans(0, 10, include_hidden=True)
                assert plan.name == "Стандарт" and plan.duration_days == 30
                await client.send(f"vpn:admin:pr:{plan.id}:{plan.revision}", user=ADMIN)
                preview, = await reply("500.25", 86)
                save, cancel = [r[0].callback_data for r in preview.reply_markup.inline_keyboard]
                await client.send(cancel, user=ADMIN)
                await client.send(save, user=ADMIN)
                assert (await store.plan(plan.id)).price_kopecks is None
                await client.send(f"vpn:admin:pr:{plan.id}:{plan.revision}", user=ADMIN)
                preview, = await reply("600.50", 87)
                save = preview.reply_markup.inline_keyboard[0][0].callback_data
                await client.send(save, user=ADMIN)
                updated = await store.plan(plan.id)
                assert updated.price_kopecks == 60050 and updated.revision == 2

                await client.send(f"vpn:admin:pe:{plan.id}:2", user=ADMIN)
                await reply("Премиум", 88)
                await reply("60", 89)
                preview, = await reply("200", 90)
                save = preview.reply_markup.inline_keyboard[0][0].callback_data
                await store.set_rub_price(ADMIN, plan.id, 2, 70000)
                _, stale = await client.send(save, user=ADMIN)
                assert "устарел" in stale.text
                assert (await store.plan(plan.id)).name == "Стандарт"
                await client.send("/cancel", user=ADMIN)
                await store.register(USER)
                await client.send("vpn:admin:find", user=ADMIN)
                card, = await reply(str(USER), 91)
                assert str(USER) in card.text

                await client.send("vpn:admin:bnew:all", user=ADMIN)
                preview, summary = await reply("Тестовая новость", 92)
                assert "Тестовая новость" in preview.text
                assert "Черновик" in summary.text
                async with isolated.connect() as db:
                    row = (await db.execute(sa.select(campaigns))).mappings().one()
                    assert row["status"] == "draft" and row["body"] == "Тестовая новость"
                    assert await db.scalar(sa.select(sa.func.count()).select_from(drafts)) == 0
                    assert await db.scalar(sa.select(sa.func.count()).select_from(plans)) == 1
        finally:
            try:
                async with engine.begin() as db:
                    await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(scenario())


def test_guided_grants_and_node_settings(database_url):
    async def scenario():
        engine = create_async_engine(database_url, hide_parameters=True)
        schema = f"guided_access_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        store = BotStore(isolated)
        node_id = uuid4()
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(control_metadata.create_all)
                await db.run_sync(metadata.create_all)
                await db.run_sync(assignment_metadata.create_all)
                await db.execute(nodes.insert().values(
                    id=node_id, token_digest=b"x" * 32, label="Old", capacity=25,
                ))
            await store.register(USER)
            plan = await store.create_plan(ADMIN, 71, PlanTerms("Стандарт", 30, 100))
            async with Bot("12345:synthetic") as bot:
                client = telegram(bot, store)

                async def reply(text, message_id):
                    return await client.send(
                        text, user=ADMIN, reply_to=client.prompt_id, message_id=message_id,
                    )

                async def choose():
                    _, menu = await client.send(f"vpn:admin:grant:{USER}", user=ADMIN)
                    select = menu.reply_markup.inline_keyboard[0][0].callback_data
                    assert len(select.encode()) <= 64
                    _, prompt = await client.send(select, user=ADMIN)
                    assert "число дней" in prompt.text
                    return select

                old = await choose()
                _, stale = await client.send(old, user=ADMIN)
                assert "устарел" in stale.text
                invalid, = await reply("0", 81)
                assert "Неверное" in invalid.text
                preview, = await reply("-", 82)
                assert "Добавить дней: 30" in preview.text
                confirm, cancel = [r[0].callback_data for r in preview.reply_markup.inline_keyboard]
                await client.send(cancel, user=ADMIN)
                _, denied = await client.send(confirm, user=ADMIN)
                assert "устарел" in denied.text

                await choose()
                preview, = await reply("45", 83)
                confirm = preview.reply_markup.inline_keyboard[0][0].callback_data
                _, accepted = await client.send(confirm, user=ADMIN)
                assert "Запрос сохранён" in accepted.text
                await client.send(confirm, user=ADMIN)
                async with isolated.connect() as db:
                    rows = (await db.execute(sa.select(grants))).mappings().all()
                    active = [r for r in rows if r["confirmed_at"] is not None]
                    assert len(active) == 1 and active[0]["duration_days"] == 45

                await choose()
                await store.set_rub_price(ADMIN, plan.id, plan.revision, 12300)
                stale, = await reply("-", 84)
                assert "изменился" in stale.text

                _, card = await client.send(f"vpn:admin:node:{node_id.hex}", user=ADMIN)
                edit = card.reply_markup.inline_keyboard[1][0].callback_data
                _, prompt = await client.send(edit, user=ADMIN)
                assert "название сервера" in prompt.text
                await reply("New", 85)
                preview, = await reply("-", 86)
                assert "без лимита" in preview.text
                save = preview.reply_markup.inline_keyboard[0][0].callback_data
                await client.send(save, user=ADMIN)
                await client.send(save, user=ADMIN)
                async with isolated.connect() as db:
                    row = (await db.execute(sa.select(nodes).where(
                        nodes.c.id == node_id,
                    ))).mappings().one()
                    assert row["label"] == "New" and row["capacity"] is None
                    assert row["admin_revision"] == 2

                await client.send(f"vpn:admin:ne:{node_id.hex}:2", user=ADMIN)
                await reply("Stale", 87)
                preview, = await reply("50", 88)
                save = preview.reply_markup.inline_keyboard[0][0].callback_data
                from tudasudavpn.node_admin import NodeAdmin

                await NodeAdmin(isolated).maintenance(ADMIN, node_id, 2, True)
                _, stale = await client.send(save, user=ADMIN)
                assert "устарел" in stale.text
                async with isolated.connect() as db:
                    row = (await db.execute(sa.select(nodes).where(
                        nodes.c.id == node_id,
                    ))).mappings().one()
                    assert row["label"] == "New" and row["capacity"] is None
                    assert row["maintenance"] is True
                    assert await db.scalar(
                        sa.select(sa.func.count()).select_from(settings_events)
                    ) == 2
        finally:
            try:
                async with engine.begin() as db:
                    await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(scenario())


def test_guided_marketing_settings(database_url):
    async def scenario():
        engine = create_async_engine(database_url, hide_parameters=True)
        schema = f"guided_marketing_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        store = BotStore(isolated)
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(control_metadata.create_all)
                await db.run_sync(metadata.create_all)
                await db.run_sync(assignment_metadata.create_all)
                await db.execute(rules.insert().values(
                    kind="reminder", offset_hours=24, body="До {expiry}", enabled=False,
                ))
            plan = await store.create_plan(ADMIN, 71, PlanTerms("Бонус", 30, 100))
            await store.set_plan_visibility(ADMIN, plan.id, plan.revision, True)
            async with Bot("12345:synthetic") as bot:
                client = telegram(bot, store)

                async def reply(value, msg):
                    return await client.send(
                        value, user=ADMIN, message_id=msg, reply_to=client.prompt_id,
                    )

                def save_action(preview):
                    return preview.reply_markup.inline_keyboard[0][0].callback_data

                _, menu = await client.send("vpn:admin:promos", user=ADMIN)
                await client.send(menu.reply_markup.inline_keyboard[0][0].callback_data, user=ADMIN)
                await reply("promo-2026", 81)
                invalid, = await reply("100%", 82)
                assert "Неверное" in invalid.text
                await reply("20%", 83)
                await reply("3", 84)
                await reply("50", 85)
                preview, = await reply("-", 86)
                assert "PROMO-2026" in preview.text and "20%" in preview.text
                save = save_action(preview)
                async with isolated.connect() as db:
                    assert await db.scalar(sa.select(sa.func.count()).select_from(promotions)) == 0
                _, menu = await client.send(save, user=ADMIN)
                assert "PROMO-2026" in menu.text
                await client.send(save, user=ADMIN)
                _, preview = await client.send("vpn:admin:ps:PROMO-2026:1:0", user=ADMIN)
                await client.send(save_action(preview), user=ADMIN)
                _, stale = await client.send("vpn:admin:ps:PROMO-2026:1:0", user=ADMIN)
                assert "изменился" in stale.text
                async with isolated.connect() as db:
                    promo = (await db.execute(sa.select(promotions))).mappings().one()
                    assert promo["enabled"] is False and promo["revision"] == 2
                    assert promo["discount"] == 20 and promo["bonus_days"] == 3
                    assert promo["max_orders"] == 50

                _, menu = await client.send("vpn:admin:referrals:0", user=ADMIN)
                configure = menu.reply_markup.inline_keyboard[0][0].callback_data
                _, plans_menu = await client.send(configure, user=ADMIN)
                choose = plans_menu.reply_markup.inline_keyboard[0][0].callback_data
                await client.send(choose, user=ADMIN)
                await reply("7", 87)
                preview, = await reply("14", 88)
                assert "Бонус: 7 дн." in preview.text
                save = save_action(preview)
                await client.send(save, user=ADMIN)
                await client.send(save, user=ADMIN)
                async with isolated.connect() as db:
                    row = (await db.execute(sa.select(referral_rule))).mappings().one()
                    assert row["enabled"] and row["plan_id"] == plan.id
                    assert row["bonus_days"] == 7 and row["hold_days"] == 14
                _, preview = await client.send("vpn:admin:rf:1:0", user=ADMIN)
                await client.send(save_action(preview), user=ADMIN)
                async with isolated.connect() as db:
                    row = (await db.execute(sa.select(referral_rule))).mappings().one()
                    assert row["enabled"] is False and row["revision"] == 2
                    assert row["bonus_days"] == 7

                _, card = await client.send("vpn:admin:notices:reminder", user=ADMIN)
                await client.send(card.reply_markup.inline_keyboard[0][0].callback_data, user=ADMIN)
                invalid, = await reply("0", 89)
                assert "Неверное" in invalid.text
                await reply("48", 90)
                invalid, = await reply("До {bad}", 91)
                assert "Неверное" in invalid.text
                preview, = await reply("Продлите до {expiry}", 92)
                assert "48" in preview.text and "выключено" in preview.text
                _, card = await client.send(save_action(preview), user=ADMIN)
                toggle = card.reply_markup.inline_keyboard[1][0].callback_data
                _, preview = await client.send(toggle, user=ADMIN)
                await client.send(save_action(preview), user=ADMIN)
                async with isolated.connect() as db:
                    rule = (await db.execute(sa.select(rules))).mappings().one()
                    assert rule["enabled"] and rule["offset_hours"] == 48
                    assert rule["revision"] == 3 and rule["body"] == "Продлите до {expiry}"
                    assert await db.scalar(sa.select(sa.func.count()).select_from(drafts)) == 0
        finally:
            try:
                async with engine.begin() as db:
                    await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(scenario())


def test_guided_trial_content_and_support(database_url):
    async def scenario():
        engine = create_async_engine(database_url, hide_parameters=True)
        schema = f"guided_service_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        store = BotStore(isolated)
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(control_metadata.create_all)
                await db.run_sync(metadata.create_all)
                await db.run_sync(assignment_metadata.create_all)
                await db.execute(trial_rule.insert().values(id=1))
            plan = await store.create_plan(ADMIN, 71, PlanTerms("Тест", 30, 100))
            await store.set_plan_visibility(ADMIN, plan.id, plan.revision, True)
            await store.register(USER)
            service = Support(isolated)
            ticket_id = await service.open(USER, 72, "Настройка", "Нужна помощь")
            async with Bot("12345:synthetic") as bot:
                client = telegram(bot, store)

                async def reply(value, msg, **kwargs):
                    return await client.send(
                        value, user=ADMIN, message_id=msg, reply_to=client.prompt_id, **kwargs,
                    )

                def save_action(preview):
                    return preview.reply_markup.inline_keyboard[0][0].callback_data

                _, menu = await client.send("vpn:admin:trial", user=ADMIN)
                _, plan_menu = await client.send(save_action(menu), user=ADMIN)
                await client.send(save_action(plan_menu), user=ADMIN)
                invalid, = await reply("0", 81)
                assert "Неверное" in invalid.text
                preview, = await reply("7", 82)
                assert "7 дн." in preview.text
                save = save_action(preview)
                await client.send(save, user=ADMIN)
                await client.send(save, user=ADMIN)
                async with isolated.connect() as db:
                    row = (await db.execute(sa.select(trial_rule))).mappings().one()
                    assert row["enabled"] and row["duration_days"] == 7
                    assert row["plan_id"] == plan.id and row["revision"] == 2
                _, preview = await client.send("vpn:admin:tr:2:0", user=ADMIN)
                await client.send(save_action(preview), user=ADMIN)
                async with isolated.connect() as db:
                    row = (await db.execute(sa.select(trial_rule))).mappings().one()
                    assert not row["enabled"] and row["duration_days"] == 7

                _, card = await client.send("vpn:admin:content:welcome", user=ADMIN)
                await client.send(save_action(card), user=ADMIN)
                preview, = await reply("Новое приветствие", 83)
                save = save_action(preview)
                await client.send(save, user=ADMIN)
                await client.send(save, user=ADMIN)
                content = Content(isolated)
                assert (await content.read("welcome"))["welcome"]["value"] == "Новое приветствие"

                await client.send("vpn:admin:ce:welcome:1", user=ADMIN)
                preview, = await reply("Устаревший текст", 84)
                await content.set(ADMIN, "welcome", 1, "Свежий текст")
                _, stale = await client.send(save_action(preview), user=ADMIN)
                assert "устарел" in stale.text
                _, preview = await client.send("vpn:admin:cr:welcome:2", user=ADMIN)
                await client.send(save_action(preview), user=ADMIN)
                assert (await content.read("welcome"))["welcome"]["value"] is None

                await client.send("vpn:admin:ce:photo:0", user=ADMIN)
                photo, preview = await reply("", 85, photo={
                    "file_id": "test-photo-id", "file_unique_id": "test-unique",
                    "width": 100, "height": 100,
                })
                assert isinstance(photo, SendPhoto)
                assert photo.photo == "test-photo-id"
                assert "test-photo-id" not in preview.text
                await client.send(save_action(preview), user=ADMIN)
                assert (await content.read("photo"))["photo"]["value"] == "test-photo-id"

                _, card = await client.send(f"vpn:admin:ticket:{ticket_id}:0", user=ADMIN)
                answer = next(
                    r[0].callback_data for r in card.reply_markup.inline_keyboard
                    if r[0].text == "Ответить"
                )
                await client.send(answer, user=ADMIN)
                invalid, = await reply("vless://synthetic", 86)
                assert "Неверное" in invalid.text
                preview, = await reply("Откройте настройки клиента", 87)
                assert "Ответ в обращение" in preview.text
                save = save_action(preview)
                await client.send(save, user=ADMIN)
                await client.send(save, user=ADMIN)
                ticket, entries = await service.card(ticket_id, USER, 0, 10)
                assert ticket["revision"] == 2
                assert len(entries) == 2 and entries[0]["body"] == "Откройте настройки клиента"
                await client.send(f"vpn:admin:ta:{ticket_id:x}:2", user=ADMIN)
                preview, = await reply("Поздний ответ", 88)
                await service.close(USER, ticket_id, 2, admin=False)
                _, stale = await client.send(save_action(preview), user=ADMIN)
                assert "устарел" in stale.text
                async with isolated.connect() as db:
                    assert await db.scalar(sa.select(sa.func.count()).select_from(messages)) == 2
                    assert await db.scalar(sa.select(sa.func.count()).select_from(tickets)) == 1
                    count = await db.scalar(sa.select(sa.func.count()).select_from(content_items))
                    assert count == 2
        finally:
            try:
                async with engine.begin() as db:
                    await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(scenario())


def test_device_guides_and_router_content(database_url):
    async def scenario():
        engine = create_async_engine(database_url, hide_parameters=True)
        schema = f"device_guides_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        store = BotStore(isolated)
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(control_metadata.create_all)
                await db.run_sync(metadata.create_all)
                await db.run_sync(assignment_metadata.create_all)
            async with Bot("12345:synthetic") as bot:
                client = telegram(bot, store)

                def callbacks(message):
                    return [button.callback_data
                            for row in message.reply_markup.inline_keyboard for button in row]

                _, menu = await client.send("vpn:instructions")
                assert menu.text.startswith("Как подключить VPN\n\nВыберите устройство.")
                assert menu.entities[0].type == "bold"
                menu_rows = menu.reply_markup.inline_keyboard
                assert [len(row) for row in menu_rows] == [2, 2, 2, 1, 1, 2]
                assert menu_rows[4][0].callback_data == "vpn:subscription"
                assert menu_rows[4][0].style == "primary"
                for key in DEVICE_GUIDES:
                    assert "vpn:guide:" + key.removeprefix("guide_") in callbacks(menu)
                _, routers = await client.send("vpn:guide:router")
                for key in ROUTER_GUIDES:
                    assert "vpn:guide:" + key.removeprefix("guide_") in callbacks(routers)
                for key, (_, default) in GUIDES.items():
                    route = "vpn:guide:" + key.removeprefix("guide_")
                    _, guide = await client.send(route)
                    assert guide.text == default
                    assert guide.entities[0].type == "bold"
                    for action in ("vpn:subscription", "vpn:support", "vpn:instructions"):
                        assert action in callbacks(guide)
                    if key != "guide_router":
                        first = guide.reply_markup.inline_keyboard[0][0]
                        assert first.callback_data == "vpn:config" and first.style == "primary"
                    assert all(len(action.encode()) <= 64 for action in callbacks(guide))
                    assert len(default.encode("utf-16-le")) // 2 <= 3000
                    if key in ROUTER_GUIDES:
                        assert "vpn:guide:router" in callbacks(guide)
                assert len(ROUTER_GUIDES) == len(set(ROUTER_GUIDES)) == 17
                denied, = await client.send("vpn:admin:ce:guide_openwrt:0")
                assert denied.show_alert
                _, editor = await client.send("vpn:admin:content", user=ADMIN)
                for key in ROUTER_GUIDES:
                    assert f"vpn:admin:content:{key}" in callbacks(editor)
                for key in ("guide_tplink", "guide_mikrotik", "guide_gateway"):
                    _, item = await client.send(f"vpn:admin:content:{key}", user=ADMIN)
                    assert item.text.endswith(GUIDES[key][1])
                assert "vpn:admin:content:guide_openwrt" in callbacks(editor)
                _, card = await client.send("vpn:admin:content:guide_openwrt", user=ADMIN)
                assert card.text.endswith(GUIDES["guide_openwrt"][1])
                await client.send(callbacks(card)[0], user=ADMIN)
                preview, = await client.send(
                    "Обновлённая инструкция\nПроверьте модель.", user=ADMIN, message_id=81,
                    reply_to=client.prompt_id,
                )
                save = callbacks(preview)[0]
                await client.send(save, user=ADMIN)
                _, guide = await client.send("vpn:guide:openwrt")
                assert guide.text == "Обновлённая инструкция\nПроверьте модель."
                _, preview = await client.send("vpn:admin:cr:guide_openwrt:1", user=ADMIN)
                await client.send(callbacks(preview)[0], user=ADMIN)
                _, guide = await client.send("vpn:guide:openwrt")
                assert guide.text == GUIDES["guide_openwrt"][1]
        finally:
            try:
                async with engine.begin() as db:
                    await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(scenario())


def test_customer_ticket_wizard_and_expense(database_url):
    async def scenario():
        engine = create_async_engine(database_url, hide_parameters=True)
        schema = f"customer_expense_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        store = BotStore(isolated)
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(control_metadata.create_all)
                await db.run_sync(metadata.create_all)
                await db.run_sync(assignment_metadata.create_all)
            async with Bot("12345:synthetic") as bot:
                client = telegram(bot, store)

                async def reply(value, msg, user=USER):
                    return await client.send(
                        value, user=user, message_id=msg, reply_to=client.prompt_id,
                    )

                def button(message, label):
                    return next(
                        b.callback_data for row in message.reply_markup.inline_keyboard
                        for b in row if b.text == label
                    )

                _, support = await client.send("vpn:support")
                await client.send(button(support, "Создать обращение"))
                await reply("Подключение", 101)
                invalid, = await reply("vless://synthetic", 102)
                assert "Неверное" in invalid.text
                preview, = await reply("Не подключается", 103)
                save = button(preview, "Отправить")
                async with isolated.connect() as db:
                    assert await db.scalar(sa.select(sa.func.count()).select_from(tickets)) == 0
                denied, = await client.send(save.replace("ticket_dsave", "admin:dsave"))
                assert denied.show_alert
                _, denied = await client.send(save, user=SECOND_USER)
                assert "устарел" in denied.text
                _, card = await client.send(save)
                assert "Подключение" in card.text
                await client.send(save)
                async with isolated.connect() as db:
                    ticket = (await db.execute(sa.select(tickets))).mappings().one()
                    ticket_id = ticket["id"]
                answer = button(card, "Ответить")
                _, denied = await client.send(answer, user=SECOND_USER)
                assert "недоступно" in denied.text
                await client.send(answer)
                preview, = await reply("Проверил настройки", 104)
                save = button(preview, "Отправить")
                await client.send(save)
                await client.send(save)
                await client.send(f"vpn:ticket_reply:{ticket_id:x}:2")
                preview, = await reply("Поздний ответ", 105)
                await Support(isolated).close(USER, ticket_id, 2, admin=False)
                _, stale = await client.send(button(preview, "Отправить"))
                assert "устарел" in stale.text
                async with isolated.connect() as db:
                    assert await db.scalar(sa.select(sa.func.count()).select_from(messages)) == 2

                denied, = await client.send("vpn:admin:expense_new")
                assert denied.show_alert
                _, finance = await client.send("vpn:admin:finance:day", user=ADMIN)
                await client.send(button(finance, "Добавить расход"), user=ADMIN)
                await reply("-", 106, ADMIN)
                invalid, = await reply("0", 107, ADMIN)
                assert "Неверное" in invalid.text
                await reply("1250.50", 108, ADMIN)
                preview, = await reply("Аренда сервера", 109, ADMIN)
                save = button(preview, "Сохранить")
                async with isolated.connect() as db:
                    assert await db.scalar(sa.select(sa.func.count()).select_from(expenses)) == 0
                _, denied = await client.send(
                    save.replace("admin:dsave", "ticket_dsave"), user=ADMIN,
                )
                assert "устарел" in denied.text
                _, recorded = await client.send(save, user=ADMIN)
                assert "записан" in recorded.text
                await client.send(save, user=ADMIN)
                async with isolated.connect() as db:
                    expense = (await db.execute(sa.select(expenses))).mappings().one()
                    assert expense["amount_kopecks"] == 125050
                    assert expense["description"] == "Аренда сервера"
        finally:
            try:
                async with engine.begin() as db:
                    await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(scenario())


def test_operator_review_queue_is_private_read_only_and_paginated(database_url):
    async def scenario():
        engine = create_async_engine(database_url, hide_parameters=True)
        schema = f"operator_review_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        store = BotStore(isolated)
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(control_metadata.create_all)
                await db.run_sync(metadata.create_all)
                await db.run_sync(assignment_metadata.create_all)
            await store.register(USER)
            await store.register(SECOND_USER)
            plan = await store.create_plan(ADMIN, 91, PlanTerms("Example", 30, 100))
            order_id, other_id, grant_id = uuid4(), uuid4(), uuid4()
            async with isolated.begin() as db:
                await db.execute(orders.insert(), [
                    {"id": order_id, "user_id": USER, "plan_id": plan.id,
                     "plan_revision": 1, "plan_name": "Example", "duration_days": 30,
                     "amount_kopecks": 1000, "return_url": "https://private.invalid",
                     "status": "review"},
                    {"id": other_id, "user_id": SECOND_USER, "plan_id": plan.id,
                     "plan_revision": 1, "plan_name": "Example", "duration_days": 30,
                     "amount_kopecks": 1000, "return_url": "https://private.invalid",
                     "status": "paid"},
                ])
                await db.execute(outbox.insert().values(
                    order_id=other_id, review_reason="customer_access_epoch_changed",
                ))
                await db.execute(grants.insert().values(
                    id=grant_id, request_key=grant_id.hex, actor_id=ADMIN,
                    user_id=USER, access_revision=1, plan_id=plan.id, plan_revision=1,
                    plan_name="Example", duration_days=30, confirmed_at=sa.func.now(),
                    review_reason="customer_access_changed",
                ))
                await db.execute(trials.insert().values(
                    user_id=USER, plan_id=plan.id, plan_name="Example", duration_days=1,
                    access_revision=1, review_reason="trial_customer_access_changed",
                ))
                await db.execute(key_reissues.insert().values(
                    user_id=SECOND_USER, key_id=uuid4(), node_id=uuid4(),
                    node_revision=1, access_revision=1,
                    review_reason="target_credential_changed",
                ))
                await db.execute(orders.insert(), [
                    {"id": uuid4(), "user_id": USER, "plan_id": plan.id,
                     "plan_revision": 1, "plan_name": "Example", "duration_days": 30,
                     "amount_kopecks": 1000, "return_url": "https://private.invalid",
                     "status": "review"} for _ in range(5)
                ])
            async with Bot("12345:synthetic") as bot:
                client = telegram(bot, store)
                _, first = await client.send("vpn:admin:reviews:0", user=ADMIN)
                _, second = await client.send("vpn:admin:reviews:1", user=ADMIN)
                joined = first.text + second.text
                assert str(order_id) in joined and str(other_id) in joined
                assert str(grant_id) in joined
                assert "Пробный доступ" in joined and "Перевыпуск ключа" in joined
                assert "Заказ создан до отзыва доступа" in joined
                assert "private.invalid" not in joined
                assert joined.count("ID:") == 10
                callbacks = [b.callback_data for row in first.reply_markup.inline_keyboard
                             for b in row]
                assert "vpn:admin:reviews:1" in callbacks
                assert all(len(value.encode()) <= 64 for value in callbacks)
                denied, = await client.send("vpn:admin:reviews:0", user=SECOND_USER)
                assert denied.show_alert
                await client.send("vpn:admin:reviews:0", user=ADMIN)
                async with isolated.connect() as db:
                    assert await db.scalar(sa.select(sa.func.count()).select_from(orders)) == 7
                    status = await db.scalar(sa.select(orders.c.status).where(
                        orders.c.id == order_id,
                    ))
                    assert status == "review"
                    reason = await db.scalar(sa.select(outbox.c.review_reason).where(
                        outbox.c.order_id == other_id,
                    ))
                    assert reason == "customer_access_epoch_changed"
        finally:
            async with engine.begin() as db:
                await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            await engine.dispose()

    asyncio.run(scenario())


def test_operator_queue_snapshot_counts_only_unresolved_work(database_url):
    async def scenario():
        engine = create_async_engine(database_url, hide_parameters=True)
        schema = f"queues_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        store = BotStore(isolated)
        service = Operations(isolated)
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(control_metadata.create_all)
                await db.run_sync(metadata.create_all)
                await db.run_sync(assignment_metadata.create_all)
            empty = await service.queues()
            assert [row.kind for row in empty] == list(QUEUE_LABELS)
            assert all(row.waiting == row.due == row.prepared == 0 for row in empty)
            assert all(row.oldest_seconds is None for row in empty)
            await store.register(USER)
            await store.register(SECOND_USER)
            plan = await store.create_plan(ADMIN, 91, PlanTerms("Example", 30, 100))
            async with isolated.begin() as db:
                now = await db.scalar(sa.select(sa.func.now()))
                past, future = now - timedelta(minutes=10), now + timedelta(hours=1)
                order_ids = {}
                for key, status, refunded, due in (
                    ("pending", "pending", 0, past),
                    ("creating", "creating", 0, future),
                    ("review", "review", 0, past),
                    ("canceled", "canceled", 0, past),
                    ("paid", "paid", 0, past),
                    ("prepared", "paid", 0, future),
                    ("done", "paid", 0, past),
                    ("review_job", "paid", 0, past),
                    ("refund", "paid", 100, past),
                    ("refund_ack", "paid", 1000, past),
                ):
                    order_ids[key] = uuid4()
                    await db.execute(orders.insert().values(
                        id=order_ids[key], user_id=USER, plan_id=plan.id,
                        plan_revision=1, plan_name="Example", duration_days=30,
                        amount_kopecks=1000, return_url="https://private.invalid",
                        status=status, refunded_kopecks=refunded, next_check=due,
                        created_at=past, paid_at=past if status == "paid" else None,
                    ))
                for key, values in (
                    ("paid", {"next_attempt": past}),
                    ("prepared", {"next_attempt": future, "node_revision": 1,
                                  "target_expires_at": future}),
                    ("done", {"processed_at": past}),
                    ("review_job", {"review_reason": "payment_not_verified"}),
                    ("refund", {"next_attempt": past}),
                    ("refund_ack", {"refund_reconciled_at": past, "refund_node_id": uuid4(),
                                    "refund_node_revision": 2}),
                ):
                    await db.execute(outbox.insert().values(
                        order_id=order_ids[key], created_at=past, **values,
                    ))
                await db.execute(refund_observations.insert().values(
                    order_id=order_ids["refund"], total_kopecks=100,
                    observed_at=now - timedelta(minutes=2),
                ))
                for state in ("draft", "active", "canceled", "done", "review"):
                    await db.execute(grants.insert().values(
                        id=uuid4(), request_key=uuid4().hex, actor_id=ADMIN,
                        user_id=USER, access_revision=1, plan_id=plan.id, plan_revision=1,
                        plan_name="Example", duration_days=30, created_at=past,
                        confirmed_at=None if state in {"draft", "canceled"} else past,
                        canceled_at=past if state == "canceled" else None,
                        processed_at=past if state == "done" else None,
                        review_reason="customer_access_changed" if state == "review" else None,
                        next_attempt=future,
                    ))
                await db.execute(trials.insert().values(
                    user_id=USER, plan_id=plan.id, plan_name="Example", duration_days=1,
                    access_revision=1, created_at=past, next_attempt=past,
                ))
                await db.execute(key_reissues.insert().values(
                    user_id=SECOND_USER, key_id=uuid4(), node_id=uuid4(),
                    node_revision=1, access_revision=1, created_at=past, next_attempt=past,
                ))
                await db.execute(rules.insert().values(
                    kind="support_reply", offset_hours=0, body="Reply",
                ))
                for state in ("pending", "sending", "sent", "unknown"):
                    await db.execute(jobs.insert().values(
                        kind="support_reply", event_key=state, user_id=USER, plan_name="",
                        created_at=past, next_attempt=past, status=state,
                    ))
                for state in ("queued", "draft", "canceled", "complete"):
                    campaign_id = uuid4()
                    await db.execute(campaigns.insert().values(
                        id=campaign_id, request_key=uuid4().hex, actor_id=ADMIN,
                        segment="all", body="PRIVATE BODY", status=state,
                        created_at=past, confirmed_at=past,
                    ))
                    await db.execute(recipients.insert(), [
                        {"campaign_id": campaign_id, "user_id": USER,
                         "status": "pending", "next_attempt": future},
                        {"campaign_id": campaign_id, "user_id": SECOND_USER,
                         "status": "sending", "next_attempt": past},
                    ])
            rows = {row.kind: row for row in await service.queues()}
            assert {kind: (r.waiting, r.due, r.prepared) for kind, r in rows.items()} == {
                "payment": (2, 1, 0), "paid": (2, 1, 1), "refund": (1, 1, 0),
                "refund_ack": (1, 0, 1), "grant": (1, 0, 0), "trial": (1, 1, 0),
                "reissue": (1, 1, 1), "notice": (2, 1, 1), "broadcast": (2, 0, 1),
            }
            assert 119 <= rows["refund"].oldest_seconds <= 130
            assert 599 <= rows["paid"].oldest_seconds <= 610
            async with Bot("12345:synthetic") as bot:
                client = telegram(bot, store)
                denied, = await client.send("vpn:admin:queues", user=USER)
                assert denied.show_alert
                _, response = await client.send("vpn:admin:queues", user=ADMIN)
                assert "Оплаченная выдача: 2" in response.text
                assert "Обработка возврата: 1" in response.text
                assert "PRIVATE BODY" not in response.text
                assert "private.invalid" not in response.text
                await client.send("vpn:admin:queues", user=ADMIN)
            async with isolated.connect() as db:
                assert await db.scalar(sa.select(sa.func.count()).select_from(orders)) == 10
                assert await db.scalar(sa.select(sa.func.count()).select_from(outbox)) == 6
        finally:
            async with engine.begin() as db:
                await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            await engine.dispose()

    asyncio.run(scenario())


def test_lava_checkout_private_email_and_owned_manual_check():
    async def scenario():
        store = AsyncMock(spec=BotStore)
        store.list_plans.return_value = [Plan(
            id=6, name="Базовая", duration_days=30, price_stars=1,
            published=True, revision=2, price_kopecks=100_000,
        )]
        billing = Mock(spec=Billing)
        billing.test_mode = False
        lava = Mock(spec=LavaBilling)
        lava.saved_email.return_value = None
        lava.client = Mock()
        orders_by_id = {}

        def create(order_id, user, plan, revision, return_url, *,
                   admin_access, admin_only_required, lava_payment_method):
            assert not admin_access and not admin_only_required
            assert (plan, revision) == (6, 2)
            if (order_id in orders_by_id
                    and orders_by_id[order_id]["lava_payment_method"] != lava_payment_method):
                raise PaymentError("Payment method already selected")
            assert return_url == "https://t.me/synthetic_bot"
            return orders_by_id.setdefault(order_id, {
                "id": order_id, "user_id": user, "status": "creating",
                "plan_name": "Базовая", "amount_kopecks": 100_000,
                "checkout_url": None, "lava_payment_method": lava_payment_method,
            })

        def start(order_id, email, *, admin_access, admin_only_required):
            assert not admin_access and not admin_only_required
            assert email == "buyer@example.invalid"
            order = orders_by_id[order_id]
            order.update(status="pending", checkout_url="https://checkout.example.invalid")
            return order

        def check(order_id, user_id):
            order = orders_by_id[order_id]
            if order["user_id"] != user_id:
                raise PaymentError()
            return dict(order, status="paid")

        lava.create_order.side_effect = create
        lava.order.side_effect = orders_by_id.get
        lava.start_invoice.side_effect = start
        lava.manual_check.side_effect = check
        async with Bot("12345:synthetic") as bot:
            client = telegram(
                bot, store, live_billing=billing, payment_test=False, lava_billing=lava,
            )
            _, catalog = await client.send("vpn:catalog:0")
            buttons = {b.callback_data for row in catalog.reply_markup.inline_keyboard for b in row}
            assert "vpn:lava_pay:6:2" in buttons
            assert "vpn:live_pay:6:2" not in buttons
            denied, = await client.send("vpn:live_pay:6:2")
            assert denied.show_alert
            billing.create_order.assert_not_called()
            denied, = await client.send("vpn:lava_pay:6:2", chat_type="group", chat_id=-1)
            assert denied.show_alert
            lava.create_order.assert_not_called()
            _, chooser = await client.send("vpn:lava_pay:6:2", message_id=10)
            buttons = {b.callback_data for row in chooser.reply_markup.inline_keyboard for b in row}
            card, sbp = "vpn:lava_m:c:6:2:a", "vpn:lava_m:s:6:2:a"
            assert {card, sbp} <= buttons
            lava.create_order.assert_not_called()
            _, _, prompt = await client.send(sbp, message_id=11)
            assert isinstance(prompt.reply_markup, ForceReply)
            assert "СБП" in prompt.text
            order_id = next(iter(orders_by_id))
            assert lava.create_order.call_args.kwargs["lava_payment_method"] == "SBP"
            responses = await client.send(card, message_id=12)
            assert "способ оплаты уже выбран" in responses[-1].text
            assert lava.create_order.call_args.args[0] == order_id
            assert len(orders_by_id) == 1
            await client.send(
                "buyer@example.invalid", user=SECOND_USER,
                reply_to=client.prompt_id, reply_text=prompt.text,
            )
            lava.start_invoice.assert_not_called()
            response, = await client.send(
                "buyer@example.invalid", reply_to=client.prompt_id, reply_text=prompt.text,
            )
            assert "15 секунд" in response.text
            assert response.reply_markup.inline_keyboard[0][0].url == (
                "https://checkout.example.invalid"
            )
            await client.send(f"vpn:lava_check:{order_id.hex}", user=SECOND_USER)
            responses = await client.send(f"vpn:lava_check:{order_id.hex}")
            assert "подтвердила оплату" in responses[-1].text
            assert lava.manual_check.call_args.args == (order_id, USER)

    asyncio.run(scenario())


def test_saved_lava_email_reuses_owned_order_and_allows_edit():
    async def scenario():
        store = AsyncMock(spec=BotStore)
        lava = Mock(spec=LavaBilling)
        lava.client = Mock()
        lava.saved_email.return_value = "buyer@example.invalid"
        order_id = uuid4()
        draft = {"id": order_id, "user_id": ADMIN, "status": "creating",
                 "plan_name": "Контрольная", "amount_kopecks": 10000}
        invoice = dict(draft, status="pending", checkout_url="https://checkout.example.invalid")
        lava.create_order.return_value = draft
        lava.order.return_value = draft
        lava.start_invoice.return_value = invoice
        async with Bot("12345:synthetic") as bot:
            client = telegram(bot, store, payment_test=False, lava_billing=lava,
                              lava_admin_only=True)
            _, chooser = await client.send("vpn:lava_pay:6:2", user=ADMIN)
            assert chooser.reply_markup
            _, _, prompt = await client.send("vpn:lava_m:c:6:2:1", user=ADMIN)
            assert lava.create_order.call_args.kwargs["lava_payment_method"] == "CARD"
            assert "buyer@example.invalid" not in prompt.text
            assert "b***@example.invalid" in prompt.text
            assert lava.start_invoice.call_count == 0
            created_id = lava.create_order.call_args.args[0]
            use = f"vpn:lava_email_use:{created_id.hex}"
            edit = f"vpn:lava_email_edit:{created_id.hex}"
            assert use in {
                b.callback_data for row in prompt.reply_markup.inline_keyboard for b in row
            }
            draft["id"] = invoice["id"] = created_id
            denied, = await client.send(use, user=USER)
            assert denied.show_alert
            lava.start_invoice.assert_not_called()
            _, edit_prompt = await client.send(edit, user=ADMIN)
            assert isinstance(edit_prompt.reply_markup, ForceReply)
            _, response = await client.send(use, user=ADMIN)
            assert "15 секунд" in response.text
            lava.start_invoice.assert_called_once_with(
                created_id, "buyer@example.invalid", admin_access=True, admin_only_required=True,
            )

    asyncio.run(scenario())


def test_lava_accepts_plain_email_only_for_an_unambiguous_owned_bot_order():
    async def scenario():
        store = AsyncMock(spec=BotStore)
        lava = Mock(spec=LavaBilling)
        lava.saved_email.return_value = None
        lava.client = Mock()
        order_id, other_id = uuid4(), uuid4()
        draft = {"id": order_id, "status": "creating", "attempted": False}
        order = {
            "id": order_id, "user_id": ADMIN, "status": "pending", "plan_name": "Контрольная",
            "amount_kopecks": 10000, "checkout_url": "https://checkout.example.invalid/",
        }
        lava.order.return_value = order
        lava.start_invoice.return_value = order
        async with Bot("12345:synthetic") as bot:
            client = telegram(bot, store, payment_test=False, lava_billing=lava,
                              lava_admin_only=True)
            lava.recent_bot_email_orders.return_value = [draft]
            assert not await client.send("buyer@example.invalid", plain_text=True)
            assert not await client.send("buyer@example.invalid", plain_text=True, user=ADMIN,
                                         chat_type="group", chat_id=-1)
            lava.recent_bot_email_orders.assert_not_called()
            assert not await client.send("not an email", plain_text=True, user=ADMIN)
            lava.recent_bot_email_orders.assert_not_called()
            lava.recent_bot_email_orders.return_value = []
            get_me, = await client.send("buyer@example.invalid", plain_text=True, user=ADMIN)
            assert isinstance(get_me, GetMe)
            lava.start_invoice.assert_not_called()
            lava.recent_bot_email_orders.return_value = [
                draft, {"id": other_id, "status": "creating", "attempted": False},
            ]
            _, response = await client.send("buyer@example.invalid", plain_text=True, user=ADMIN)
            assert "несколько заказов" in response.text
            lava.start_invoice.assert_not_called()
            lava.recent_bot_email_orders.return_value = [draft]
            _, response = await client.send("buyer@example.invalid", plain_text=True, user=ADMIN)
            assert "15 секунд" in response.text
            assert response.reply_markup.inline_keyboard[0][0].url == order["checkout_url"]
            lava.recent_bot_email_orders.assert_called_with(
                ADMIN, "https://t.me/synthetic_bot", admin_access=True, admin_only_required=True,
            )
            lava.start_invoice.assert_called_once_with(
                order_id, "buyer@example.invalid", admin_access=True, admin_only_required=True,
            )
            lava.recent_bot_email_orders.return_value = [
                {"id": order_id, "status": "pending", "attempted": True},
            ]
            await client.send("buyer@example.invalid", plain_text=True, user=ADMIN)
            assert lava.start_invoice.call_count == 1

    asyncio.run(scenario())


def test_admin_payment_tariff_card_requires_admin_and_live_lava():
    async def scenario():
        store = AsyncMock(spec=BotStore)
        plan = Plan("Контрольная оплата", 1, 1, True, 6, 2, 10000, True)
        store.plan.return_value = plan
        lava = Mock(spec=LavaBilling)
        lava.saved_email.return_value = None

        def create(_id, _user, _plan, _revision, _url, *, admin_access,
                   admin_only_required, lava_payment_method):
            assert lava_payment_method == "SBP"
            assert admin_only_required
            if not admin_access:
                raise PaymentError("Tariff unavailable")
            return {"status": "creating", "plan_name": plan.name,
                    "amount_kopecks": plan.price_kopecks}

        lava.create_order.side_effect = create
        async with Bot("12345:synthetic") as bot:
            public_plan = Plan("Базовая", 30, 1, True, 7, 2, 100000)

            async def list_plans(*args, include_admin_only=False, **kwargs):
                return [public_plan, plan] if include_admin_only else [public_plan]

            store.list_plans.side_effect = list_plans
            client = telegram(bot, store, payment_test=False, lava_billing=lava,
                              lava_admin_only=True)
            _, public_catalog = await client.send("vpn:catalog:0")
            assert "Контрольная оплата" not in public_catalog.text
            public_button = public_catalog.reply_markup.inline_keyboard[0][0]
            assert public_button.callback_data == "vpn:lava_pay:7:2"
            unavailable, = await client.send(public_button.callback_data)
            assert unavailable.show_alert and "временно недоступна" in unavailable.text
            lava.create_order.assert_not_called()
            _, admin_catalog = await client.send("vpn:catalog:0", user=ADMIN)
            assert "Контрольная оплата" in admin_catalog.text
            assert "vpn:lava_pay:6:2" in {
                b.callback_data for row in admin_catalog.reply_markup.inline_keyboard for b in row
            }
            denied, = await client.send("vpn:admin:plan:6", user=USER)
            assert denied.show_alert
            _, card = await client.send("vpn:admin:plan:6", user=ADMIN)
            buttons = {b.callback_data for row in card.reply_markup.inline_keyboard for b in row}
            assert "vpn:lava_pay:6:2" in buttons
            denied, = await client.send("vpn:lava_pay:6:2", user=USER)
            assert denied.show_alert
            lava.create_order.assert_not_called()
            _, chooser = await client.send("vpn:lava_pay:6:2", user=ADMIN)
            assert chooser.reply_markup
            denied, = await client.send("vpn:lava_m:s:6:2:1", user=USER)
            assert denied.show_alert
            lava.create_order.assert_not_called()
            responses = await client.send("vpn:lava_m:s:6:2:1", user=ADMIN)
            assert isinstance(responses[-1].reply_markup, ForceReply)
            assert lava.create_order.call_args.kwargs["admin_access"] is True
            client = telegram(bot, store, payment_test=False)
            _, disabled_card = await client.send("vpn:admin:plan:6", user=ADMIN)
            assert "vpn:lava_pay:6:2" in {
                b.callback_data for row in disabled_card.reply_markup.inline_keyboard for b in row
            }
            alert, = await client.send("vpn:lava_pay:6:2", user=ADMIN)
            assert alert.show_alert and "временно недоступна" in alert.text

    asyncio.run(scenario())


def test_monthly_bot_requires_explicit_selection_and_owned_cancellation():
    async def scenario():
        store = AsyncMock(spec=BotStore)
        lava = Mock(spec=LavaBilling)
        lava.monthly_enabled = True
        lava.monthly_option.return_value = Mock(amount_kopecks=100000)
        lava.saved_email.return_value = None
        order_id, offer_id = uuid4(), uuid4()
        draft = {"id": order_id, "user_id": USER, "status": "creating",
                 "plan_name": "Базовая", "amount_kopecks": 100000,
                 "lava_monthly_offer_id": offer_id, "lava_payment_method": "CARD"}
        lava.create_monthly_order.return_value = draft
        contract = {
            "order_id": order_id, "last_status": "ACTIVE", "closed_at": None,
            "cancel_requested_at": None, "order_status": "paid",
            "plan_name": "Базовая", "amount_kopecks": 100000,
        }
        lava.monthly_status.side_effect = (
            lambda user, *args: contract if user == USER else None
        )
        lava.cancel_monthly.return_value = dict(contract, closed_at=datetime.now(timezone.utc))
        async with Bot("12345:synthetic") as bot:
            client = telegram(bot, store, payment_test=False, lava_billing=lava)
            _, chooser = await client.send("vpn:lava_pay:6:2", message_id=10)
            buttons = {b.callback_data for row in chooser.reply_markup.inline_keyboard for b in row}
            assert {"vpn:lava_m:c:6:2:a", "vpn:lava_m:s:6:2:a", "vpn:lava_m:r:6:2:a"} <= buttons
            _, consent = await client.send("vpn:lava_m:r:6:2:a")
            assert "каждый месяц" in consent.text
            assert "Согласен" in consent.reply_markup.inline_keyboard[0][0].text
            lava.create_monthly_order.assert_not_called()
            lava.start_invoice.assert_not_called()
            _, _, prompt = await client.send("vpn:lava_m:a:6:2:a")
            assert "Автопродление" in prompt.text
            lava.create_monthly_order.assert_called_once()
            lava.start_invoice.assert_not_called()
            denied, = await client.send(f"vpn:lava_cancel:{order_id.hex}", user=SECOND_USER)
            assert denied.show_alert
            lava.cancel_monthly.assert_not_called()
            _, confirm = await client.send(f"vpn:lava_cancel:{order_id.hex}")
            assert "Оплаченный" in confirm.text
            lava.cancel_monthly.assert_not_called()
            _, response = await client.send(f"vpn:lava_cancel_do:{order_id.hex}")
            assert "Автопродление отключено" in response.text
            lava.cancel_monthly.assert_called_once_with(order_id, USER)

    asyncio.run(scenario())
