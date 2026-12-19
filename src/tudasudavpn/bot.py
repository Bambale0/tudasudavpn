import asyncio
import logging
import os
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta, timezone
from io import BytesIO
from uuid import NAMESPACE_URL, UUID, uuid5

import qrcode
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    CopyTextButton,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    MessageEntity,
)
from cryptography.fernet import Fernet
from dotenv import load_dotenv
from qrcode.image.pure import PyPNGImage
from sqlalchemy.ext.asyncio import create_async_engine

from tudasudavpn.admin_dashboard import dashboard, display_rub
from tudasudavpn.admin_drafts import AdminDrafts, DraftConflict
from tudasudavpn.bot_store import BotStore, Plan, PlanConflict, PlanTerms
from tudasudavpn.broadcasts import SEGMENTS, BroadcastConflict, Broadcasts
from tudasudavpn.config import Settings, branded_vless_uri, can_admin, decrypt_vless_config
from tudasudavpn.content import (
    FAQ,
    INSTRUCTIONS,
    PROFILE_TITLE,
    WELCOME,
    Content,
    ContentConflict,
    validate_content,
    value_or,
)
from tudasudavpn.content import LABELS as CONTENT_LABELS
from tudasudavpn.customer_admin import AccessConflict, CustomerAdmin
from tudasudavpn.device_guides import DEVICE_GUIDE_ROWS, GUIDE_ROUTE_PATTERN, GUIDES, ROUTER_GUIDES
from tudasudavpn.finance import PERIOD_LABELS, Finance, signed_rub
from tudasudavpn.key_message import key_message
from tudasudavpn.lava_billing import LavaBilling
from tudasudavpn.lava_diagnostics import event as lava_payment_event
from tudasudavpn.manual_grants import GrantConflict, ManualGrants
from tudasudavpn.node_admin import NodeAdmin, NodeConflict, metrics_text
from tudasudavpn.notices import LABELS, MAX_OFFSET_HOURS, NoticeConflict, Notices, validate_notice
from tudasudavpn.operations import KINDS as REVIEW_KINDS
from tudasudavpn.operations import REASONS as REVIEW_REASONS
from tudasudavpn.operations import Operations, queue_text
from tudasudavpn.payment_registry import lava_from_env
from tudasudavpn.payments import (
    Billing,
    OrderConflict,
    PaymentError,
    billing_from_env,
    new_order_provider,
    payment_test_mode,
    pending_fulfillment,
    rub_text,
)
from tudasudavpn.promotions import PromoTerms, Promotions, normalize_code
from tudasudavpn.referrals import ReferralConflict, Referrals, parse_referral
from tudasudavpn.reissues import ReissueConflict, Reissues
from tudasudavpn.subscription_links import LinkConflict, SubscriptionLinks
from tudasudavpn.support import Support, TicketConflict, ticket_text
from tudasudavpn.trials import TrialConflict, Trials

PAGE_SIZE = 8


def keyboard_rows(
    *rows: tuple[tuple[str, str], ...],
    primary: str | None = None, danger: str | None = None, success: bool = False,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=label, callback_data=f"vpn:{action}",
            style=("danger" if action == danger else "primary" if action == primary
                   else "success" if success else None),
        ) for label, action in row]
        for row in rows
    ])


def keyboard(
    *buttons: tuple[str, str], primary: str | None = None, danger: str | None = None,
) -> InlineKeyboardMarkup:
    rows = []
    for label, action in buttons:
        button = label, action
        if (
            label in {"Далее", "Дальше", "Следующая страница"}
            and rows and rows[-1][0][0] in {"Назад", "Предыдущая страница"}
            and rows[-1][0][1].rsplit(":", 1)[0] == action.rsplit(":", 1)[0]
        ):
            previous = rows.pop()[0]
            rows.append((previous, button))
        else:
            rows.append((button,))
    return keyboard_rows(*rows, primary=primary, danger=danger)


def paired_rows(*buttons: tuple[str, str]) -> list[tuple[tuple[str, str], ...]]:
    rows = []
    for index in range(0, len(buttons), 2):
        pair = buttons[index:index + 2]
        if any(len(label) > 22 for label, _ in pair):
            rows.extend((button,) for button in pair)
        else:
            rows.append(pair)
    return rows


def guide_button(key: str) -> tuple[str, str]:
    label = {
        "guide_tv": "📺 Android TV",
        "guide_router": "📡 Роутеры и другие ТВ",
        "guide_other_router": "Другие модели и Smart TV",
    }.get(key, GUIDES[key][0])
    return label, "guide:" + key.removeprefix("guide_")


def menu_heading(text: str) -> list[MessageEntity] | None:
    heading, separator, _ = text.partition("\n")
    if not separator or not heading.strip():
        return None
    return [MessageEntity(type="bold", offset=0, length=len(heading.encode("utf-16-le")) // 2)]


async def answer_menu(message: Message, text: str, markup: InlineKeyboardMarkup) -> None:
    await message.answer(
        text, entities=menu_heading(text), reply_markup=markup, parse_mode=None,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


HOME = ("Главное меню", "home")
ADMIN_HOME = ("Админ-меню", "admin")
USER_BUTTONS = (
    ("Тарифы", "catalog:0"),
    ("Моя подписка", "subscription"),
    ("Как подключиться", "instructions"),
    ("Поддержка", "support"),
    ("Новости", "news"),
)
ADMIN_MENU = keyboard_rows(
    (("👥 Клиенты", "admin:users:0"), ("🔑 Управление ключами", "admin:keys")),
    (("💰 Финансы", "admin:finance:day"), ("📊 Статистика", "admin:overview")),
    (("💎 Тарифы", "admin:catalog:0"), ("🖥 Серверы", "admin:nodes:0")),
    (("🎁 Промокоды", "admin:promos"), ("📣 Рассылка", "admin:broadcasts")),
    (("💬 Поддержка", "admin:tickets:0"), ("🔔 Уведомления", "admin:notices")),
    (("🧑‍💻 Мастера", "admin:masters"), ("⚙️ Настройки", "admin:settings")),
    (("На проверке", "admin:reviews:0"), ("Очереди", "admin:queues")),
    (("🔄 Обновить", "admin"), HOME),
    success=True,
)


def is_private(message: Message, user_id: int) -> bool:
    return message.chat.type == "private" and message.chat.id == user_id


def positive_id(raw: str) -> int:
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 19:
        raise ValueError
    value = int(raw)
    if not 1 <= value <= 2**63 - 1:
        raise ValueError
    return value


def parse_rub(raw: str) -> int:
    whole, sep, fraction = raw.partition(".")
    if (not whole.isascii() or not whole.isdecimal() or len(whole) > 16
            or (sep and (not fraction.isascii() or not fraction.isdecimal()
                         or len(fraction) > 2))):
        raise ValueError
    return positive_id(str(int(whole) * 100 + int(fraction.ljust(2, "0") or "0")))


def promo_expiry(raw: str):
    if raw == "-":
        return None
    day = date.fromisoformat(raw)
    if day.isoformat() != raw:
        raise ValueError
    return datetime.combine(day + timedelta(days=1), time(), timezone.utc)


def promo_terms(data: dict) -> PromoTerms:
    return PromoTerms(
        data["promo_kind"], data["discount"], data["bonus_days"],
        data["max_orders"], promo_expiry(data["promo_end"]),
    )


def parse_terms(raw: str) -> PlanTerms:
    name, days, stars = (part.strip() for part in raw.split("|"))
    return PlanTerms(name, positive_id(days), positive_id(stars))


def qr_png(config: bytes) -> bytes:
    image = qrcode.make(config, image_factory=PyPNGImage)
    with BytesIO() as data:
        image.save(data)
        return data.getvalue()


def build_router(
    settings: Settings, store: BotStore, cipher: Fernet | None = None,
    control_cipher: Fernet | None = None,
    node_freshness: int = 120,
    subscription_links: SubscriptionLinks | None = None,
    *,
    test_billing: Billing | None = None,
    payment_test: bool = True,
    live_billing: Billing | None = None,
    lava_billing: LavaBilling | None = None,
    lava_admin_only: bool = False,
    lava_checkout_enabled: bool = True,
) -> Router:
    router = Router()
    payment_billing = (test_billing if payment_test else live_billing) if (
        lava_billing is None
    ) else None
    if not payment_test and live_billing is not None and live_billing.test_mode is not False:
        raise ValueError("Live checkout requires live billing")
    if payment_test and lava_billing is not None:
        raise ValueError("Lava checkout requires live mode")
    payment_action = "test_pay" if payment_test else "live_pay"
    def customer_admin() -> CustomerAdmin:
        return CustomerAdmin(store.engine, control_cipher)

    async def show_home(message: Message, user_id: int) -> None:
        await store.register(user_id)
        content = await Content(store.engine).read(
            *(key for key in CONTENT_LABELS if key not in GUIDES),
        )
        rule = await Trials(store.engine).rule()
        buttons = [
            (value_or(content, f'{action.split(":", 1)[0]}_button', label), action)
            for label, action in USER_BUTTONS
        ]
        if rule is not None and rule["enabled"]:
            buttons.append(("Пробный доступ", "trial"))
        referral_rule = await Referrals(store.engine, test_mode=payment_test).rule()
        if referral_rule and referral_rule["enabled"] and user_id not in settings.admin_ids:
            buttons.append(("Пригласить друга", "referral"))
        if value_or(content, "faq") or "faq" not in content:
            buttons.append((value_or(content, "faq_button", "Частые вопросы"), "faq"))
        text = value_or(content, "welcome", WELCOME)
        markup = keyboard_rows((buttons[0],), *paired_rows(*buttons[1:]), primary="catalog:0")
        if photo := value_or(content, "photo"):
            try:
                await message.answer_photo(
                    photo, caption=text, caption_entities=menu_heading(text),
                    reply_markup=markup, parse_mode=None,
                )
                return
            except TelegramBadRequest:
                # Bot-specific file IDs can become unavailable if the bot changes.
                pass
        await answer_menu(message, text, markup)

    @router.message(CommandStart())
    async def start(message: Message) -> None:
        actor = message.from_user
        if actor is not None and is_private(message, actor.id):
            args = (message.text or "").split(maxsplit=1)
            code = parse_referral(args[1]) if len(args) == 2 else None
            if code:
                await Referrals(store.engine, test_mode=payment_test).register(
                    actor.id, code, settings.admin_ids,
                )
            await show_home(message, actor.id)

    async def show_admin(message: Message, first_name: str) -> None:
        stats = await dashboard(
            store.engine, test_mode=payment_test, freshness=node_freshness,
        )
        name = " ".join(first_name.split())[:64] or "администратор"
        await answer_menu(
            message,
            "⚙️ Панель администратора\n\n"
            f"Добро пожаловать, {name}!\n\n"
            f"👥 Всего клиентов: {stats.users}\n"
            f"🟢 Активных подписок: {stats.active}\n"
            f"🔴 Истекших подписок: {stats.expired}\n"
            f"💰 Выручка за сегодня: {display_rub(stats.today_gross)} ₽\n"
            f"💳 Выручка за месяц: {display_rub(stats.month_gross)} ₽\n"
            f"🖥 Серверы: {stats.healthy_nodes} из {stats.total_nodes} на связи\n\n"
            "Выручка до возвратов · UTC",
            ADMIN_MENU,
        )

    @router.message(Command("admin"))
    async def admin(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        if not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        await show_admin(message, actor.first_name)

    async def show_referrals(message: Message, offset: int = 0):
        service = Referrals(store.engine, test_mode=payment_test)
        rule = await service.rule()
        revision = rule["revision"] if rule else 0
        invited, approved, delivered, refunded = await service.stats(None)
        state = "включена" if rule and rule["enabled"] else "выключена"
        lines = [
            f"Партнёрская программа: {state}",
            f"Приглашено: {invited} · одобрено: {approved} · выдано: {delivered}",
            f"Возврат по бонусному заказу: {refunded} (ручная проверка)",
            "Откройте настройки, чтобы выбрать условия для новых приглашений. "
            "Заявки на бонус можно проверить и подтвердить в этом разделе.",
        ]
        if rule and rule["enabled"]:
            lines.append(
                f"Бонус: {rule['bonus_days']} дн. · ожидание: {rule['hold_days']} дн."
            )
        rows = await service.candidates(offset, PAGE_SIZE + 1)
        buttons = [("Настроить программу", f"admin:rf:{revision:x}:1")]
        if rule and rule["enabled"]:
            buttons.append(("Выключить программу", f"admin:rf:{revision:x}:0"))
        for row in rows[:PAGE_SIZE]:
            invitee, order = row["invitee_id"], row["order_id"].hex
            buttons.append((
                f"{invitee} → {row['inviter_id']} · +{row['bonus_days']} дн.",
                f"admin:refp:{invitee}:{order}",
            ))
        if offset:
            buttons.append(("Назад", f"admin:referrals:{max(0, offset - PAGE_SIZE)}"))
        if len(rows) > PAGE_SIZE:
            buttons.append(("Далее", f"admin:referrals:{offset + PAGE_SIZE}"))
        buttons.append(ADMIN_HOME)
        await answer_menu(message, "\n".join(lines), keyboard(
            *buttons, primary=f"admin:rf:{revision:x}:1",
        ))

    @router.message(Command("ref_config"))
    async def configure_referrals(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        if not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        try:
            _, revision, state, *terms = (message.text or "").split()
            version = 0 if revision == "0" else positive_id(revision)
            if state == "on" and len(terms) == 3:
                plan, days = map(positive_id, terms[:2])
                hold = 0 if terms[2] == "0" else positive_id(terms[2])
                await Referrals(store.engine, test_mode=payment_test).configure(
                    actor.id, version, True, plan, days, hold,
                )
            elif state == "off" and not terms:
                await Referrals(store.engine, test_mode=payment_test).configure(
                    actor.id, version, False,
                )
            else:
                raise ValueError
        except (ValueError, ReferralConflict):
            await message.answer("Настройки не сохранены. Откройте актуальную карточку.")
            return
        await show_referrals(message)

    async def show_promos(message: Message, page: int = 0):
        recent = await Promotions(store.engine).recent(page * PAGE_SIZE, PAGE_SIZE + 1)
        buttons = [("➕ Создать промокод", "admin:promo_new")]
        lines = ["Промокоды\n", "Добавьте скидку или бонусные дни и задайте лимит применений."]
        for promo in recent[:PAGE_SIZE]:
            code, revision = promo["code"], promo["revision"]
            state = "включён" if promo["enabled"] else "выключен"
            if promo["kind"] == "percent":
                discount = f'{promo["discount"]}%'
            elif promo["kind"] == "fixed":
                discount = f'{signed_rub(promo["discount"])} ₽'
            else:
                discount = "нет скидки"
            lines.append(
                f'{code} · {state} · {discount} · +{promo["bonus_days"]} дн. '
                f'· лимит {promo["max_orders"]}',
            )
            target = 0 if promo["enabled"] else 1
            buttons.append((
                f"{'Выключить' if promo['enabled'] else 'Включить'} {code}",
                f"admin:ps:{code}:{revision:x}:{target}",
            ))
        if page:
            buttons.append(("Назад", f"admin:promos:{page - 1}"))
        if len(recent) > PAGE_SIZE:
            buttons.append(("Далее", f"admin:promos:{page + 1}"))
        buttons.append(ADMIN_HOME)
        await answer_menu(message, "\n".join(lines), keyboard(*buttons, primary="admin:promo_new"))

    async def show_notice(message: Message, kind: str):
        row = next((item for item in await Notices(store.engine).list_rules()
                    if item["kind"] == kind), None)
        if row is None:
            await message.answer("Настройка недоступна.", reply_markup=ADMIN_MENU)
            return
        state = "включено" if row["enabled"] else "выключено"
        template = "{plan}" if kind == "payment" else "{plan}, {expiry}"
        if kind == "support_reply":
            template = "нет (содержание обращения не включается)"
        revision = row["revision"]
        target = 0 if row["enabled"] else 1
        await answer_menu(
            message,
            f'{LABELS[kind]} · {state}\n\n{row["body"]}\n\n'
            f'Часы: {row["offset_hours"]}\nПеременные: {template}',
            keyboard_rows(
                (("Изменить текст и время", f"admin:nt:{kind}:{revision:x}"),),
                (("Выключить" if row["enabled"] else "Включить",
                  f"admin:ns:{kind}:{revision:x}:{target}"),),
                (("Уведомления", "admin:notices"), ADMIN_HOME),
                primary=f"admin:nt:{kind}:{revision:x}",
            ),
        )

    def broadcasts() -> Broadcasts:
        return Broadcasts(store.engine)

    @router.message(Command("promo_add", "promo_state"))
    async def edit_promo(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        if not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        tokens = (message.text or "").split()
        command = tokens[0].split("@", 1)[0]
        service = Promotions(store.engine)
        try:
            if command == "/promo_state":
                _, code, revision, state = tokens
                if state not in {"on", "off"}:
                    raise ValueError
                await service.set_enabled(actor.id, code, positive_id(revision), state == "on")
            else:
                _, code, amount, raw_bonus, limit, raw_date = tokens
                if amount == "-":
                    kind, discount = "bonus", 0
                elif amount.endswith("%"):
                    kind, discount = "percent", positive_id(amount[:-1])
                else:
                    kind, discount = "fixed", parse_rub(amount)
                bonus = 0 if raw_bonus == "0" else positive_id(raw_bonus)
                ends_at = None if raw_date == "-" else datetime.combine(
                    date.fromisoformat(raw_date) + timedelta(days=1), time(), timezone.utc,
                )
                await service.add(actor.id, code, PromoTerms(
                    kind, discount, bonus, positive_id(limit), ends_at,
                ))
        except (OverflowError, ValueError):
            await message.answer(
                "Проверьте код, условия акции или её текущую версию.",
                reply_markup=keyboard(("Промокоды", "admin:promos")),
            )
            return
        await message.answer("Настройки промокода сохранены.",
                             reply_markup=keyboard(("Промокоды", "admin:promos")))

    @router.message(Command("content_edit", "content_reset", "content_photo"))
    async def edit_content(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        if not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        raw = message.text or message.caption or ""
        command = raw.split(maxsplit=1)[0].split("@", 1)[0]
        try:
            if command == "/content_photo":
                _, version = raw.split()
                if not message.photo:
                    raise ValueError
                key, value = "photo", message.photo[-1].file_id
            elif command == "/content_reset":
                _, key, version = raw.split()
                value = None
            else:
                header, value = raw.split("|", 1)
                _, key, version = header.split()
            await Content(store.engine).set(
                actor.id, key, 0 if version == "0" else positive_id(version), value,
                photo=command == "/content_photo",
            )
        except (ContentConflict, ValueError):
            await message.answer("Изменение не сохранено. Проверьте текст и версию карточки.")
            return
        await message.answer("Содержимое обновлено.", reply_markup=keyboard(
            ("Редактор бота", "admin:content"), ADMIN_HOME,
        ))

    async def show_content(message: Message, key: str):
        if key not in CONTENT_LABELS:
            await message.answer("Элемент редактора недоступен.")
            return
        rows = await Content(store.engine).read(key)
        revision = (rows.get(key) or {}).get("revision", 0)
        if key == "photo":
            current = "Фото задано." if value_or(rows, key) else "Фото пока не задано."
        elif key == "faq" and key in rows and not value_or(rows, key):
            current = "Раздел скрыт из меню. Добавьте текст, чтобы снова показать его."
        else:
            defaults = {
                "welcome": WELCOME, "instructions": INSTRUCTIONS, "faq": FAQ,
                "profile_title": PROFILE_TITLE,
                "faq_button": "Частые вопросы",
                **{f'{action.split(":", 1)[0]}_button': label for label, action in USER_BUTTONS},
                **{guide_key: text for guide_key, (_, text) in GUIDES.items()},
            }
            fallback = defaults[key]
            current = value_or(rows, key, fallback)
        await answer_menu(
            message,
            f"{CONTENT_LABELS[key]}\n\n{current}",
            keyboard_rows(
                (("Изменить", f"admin:ce:{key}:{revision:x}"),
                 ("Сбросить", f"admin:cr:{key}:{revision:x}")),
                (("Редактор бота", "admin:content"), ADMIN_HOME),
                primary=f"admin:ce:{key}:{revision:x}",
            ),
        )

    async def show_trial_settings(message: Message):
        rule = await Trials(store.engine).rule()
        if rule is None:
            await message.answer("Настройки пробного доступа недоступны.", reply_markup=ADMIN_MENU)
            return
        revision = rule["revision"]
        state = "включён" if rule["enabled"] else "выключен"
        buttons = [("Настроить пробный доступ", f"admin:tr:{revision:x}:1")]
        if rule["enabled"]:
            buttons.append(("Выключить", f"admin:tr:{revision:x}:0"))
        buttons.append(ADMIN_HOME)
        days = rule["duration_days"]
        await answer_menu(
            message,
            f"Пробный доступ {state}.\nСрок: {days if days is not None else 'не задан'}\n\n"
            "Откройте настройки, чтобы выбрать тариф и число дней для новых заявок.",
            keyboard(*buttons, primary=f"admin:tr:{revision:x}:1"),
        )

    async def show_tickets(message: Message, user_id: int, offset: int, *, admin: bool) -> None:
        rows = await Support(store.engine).list_tickets(
            None if admin else user_id, offset, PAGE_SIZE + 1,
        )
        prefix = "admin:" if admin else ""
        buttons = [(f'#{row["id"]} {row["title"][:32]}', f'{prefix}ticket:{row["id"]}:0')
                   for row in rows[:PAGE_SIZE]]
        if offset:
            buttons.append(("Назад", f"{prefix}tickets:{max(0, offset - PAGE_SIZE)}"))
        if len(rows) > PAGE_SIZE:
            buttons.append(("Дальше", f"{prefix}tickets:{offset + PAGE_SIZE}"))
        buttons.append(ADMIN_HOME if admin else HOME)
        if admin:
            text = ("Открытые обращения\n\n"
                    "Выберите обращение, чтобы прочитать переписку и ответить."
                    if rows else "Открытых обращений нет. Новые сообщения появятся здесь.")
        else:
            buttons.insert(0, ("Создать обращение", "ticket_new"))
            intro = ("Выберите обращение, чтобы прочитать ответ или дополнить сообщение."
                     if rows else "На этой странице пока нет обращений.")
            text = (f"Ваши обращения\n\n{intro}\n"
                    "Чтобы задать новый вопрос, нажмите «Создать обращение».")
        await answer_menu(message, text, keyboard(*buttons, primary="ticket_new"))

    async def show_ticket(
        message: Message, user_id: int, ticket_id: int, offset: int, *, admin: bool,
    ) -> None:
        prefix = "admin:" if admin else ""
        buttons = [("К списку", f"{prefix}tickets:0")]
        try:
            ticket, entries = await Support(store.engine).card(
                ticket_id, None if admin else user_id, offset, 3,
            )
        except TicketConflict:
            await message.answer("Обращение недоступно.", reply_markup=keyboard(*buttons))
            return
        state = "Закрыто" if ticket["closed_at"] else "Открыто"
        lines = [f'#{ticket_id} · {ticket["title"]}', state]
        if admin:
            lines.append(f'Пользователь {ticket["user_id"]}')
        for entry in reversed(entries[:2]):
            author = "Поддержка" if entry["kind"] == "admin" else "Клиент"
            lines.append(f'{author} · {entry["created_at"]:%d.%m %H:%M} UTC\n{entry["body"]}')
        if len(entries) > 2:
            buttons.insert(0, ("Более ранние", f"{prefix}ticket:{ticket_id}:{offset + 2}"))
        if offset:
            buttons.insert(0, ("Более новые", f"{prefix}ticket:{ticket_id}:{max(0, offset - 2)}"))
        if ticket["closed_at"] is None:
            revision = ticket["revision"]
            if admin:
                buttons.insert(0, ("Ответить", f"admin:ta:{ticket_id:x}:{revision:x}"))
            else:
                buttons.insert(0, ("Ответить", f"ticket_reply:{ticket_id:x}:{revision:x}"))
            buttons.insert(0, ("Закрыть", f"{prefix}tclose:{ticket_id}:{revision}"))
        await answer_menu(message, "\n\n".join(lines), keyboard(
            *buttons, primary=next(
                (action for label, action in buttons if label == "Ответить"), None,
            ),
        ))

    @router.message(Command("ticket", "ticket_add", "ticket_reply"))
    async def write_ticket(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        raw = message.text or ""
        command = raw.split(maxsplit=1)[0].split("@", 1)[0]
        admin = command == "/ticket_reply"
        if admin and not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        try:
            header, body = raw.split("|", 1)
            support = Support(store.engine)
            if command == "/ticket":
                _, title = header.split(maxsplit=1)
                await store.register(actor.id)
                ticket_id = await support.open(actor.id, message.message_id, title, body)
            else:
                _, ticket, revision = header.split()
                ticket_id = positive_id(ticket)
                await support.reply(
                    actor.id, message.message_id, ticket_id, positive_id(revision), body,
                    admin=admin,
                )
        except (TicketConflict, ValueError):
            await message.answer(
                "Обращение не сохранено. Проверьте текст или откройте актуальную карточку.",
                reply_markup=keyboard(("Обращения", "admin:tickets:0" if admin else "tickets:0")),
            )
            return
        await show_ticket(message, actor.id, ticket_id, 0, admin=admin)

    @router.message(Command("expense"))
    async def record_expense(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        if not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        try:
            prefix, description = (message.text or "").split("|", 1)
            _, raw_date, raw_amount = prefix.split()
            expense_id = await Finance(store.engine, test_mode=payment_test).record_expense(
                actor.id, message.message_id, date.fromisoformat(raw_date),
                parse_rub(raw_amount), description,
            )
        except ValueError:
            await message.answer("Формат: /expense ГГГГ-ММ-ДД СУММА | Описание расхода")
            return
        await message.answer(
            f"Расход №{expense_id} записан.",
            reply_markup=keyboard(("Финансы", "admin:finance:day"), ADMIN_HOME),
        )

    @router.message(Command("trial_settings"))
    async def configure_trial(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        if not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        try:
            _, raw_revision, state, *terms = (message.text or "").split()
            if state == "on" and len(terms) == 2:
                plan_id, days = map(positive_id, terms)
            elif state == "off" and not terms:
                plan_id, days = None, None
            else:
                raise ValueError
            await Trials(store.engine).configure(
                actor.id, positive_id(raw_revision), state == "on", plan_id, days,
            )
        except (TrialConflict, ValueError):
            await message.answer("Укажите актуальную версию, опубликованный тариф и срок в днях.")
        else:
            await message.answer("Настройки сохранены.", reply_markup=keyboard(
                ("Пробный доступ", "admin:trial"), ADMIN_HOME,
            ))

    @router.message(Command("notice_edit"))
    async def edit_notice(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        if not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        try:
            prefix, body = (message.text or "").split("|", 1)
            _, kind, revision, state, hours = prefix.split()
            if state not in {"on", "off"} or not hours.isascii() or not hours.isdecimal():
                raise ValueError
            await Notices(store.engine).edit(
                actor.id, kind, positive_id(revision), state == "on", int(hours), body,
            )
        except NoticeConflict:
            await message.answer("Настройки изменились. Откройте уведомление заново.")
        except ValueError:
            await message.answer(
                "Формат: /notice_edit ТИП ВЕРСИЯ on|off ЧАСЫ | Текст уведомления",
            )
        else:
            await message.answer("Настройки сохранены.", reply_markup=keyboard(
                ("Уведомления", "admin:notices"), ADMIN_HOME,
            ))

    async def show_broadcast(message: Message, actor: int, campaign_id: UUID):
        row, counts = await broadcasts().card(actor, campaign_id)
        state = {"draft": "Черновик", "queued": "В очереди / отправка",
                 "canceled": "Отменена", "complete": "Обработка завершена"}
        body = row["body"]
        await message.answer(f"Предпросмотр:\n\n{body}", parse_mode=None)
        buttons = []
        if row["status"] == "draft":
            buttons.append(("Подтвердить рассылку", f"admin:bcgo:{campaign_id.hex}"))
        if row["status"] in {"draft", "queued"}:
            buttons.append(("Отменить", f"admin:bcstop:{campaign_id.hex}"))
        buttons.extend([("Обновить", f"admin:bc:{campaign_id.hex}"),
                        ("Рассылки", "admin:broadcasts"), ADMIN_HOME])
        await answer_menu(
            message,
            f"{state[row['status']]}\n{SEGMENTS[row['segment']]}\n"
            f"Аудитория: {sum(counts.values())}\n"
            f"Доставлено: {counts.get('sent', 0)}\n"
            f"Ожидают: {counts.get('pending', 0)}\n"
            f"Отправляются: {counts.get('sending', 0)}\n"
            f"Ошибка: {counts.get('failed', 0)}\n"
            f"Пропущено: {counts.get('skipped', 0)}\n"
            f"Не подтверждено: {counts.get('unknown', 0)}",
            keyboard(*buttons, primary=(
                f"admin:bcgo:{campaign_id.hex}" if row["status"] == "draft"
                else f"admin:bc:{campaign_id.hex}"
            )),
        )

    @router.message(Command("broadcast"))
    async def draft_broadcast(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        if not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        try:
            _, segment, body = (message.text or "").split(maxsplit=2)
            campaign_id = await broadcasts().draft(actor.id, message.message_id, segment, body)
            await show_broadcast(message, actor.id, campaign_id)
        except (ValueError, BroadcastConflict):
            await message.answer(
                "Команда: /broadcast all|active|inactive Текст (до 3400 символов).",
            )

    @router.message(Command("subscribe_updates", "stop_updates"))
    async def news_consent(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        command = (message.text or "").split()[0].split("@", 1)[0]
        enabled = command == "/subscribe_updates"
        await broadcasts().consent(actor.id, enabled)
        await message.answer(
            "Вы подписаны на новости. Отписаться: /stop_updates" if enabled
            else "Вы отписаны от новостей.",
            reply_markup=keyboard(HOME),
        )

    def node_admin() -> NodeAdmin:
        return NodeAdmin(store.engine, control_cipher)

    health_labels = {
        "revoked": "Токен отозван", "offline": "Нет свежей связи",
        "uninitialized": "Первая синхронизация", "sync_pending": "Ожидает подтверждения",
        "synced": "Синхронизирован",
    }

    async def show_nodes(message: Message, page: int) -> None:
        rows = await node_admin().list_nodes(page * PAGE_SIZE, PAGE_SIZE + 1)
        buttons = []
        for item in rows[:PAGE_SIZE]:
            label = item.label or item.id.hex[:8]
            buttons.append((f"{label} · {health_labels[item.health(node_freshness)]}",
                            f"admin:node:{item.id.hex}"))
        if page:
            buttons.append(("Назад", f"admin:nodes:{page - 1}"))
        if len(rows) > PAGE_SIZE:
            buttons.append(("Далее", f"admin:nodes:{page + 1}"))
        buttons.append(ADMIN_HOME)
        await answer_menu(
            message,
            "VPN-серверы\n\nВыберите сервер, чтобы посмотреть его настройки и состояние."
            if rows else "Нет зарегистрированных VPN-серверов.",
            keyboard(*buttons),
        )

    async def show_node(message: Message, node_id: UUID) -> None:
        card = await node_admin().card(node_id)
        if card is None:
            await message.answer("Сервер не найден.", reply_markup=keyboard(ADMIN_HOME))
            return
        capacity = card.capacity if card.capacity is not None else "не задана"
        active = card.active_keys if card.active_keys is not None else "недоступно"
        mode = "Обслуживание" if card.maintenance else "Приём новых ключей"
        await answer_menu(
            message,
            f"{card.label or 'VPN-сервер'}\nID: {card.id}\n"
            f"Связь: {health_labels[card.health(node_freshness)]}\n"
            f"Контур: {'тестовый' if card.test else 'не тестовый'}\n"
            f"Режим: {mode}\nНазначений: {card.assigned}\n"
            f"Неистёкших ключей в конфигурации: {active}\nВместимость: {capacity}\n"
            f"Версия узла: {card.applied}/{card.desired}\n\n"
            f"{metrics_text(card, node_freshness)}\n\n"
            "Вместимость — число ключей, не число подключений.",
            keyboard_rows(
                (("Возобновить приём" if card.maintenance else "Режим обслуживания",
                  f"admin:nm:{card.id.hex}:{card.revision:x}"),),
                (("Настроить сервер", f"admin:ne:{card.id.hex}:{card.revision:x}"),
                 ("Обновить", f"admin:node:{card.id.hex}")),
                (("Серверы", "admin:nodes:0"), ADMIN_HOME),
                primary=f"admin:node:{card.id.hex}",
            ),
        )

    @router.message(Command("node_edit"))
    async def edit_node(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        if not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        try:
            identity, label = (message.text or "").split("|", 1)
            _, raw_id, revision, capacity = identity.split()
            node_id = UUID(raw_id)
            await node_admin().edit(
                actor.id, node_id, positive_id(revision), label.strip(),
                None if capacity == "-" else positive_id(capacity),
            )
        except (ValueError, NodeConflict):
            await message.answer("Проверьте команду и актуальную версию настроек сервера.")
            return
        await show_node(message, node_id)

    def admin_drafts():
        return AdminDrafts(store.engine)

    prompts = {
        "name": "Введите название тарифа.",
        "days": "Введите срок подписки в днях (целое число).",
        "stars": "Введите цену в Telegram Stars (целое число).",
        "rub": "Введите цену для сайта в рублях, например 1000 или 1000.50.",
        "user": "Введите числовой Telegram ID пользователя.",
        "body": "Введите текст рассылки (до 3400 символов).",
        "grant_days": "Введите число дней или «-», чтобы использовать срок тарифа.",
        "node_label": "Введите название сервера (до 80 символов).",
        "node_capacity": "Введите максимальное число ключей или «-» для снятия лимита.",
        "promo_code": "Введите код: 3–32 латинских символа, цифры или дефис.",
        "promo_amount": "Введите скидку: 15%, сумму в рублях или «-» для бонусных дней.",
        "bonus_days": "Введите число бонусных дней (0 — без бонуса при скидке).",
        "max_orders": "Введите максимальное количество применений промокода.",
        "promo_end": "Введите последний день действия ГГГГ-ММ-ДД (UTC) или «-» без даты.",
        "ref_days": "Введите число бонусных дней за приглашение (1–3650).",
        "ref_hold": "Введите число дней ожидания после выдачи VPN (0–365).",
        "notice_hours": "Введите число часов. Для напоминания — до окончания подписки.",
        "notice_body": "Введите текст уведомления (до 1000 символов).",
        "trial_days": "Введите срок пробного доступа в днях.",
        "content_value": "Введите новое значение.",
        "content_photo": "Отправьте фото ответом на это сообщение.",
        "ticket_body": "Введите ответ клиенту (до 1000 символов, без ключей и паролей).",
        "customer_title": "Введите тему обращения (до 100 символов).",
        "customer_body": "Опишите вопрос (до 1000 символов, без ключей и паролей).",
        "expense_date": "Введите дату расхода ГГГГ-ММ-ДД или «-» для сегодняшней даты UTC.",
        "expense_amount": "Введите сумму расхода в рублях, например 1000.50.",
        "expense_desc": "Введите описание расхода (до 160 символов).",
    }

    async def ask_input(message: Message, row, prefix: str = ""):
        current = row["data"].get(row["step"])
        hint = f"\nТекущее значение: {current}" if current is not None else ""
        sent = await message.answer(
            f"{prefix}{prompts[row['step']]}{hint}\nДля отмены: /cancel",
            reply_markup=ForceReply(input_field_placeholder="Введите значение"),
            parse_mode=None,
        )
        await admin_drafts().prompt(
            row["actor_id"], row["id"], row["step"], sent.message_id,
        )

    CUSTOMER_DRAFTS = {"customer_open", "customer_reply"}

    @router.message(Command("cancel"))
    async def cancel_input(message: Message):
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        await admin_drafts().cancel(actor.id)
        menu = (ADMIN_MENU if can_admin(actor.id, message.chat.type, settings.admin_ids)
                else keyboard(("Мои обращения", "tickets:0"), HOME))
        await message.answer("Ввод отменён.", reply_markup=menu)

    async def input_preview(message: Message, row):
        data = row["data"]
        if row["kind"] in CUSTOMER_DRAFTS:
            title = (data["customer_title"] if row["kind"] == "customer_open"
                     else f"Ответ в обращение #{data['ticket_id']}")
            summary = f"{title}\n\n{data['customer_body']}"
        elif row["kind"] == "expense":
            summary = (
                f"Расход: {signed_rub(data['expense_amount'])} ₽\n"
                f"Дата: {data['expense_date']} UTC\n{data['expense_desc']}"
            )
        elif row["kind"] == "trial_rule":
            summary = (
                f"Включить пробный доступ\nТариф: {data['plan_name']}\n"
                f"Срок: {data['trial_days']} дн."
                if data["enabled"] else
                "Выключить новые пробные подписки? Уже выданный доступ сохранится."
            )
        elif row["kind"] == "content":
            key = data["content_key"]
            value = data["content_value"]
            if value is not None and key == "photo":
                await message.answer_photo(value, caption="Предпросмотр фото", protect_content=True)
                value = "Новое фото"
            summary = (
                f"{CONTENT_LABELS[key]}\n{value if value is not None else 'Сбросить значение'}"
            )
        elif row["kind"] == "ticket_reply":
            summary = f"Ответ в обращение #{data['ticket_id']}\n\n{data['ticket_body']}"
        elif row["kind"] == "promo_new":
            terms = promo_terms(data)
            discount = (
                f"{terms.discount}%" if terms.kind == "percent" else
                f"{signed_rub(terms.discount)} ₽" if terms.kind == "fixed" else "нет скидки"
            )
            summary = (
                f"Промокод: {data['promo_code']}\nСкидка: {discount}\n"
                f"Бонус: {terms.bonus_days} дн. · лимит: {terms.max_orders}\n"
                f"Последний день: {data['promo_end']} (UTC; «-» без даты)\n"
                "После сохранения код будет доступен для новых заказов."
            )
        elif row["kind"] == "promo_state":
            state = "Включить" if data["enabled"] else "Выключить"
            summary = f"{state} промокод {data['promo_code']}?"
        elif row["kind"] == "ref_rule":
            if data["enabled"]:
                summary = (
                    f"Включить партнёрскую программу\nТариф: {data['plan_name']}\n"
                    f"Бонус: {data['ref_days']} дн. · ожидание: {data['ref_hold']} дн."
                )
            else:
                summary = "Выключить новые приглашения? Обещанные бонусы сохраняются."
        elif row["kind"] == "notice":
            state = "включено" if data["enabled"] else "выключено"
            summary = (
                f"{LABELS[data['notice_kind']]} · {state}\nЧасы: {data['notice_hours']}\n"
                f"{data['notice_body']}"
            )
        elif row["kind"] == "node_edit":
            capacity = data["node_capacity"] if data["node_capacity"] is not None else "без лимита"
            summary = f"{data['node_label']}\nВместимость: {capacity}"
        elif row["kind"] == "plan_rub":
            rub = data["kopecks"]
            summary = f"Цена для сайта: {rub // 100}.{rub % 100:02d} ₽"
        else:
            summary = f"{data['name']}\n{data['days']} дн. · {data['stars']} ⭐"
        if row["kind"] == "plan_new":
            summary += "\nНовый тариф будет скрыт до публикации."
        customer = row["kind"] in CUSTOMER_DRAFTS
        prefix = "ticket_d" if customer else "admin:d"
        await answer_menu(
            message, f"Проверьте изменения\n\n{summary}",
            keyboard(
                ("Отправить" if customer else "Сохранить", f"{prefix}save:{row['id'].hex}"),
                ("Отмена", f"{prefix}cancel:{row['id'].hex}"),
                primary=f"{prefix}save:{row['id'].hex}",
            ),
        )

    async def start_input(message: Message, actor: int, kind: str, step: str, data: dict):
        row = await admin_drafts().begin(actor, kind, step, data)
        try:
            await ask_input(message, row)
        except DraftConflict:
            menu = keyboard(("Мои обращения", "tickets:0"), HOME) if kind in CUSTOMER_DRAFTS else (
                ADMIN_MENU
            )
            await message.answer("Открыт другой запрос. Используйте последний запрос.",
                                 reply_markup=menu)

    async def apply_customer_input(db, row):
        data, actor = row["data"], row["actor_id"]
        service = Support(store.engine)
        if row["kind"] == "customer_open":
            return await service.open(
                actor, data["message_id"], data["customer_title"], data["customer_body"], db=db,
            )
        if row["kind"] == "customer_reply":
            await service.reply(
                actor, data["message_id"], data["ticket_id"], data["revision"],
                data["customer_body"], admin=False, db=db,
            )
            return data["ticket_id"]
        raise DraftConflict

    async def apply_input(db, row):
        data, actor = row["data"], row["actor_id"]
        if row["kind"] in CUSTOMER_DRAFTS:
            raise DraftConflict
        if row["kind"] == "expense":
            expense_id = await Finance(store.engine, test_mode=payment_test).record_expense(
                actor, data["message_id"], date.fromisoformat(data["expense_date"]),
                data["expense_amount"], data["expense_desc"], db=db,
            )
            return f"expense:{expense_id}"
        if row["kind"] == "trial_rule":
            await Trials(store.engine).configure(
                actor, data["revision"], data["enabled"], data.get("plan_id"),
                data.get("trial_days"), db=db,
            )
            return "trial"
        if row["kind"] == "content":
            key = data["content_key"]
            await Content(store.engine).set(
                actor, key, data["revision"], data["content_value"],
                photo=key == "photo", db=db,
            )
            return "content:" + key
        if row["kind"] == "ticket_reply":
            await Support(store.engine).reply(
                actor, data["message_id"], data["ticket_id"], data["revision"],
                data["ticket_body"], admin=True, db=db,
            )
            return f"ticket:{data['ticket_id']}"
        if row["kind"] == "promo_new":
            await Promotions(store.engine).add(
                actor, data["promo_code"], promo_terms(data), db=db,
            )
            return "promos"
        if row["kind"] == "promo_state":
            await Promotions(store.engine).set_enabled(
                actor, data["promo_code"], data["revision"], data["enabled"], db=db,
            )
            return "promos"
        if row["kind"] == "ref_rule":
            await Referrals(store.engine, test_mode=payment_test).configure(
                actor, data["revision"], data["enabled"], data.get("plan_id"),
                data.get("ref_days"), data.get("ref_hold"), db=db,
            )
            return "referrals"
        if row["kind"] == "notice":
            await Notices(store.engine).edit(
                actor, data["notice_kind"], data["revision"], data["enabled"],
                data["notice_hours"], data["notice_body"], db=db,
            )
            return "notice:" + data["notice_kind"]
        if row["kind"] == "node_edit":
            node_id = UUID(hex=data["node_id"])
            await node_admin().edit(
                actor, node_id, data["revision"], data["node_label"],
                data["node_capacity"], db=db,
            )
            return node_id
        if row["kind"] == "plan_rub":
            return await store.set_rub_price(
                actor, data["plan_id"], data["revision"], data["kopecks"], db=db,
            )
        terms = PlanTerms(data["name"], data["days"], data["stars"])
        if row["kind"] == "plan_new":
            return await store.create_plan(actor, data["message_id"], terms, db=db)
        if row["kind"] == "plan_edit":
            return await store.edit_plan(
                actor, data["plan_id"], data["revision"], terms, db=db,
            )
        raise DraftConflict

    async def show_lava_order(message: Message, order) -> None:
        if order["status"] == "paid":
            await message.answer(
                "Lava.top подтвердила оплату. Доступ появится в разделе «Моя подписка».",
                reply_markup=keyboard(
                    ("Моя подписка", "subscription"),
                    *((("Автопродление", "lava_monthly"),)
                      if order.get("lava_monthly_offer_id") is not None else ()),
                ),
            )
            return
        if order["status"] == "canceled":
            await message.answer("Lava.top сообщила об отмене платежа.",
                                 reply_markup=keyboard(("Тарифы", "catalog:0")))
            return
        buttons = []
        if order["status"] == "pending" and order["checkout_url"]:
            buttons.append([InlineKeyboardButton(
                text="Открыть Lava.top", url=order["checkout_url"], style="primary",
            )])
        buttons.append([InlineKeyboardButton(
            text="Проверить оплату", callback_data=f"vpn:lava_check:{order['id'].hex}",
        )])
        if order.get("lava_monthly_offer_id") is not None:
            buttons.append([InlineKeyboardButton(
                text="Автопродление", callback_data="vpn:lava_monthly",
            )])
        if order["status"] == "pending":
            status = "Автопроверка каждые 15 секунд в течение 5 минут."
        else:
            status = ("Заказ требует сверки. Если вы оплатили, нажмите «Проверить оплату». "
                      "Повторный счёт не создаётся.")
        await message.answer(
            f"{order['plan_name']} · {rub_text(order['amount_kopecks'])} ₽\n"
            f"Способ оплаты: {lava_method_label(order)}\n\n{status}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), protect_content=True,
        )

    @router.callback_query(F.data.regexp(
        r"\Avpn:lava_pay:[0-9a-f]{1,16}:[0-9a-f]{1,16}\Z",
    ))
    async def lava_payment(callback: CallbackQuery) -> None:
        message, user_id = callback.message, callback.from_user.id
        if not isinstance(message, Message) or not is_private(message, user_id):
            await callback.answer("Доступ запрещён.", show_alert=True)
            return
        if lava_billing is None or not lava_checkout_enabled or (lava_admin_only and not can_admin(
            user_id, message.chat.type, settings.admin_ids,
        )):
            await callback.answer("Оплата временно недоступна. Попробуйте позже.", show_alert=True)
            return
        _, _, raw_plan, raw_revision = callback.data.split(":")
        plan_id, revision = int(raw_plan, 16), int(raw_revision, 16)
        origin = message.message_id
        if not (0 < plan_id < 2**63 and 0 < revision < 2**63 and 0 < origin < 2**32):
            await callback.answer("Тариф недоступен.", show_alert=True)
            return
        await callback.answer()
        suffix = f"{plan_id:x}:{revision:x}:{origin:x}"
        choices = [
            ("💳 Банковская карта", f"lava_m:c:{suffix}"),
            ("СБП", f"lava_m:s:{suffix}"),
        ]
        if getattr(lava_billing, "monthly_enabled", False) is True:
            offer = await asyncio.to_thread(
                lava_billing.monthly_option, plan_id, revision,
                admin_access=can_admin(user_id, message.chat.type, settings.admin_ids),
            )
            if offer is not None:
                choices.append((f"Автопродление · {rub_text(offer.amount_kopecks)} ₽/мес.",
                                f"lava_m:r:{suffix}"))
        choices.append(("К тарифам", "catalog:0"))
        await answer_menu(message, "Выберите способ оплаты", keyboard(*choices))

    @router.callback_query(F.data.regexp(
        r"\Avpn:lava_m:[csra]:[0-9a-f]{1,16}:[0-9a-f]{1,16}:[0-9a-f]{1,8}\Z",
    ))
    async def lava_payment_method(callback: CallbackQuery) -> None:
        message, user_id = callback.message, callback.from_user.id
        if not isinstance(message, Message) or not lava_actor_allowed(message, user_id):
            await callback.answer("Оплата недоступна.", show_alert=True)
            return
        _, _, route, raw_plan, raw_revision, raw_origin = callback.data.split(":")
        plan_id, revision, origin = int(raw_plan, 16), int(raw_revision, 16), int(raw_origin, 16)
        if not (0 < plan_id < 2**63 and 0 < revision < 2**63 and 0 < origin < 2**32):
            await callback.answer("Тариф недоступен.", show_alert=True)
            return
        admin_access = can_admin(user_id, message.chat.type, settings.admin_ids)
        if route in ("r", "a"):
            offer = await asyncio.to_thread(
                lava_billing.monthly_option, plan_id, revision, admin_access=admin_access,
            )
            if offer is None or getattr(lava_billing, "monthly_enabled", False) is not True:
                await callback.answer("Автопродление недоступно.", show_alert=True)
                return
            if route == "r":
                await callback.answer()
                await answer_menu(
                    message,
                    f"Автопродление картой\n\n{rub_text(offer.amount_kopecks)} ₽ каждый месяц. "
                    "Первое списание — после подтверждения в Lava.top. Далее Lava будет "
                    "списывать эту сумму ежемесячно до отмены. "
                    "Отключить автопродление можно в разделе «Моя подписка». "
                    "Уже оплаченный доступ сохраняется.",
                    keyboard(
                        ("Согласен, оформить автопродление",
                         f"lava_m:a:{raw_plan}:{raw_revision}:{raw_origin}"),
                        ("К тарифам", "catalog:0"),
                    ),
                )
                return
        method = "SBP" if route == "s" else "CARD"
        await callback.answer()
        bot_user = await callback.bot.get_me()
        if not bot_user.username:
            return
        # Both routes share one immutable intent, including repeated catalog clicks.
        order_id = uuid5(
            NAMESPACE_URL,
            f"tudasudavpn:lava:live:choice:{bot_user.id}:{user_id}:"
            f"{origin}:{plan_id}:{revision}",
        )
        try:
            await store.register(user_id)
            creator = (lava_billing.create_monthly_order if route == "a"
                       else lava_billing.create_order)
            kwargs = {} if route == "a" else {"lava_payment_method": method}
            order = await asyncio.to_thread(
                creator, order_id, user_id, plan_id, revision,
                f"https://t.me/{bot_user.username}",
                admin_access=admin_access, admin_only_required=lava_admin_only, **kwargs,
            )
        except PaymentError:
            lava_payment_event(order_id, "bot_order_create", "rejected", warning=True)
            await message.answer(
                "Заказ недоступен или способ оплаты уже выбран. Откройте тарифы заново.",
            )
            return
        lava_payment_event(order_id, "bot_order_create", "resolved")
        if order["status"] != "creating":
            await show_lava_order(message, order)
            return
        try:
            saved = await asyncio.to_thread(lava_billing.saved_email, user_id)
        except PaymentError:
            saved = None
        if saved is not None:
            local, domain = saved.rsplit("@", 1)
            await message.answer(
                f"{order['plan_name']} · {rub_text(order['amount_kopecks'])} ₽\n\n"
                f"Способ оплаты: {lava_method_label(order)}\n"
                f"Сохранённый email: {local[0]}***@{domain}",
                protect_content=True,
                reply_markup=keyboard(
                    ("Продолжить с сохранённым email", f"lava_email_use:{order_id.hex}"),
                    ("Указать другой email", f"lava_email_edit:{order_id.hex}"),
                    primary=f"lava_email_use:{order_id.hex}",
                ),
            )
            return
        await prompt_lava_email(message, order_id, order)

    def lava_method_label(order) -> str:
        if order.get("lava_monthly_offer_id") is not None:
            return f"Автопродление картой · {rub_text(order['amount_kopecks'])} ₽/мес."
        return "СБП" if order.get("lava_payment_method") == "SBP" else "Банковская карта"

    async def prompt_lava_email(message: Message, order_id: UUID, order) -> None:
        await message.answer(
            f"Оплата Lava.top · {order_id.hex}\n"
            f"{order['plan_name']} · {rub_text(order['amount_kopecks'])} ₽\n"
            f"Способ оплаты: {lava_method_label(order)}\n\n"
            "Отправьте свой email для оформления оплаты и следующих покупок. "
            "Если открыли несколько заказов, ответьте на нужное сообщение.",
            reply_markup=ForceReply(input_field_placeholder="Ваш email"),
        )

    def lava_actor_allowed(message: Message, user_id: int) -> bool:
        return (lava_billing is not None and lava_checkout_enabled and is_private(message, user_id)
                and (not lava_admin_only or can_admin(
                    user_id, message.chat.type, settings.admin_ids,
                )))

    def lava_email_allowed(message: Message) -> bool:
        actor = message.from_user
        return actor is not None and lava_actor_allowed(message, actor.id)

    async def submit_lava_email(
        message: Message, order_id: UUID, user_id: int, email: str,
    ) -> None:
        if not lava_actor_allowed(message, user_id):
            return
        try:
            order = await asyncio.to_thread(lava_billing.order, order_id)
            if order is None or order["user_id"] != user_id:
                return
            lava_billing.client.validate_email(email)
            order = await asyncio.to_thread(
                lava_billing.start_invoice, order_id, email,
                admin_access=can_admin(user_id, message.chat.type, settings.admin_ids),
                admin_only_required=lava_admin_only,
            )
        except ValueError:
            lava_payment_event(order_id, "bot_email_submit", "invalid_input", warning=True)
            await message.answer("Укажите корректный email в ответе на исходный запрос.")
            return
        except PaymentError:
            lava_payment_event(order_id, "bot_email_submit", "checkout_rejected", warning=True)
            await message.answer("Не удалось создать счёт. Проверьте заказ позже.")
            return
        await show_lava_order(message, order)

    @router.message(F.text, F.reply_to_message,
                    F.reply_to_message.text.startswith("Оплата Lava.top · "))
    async def lava_email(message: Message) -> None:
        reply = message.reply_to_message
        if (not lava_email_allowed(message) or reply is None or reply.from_user is None
                or reply.from_user.id != message.bot.id):
            return
        try:
            header = reply.text.splitlines()[0]
            order_id = UUID(hex=header.removeprefix("Оплата Lava.top · "))
        except ValueError:
            return
        await submit_lava_email(message, order_id, message.from_user.id, message.text.strip())

    @router.callback_query(F.data.regexp(r"\Avpn:lava_email_(?:use|edit):[0-9a-f]{32}\Z"))
    async def lava_saved_email(callback: CallbackQuery) -> None:
        message, user_id = callback.message, callback.from_user.id
        if not isinstance(message, Message) or not lava_actor_allowed(message, user_id):
            await callback.answer("Доступ запрещён.", show_alert=True)
            return
        action, raw_id = callback.data.removeprefix("vpn:").split(":")
        order_id = UUID(hex=raw_id)
        try:
            order = await asyncio.to_thread(lava_billing.order, order_id)
            if order is None or order["user_id"] != user_id:
                await callback.answer("Заказ недоступен.", show_alert=True)
                return
            await callback.answer()
            if order["status"] != "creating":
                await show_lava_order(message, order)
                return
            email = (
                await asyncio.to_thread(lava_billing.saved_email, user_id)
                if action == "lava_email_use" else None
            )
            if email is None:
                await prompt_lava_email(message, order_id, order)
                return
            await submit_lava_email(message, order_id, user_id, email)
        except PaymentError:
            await message.answer("Не удалось открыть сохранённый email. Попробуйте позже.")

    @router.message(F.text, ~F.reply_to_message, F.text.regexp(r"\A\s*[^\s@]+@[^\s@]+\s*\Z"))
    async def lava_plain_email(message: Message) -> None:
        if not lava_email_allowed(message):
            return
        actor = message.from_user
        try:
            lava_billing.client.validate_email((message.text or "").strip())
        except ValueError:
            return
        bot_user = await message.bot.get_me()
        if not bot_user.username:
            return
        candidates = await asyncio.to_thread(
            lava_billing.recent_bot_email_orders, actor.id, f"https://t.me/{bot_user.username}",
            admin_access=can_admin(actor.id, message.chat.type, settings.admin_ids),
            admin_only_required=lava_admin_only,
        )
        if not any(row["status"] == "creating" and not row["attempted"] for row in candidates):
            return
        if len(candidates) != 1:
            await message.answer("Открыто несколько заказов. Ответьте с email на нужный запрос.")
            return
        await submit_lava_email(
            message, candidates[0]["id"], actor.id, (message.text or "").strip(),
        )

    @router.callback_query(F.data.regexp(r"\Avpn:lava_check:[0-9a-f]{32}\Z"))
    async def lava_check(callback: CallbackQuery) -> None:
        message, user_id = callback.message, callback.from_user.id
        if (lava_billing is None or not isinstance(message, Message)
                or not is_private(message, user_id)):
            await callback.answer("Доступ запрещён.", show_alert=True)
            return
        order_id = UUID(hex=callback.data.rsplit(":", 1)[1])
        await callback.answer("Проверяем оплату…")
        try:
            order = await asyncio.to_thread(lava_billing.manual_check, order_id, user_id)
        except PaymentError:
            await message.answer("Сверка пока недоступна. Повторите позднее.")
            return
        await show_lava_order(message, order)

    async def show_monthly_contract(message: Message, user_id: int) -> None:
        row = await asyncio.to_thread(lava_billing.monthly_status, user_id)
        if not isinstance(row, Mapping):
            await answer_menu(message, "Автопродление не оформлено.",
                              keyboard(("Тарифы", "catalog:0"), HOME))
            return
        closed = row["closed_at"] is not None
        pending = row["cancel_requested_at"] is not None
        status = ("Отключено" if closed else "Ожидает подтверждения отключения" if pending
                  else "Активно" if row["last_status"] == "ACTIVE"
                  else "Ожидает первой оплаты или сверки")
        buttons = []
        if not closed:
            buttons.append(("Отключить автопродление", f"lava_cancel:{row['order_id'].hex}"))
            if row["order_status"] in ("creating", "pending", "review"):
                buttons.append(("Проверить оплату", f"lava_check:{row['order_id'].hex}"))
        buttons.extend([("Моя подписка", "subscription"), HOME])
        await answer_menu(
            message,
            f"Автопродление\n\n{row['plan_name']} · {rub_text(row['amount_kopecks'])} ₽/мес.\n"
            f"Статус: {status}\n"
            "Отключение не сокращает уже оплаченный срок доступа.",
            keyboard(*buttons),
        )

    @router.callback_query(F.data == "vpn:lava_monthly")
    async def lava_monthly_manage(callback: CallbackQuery) -> None:
        message, user_id = callback.message, callback.from_user.id
        if (lava_billing is None or not isinstance(message, Message)
                or not is_private(message, user_id)):
            await callback.answer("Доступ запрещён.", show_alert=True)
            return
        await callback.answer()
        await show_monthly_contract(message, user_id)

    @router.callback_query(F.data.regexp(r"\Avpn:lava_cancel:[0-9a-f]{32}\Z"))
    async def lava_cancel_confirm(callback: CallbackQuery) -> None:
        message, user_id = callback.message, callback.from_user.id
        if (lava_billing is None or not isinstance(message, Message)
                or not is_private(message, user_id)):
            await callback.answer("Доступ запрещён.", show_alert=True)
            return
        order_id = UUID(hex=callback.data.rsplit(":", 1)[1])
        row = await asyncio.to_thread(lava_billing.monthly_status, user_id, order_id)
        if row is None or row["closed_at"] is not None:
            await callback.answer("Подписка недоступна или отключена.", show_alert=True)
            return
        await callback.answer()
        await answer_menu(
            message,
            "Отключить будущие автоматические списания? "
            "Оплаченный VPN-доступ останется до конца срока.",
            keyboard(("Да, отключить", f"lava_cancel_do:{order_id.hex}"),
                     ("Назад", "lava_monthly")),
        )

    @router.callback_query(F.data.regexp(r"\Avpn:lava_cancel_do:[0-9a-f]{32}\Z"))
    async def lava_cancel_do(callback: CallbackQuery) -> None:
        message, user_id = callback.message, callback.from_user.id
        if (lava_billing is None or not isinstance(message, Message)
                or not is_private(message, user_id)):
            await callback.answer("Доступ запрещён.", show_alert=True)
            return
        await callback.answer("Запрашиваем отключение…")
        try:
            row = await asyncio.to_thread(
                lava_billing.cancel_monthly, UUID(hex=callback.data.rsplit(":", 1)[1]), user_id,
            )
        except PaymentError:
            await message.answer("Подписка недоступна. Обратитесь в поддержку.")
            return
        await message.answer(
            "Автопродление отключено." if row["closed_at"] is not None
            else "Запрос сохранён. Ожидаем подтверждения Lava; проверьте статус позже.",
            reply_markup=keyboard(("Автопродление", "lava_monthly"),
                                  ("Моя подписка", "subscription")),
        )

    @router.message(F.text, ~F.text.startswith("/"), F.reply_to_message)
    async def guided_input(message: Message):
        actor, reply = message.from_user, message.reply_to_message
        if (actor is None or not is_private(message, actor.id)
                or reply is None or reply.from_user is None
                or reply.from_user.id != message.bot.id
                or (message.text or "").startswith("/")):
            return
        admin = can_admin(actor.id, message.chat.type, settings.admin_ids)
        row = await admin_drafts().read_reply(actor.id, reply.message_id)
        if row is None:
            if admin:
                await message.answer("Запрос устарел. Откройте нужный раздел заново.",
                                     reply_markup=ADMIN_MENU)
            return
        customer = row["kind"] in CUSTOMER_DRAFTS
        if not admin and not customer:
            return
        menu = keyboard(("Мои обращения", "tickets:0"), HOME) if customer else ADMIN_MENU
        data = dict(row["data"])
        raw = (message.text or "").strip()
        step = row["step"]
        try:
            if step == "user":
                target = positive_id(raw)
                if target >= 2**52:
                    raise ValueError
                async def consume(_db, _row):
                    return target

                await admin_drafts().finish_reply(row, consume)
                await show_customer(message, target)
                return
            if step == "body":
                if not raw or len(raw.encode("utf-16-le")) > 6800:
                    raise ValueError
                # Broadcast draft already snapshots the audience and is idempotent.
                # It is never sent here: its existing confirmation remains mandatory.
                async def create_campaign(db, current):
                    return await broadcasts().draft(
                        actor.id, message.message_id, current["data"]["segment"], raw, db=db,
                    )

                campaign_id = await admin_drafts().finish_reply(row, create_campaign)
                await show_broadcast(message, actor.id, campaign_id)
                return
            if step == "grant_days":
                days = data["default_days"] if raw == "-" else positive_id(raw)
                if days > 2147483647:
                    raise ValueError

                async def create_grant(db, current):
                    terms = current["data"]
                    if terms["target"] in settings.admin_ids:
                        raise GrantConflict
                    return await ManualGrants(store.engine).draft(
                        actor.id, message.message_id, terms["target"], terms["revision"],
                        terms["plan_id"], days, db=db, plan_revision=terms["plan_revision"],
                    )

                request = await admin_drafts().finish_reply(row, create_grant)
                await grant_preview(message, request)
                return
            if step == "customer_title":
                data["customer_title"] = ticket_text(raw, length=100, multiline=False)
                next_step = "customer_body"
            elif step == "customer_body":
                data["customer_body"] = ticket_text(raw, length=1000)
                data["message_id"], next_step = message.message_id, "confirm"
            elif step == "expense_date":
                today = datetime.now(timezone.utc).date()
                day = today if raw == "-" else date.fromisoformat(raw)
                if day > today or (raw != "-" and day.isoformat() != raw):
                    raise ValueError
                data["expense_date"], next_step = day.isoformat(), "expense_amount"
            elif step == "expense_amount":
                data["expense_amount"], next_step = parse_rub(raw), "expense_desc"
            elif step == "expense_desc":
                if not 1 <= len(raw) <= 160 or not raw.isprintable():
                    raise ValueError
                data["expense_desc"], next_step = raw, "confirm"
                data["message_id"] = message.message_id
            elif step == "trial_days":
                days = positive_id(raw)
                if days >= 2**31:
                    raise ValueError
                data["trial_days"], next_step = days, "confirm"
            elif step == "content_value":
                data["content_value"] = validate_content(
                    data["content_key"], data["revision"], raw,
                )
                next_step = "confirm"
            elif step == "ticket_body":
                data["ticket_body"] = ticket_text(raw, length=1000)
                data["message_id"], next_step = message.message_id, "confirm"
            elif step == "promo_code":
                data["promo_code"], next_step = normalize_code(raw), "promo_amount"
            elif step == "promo_amount":
                if raw == "-":
                    kind, discount = "bonus", 0
                elif raw.endswith("%"):
                    kind, discount = "percent", positive_id(raw[:-1])
                    if discount > 99:
                        raise ValueError
                else:
                    kind, discount = "fixed", parse_rub(raw)
                data.update(promo_kind=kind, discount=discount)
                next_step = "bonus_days"
            elif step == "bonus_days":
                bonus = 0 if raw == "0" else positive_id(raw)
                if bonus >= 2**31 or (data["promo_kind"] == "bonus" and bonus == 0):
                    raise ValueError
                data["bonus_days"], next_step = bonus, "max_orders"
            elif step == "max_orders":
                limit = positive_id(raw)
                if limit >= 2**31:
                    raise ValueError
                data["max_orders"], next_step = limit, "promo_end"
            elif step == "promo_end":
                data["promo_end"], next_step = raw, "confirm"
                promo_terms(data)
            elif step == "ref_days":
                days = positive_id(raw)
                if days > 3650:
                    raise ValueError
                data["ref_days"], next_step = days, "ref_hold"
            elif step == "ref_hold":
                hold = 0 if raw == "0" else positive_id(raw)
                if hold > 365:
                    raise ValueError
                data["ref_hold"], next_step = hold, "confirm"
            elif step == "notice_hours":
                hours = 0 if raw == "0" else positive_id(raw)
                if hours > MAX_OFFSET_HOURS or (data["notice_kind"] == "reminder" and not hours):
                    raise ValueError
                data["notice_hours"], next_step = hours, "notice_body"
            elif step == "notice_body":
                data["notice_body"] = validate_notice(
                    data["notice_kind"], data["revision"], data["notice_hours"], raw,
                )
                next_step = "confirm"
            elif step == "node_label":
                if not 1 <= len(raw) <= 80 or not raw.isprintable():
                    raise ValueError
                data["node_label"], next_step = raw, "node_capacity"
            elif step == "node_capacity":
                capacity = None if raw == "-" else positive_id(raw)
                if capacity is not None and capacity > 2147483647:
                    raise ValueError
                data["node_capacity"], next_step = capacity, "confirm"
            elif step == "name":
                PlanTerms(raw, 1, 1)
                data["name"], next_step = raw, "days"
            elif step == "days":
                days = positive_id(raw)
                PlanTerms(data["name"], days, 1)
                data["days"], next_step = days, "stars"
            elif step == "stars":
                stars = positive_id(raw)
                PlanTerms(data["name"], data["days"], stars)
                data.update(stars=stars, message_id=message.message_id)
                next_step = "confirm"
            elif step == "rub":
                data["kopecks"], next_step = parse_rub(raw), "confirm"
            else:
                raise DraftConflict
            updated = await admin_drafts().advance(row, next_step, data)
            if next_step == "confirm":
                await input_preview(message, updated)
            else:
                await ask_input(message, updated)
        except (ValueError, OverflowError, ContentConflict, TicketConflict):
            await message.answer(
                "Неверное значение. Ответьте ещё раз на исходный запрос или /cancel.",
            )
        except (DraftConflict, BroadcastConflict, GrantConflict):
            await message.answer("Запрос изменился. Откройте раздел заново.",
                                 reply_markup=menu)

    @router.message(F.photo, F.reply_to_message)
    async def guided_photo(message: Message):
        actor, reply = message.from_user, message.reply_to_message
        if (actor is None or not is_private(message, actor.id)
                or not can_admin(actor.id, message.chat.type, settings.admin_ids)
                or reply is None or reply.from_user is None
                or reply.from_user.id != message.bot.id):
            return
        row = await admin_drafts().read_reply(actor.id, reply.message_id)
        if row is None or row["kind"] != "content" or row["step"] != "content_photo":
            await message.answer("Запрос фото устарел. Откройте редактор заново.")
            return
        data = dict(row["data"])
        try:
            data["content_value"] = validate_content(
                "photo", data["revision"], message.photo[-1].file_id, photo=True,
            )
            updated = await admin_drafts().advance(row, "confirm", data)
            await input_preview(message, updated)
        except (ContentConflict, DraftConflict, TelegramBadRequest):
            await message.answer("Фото не принято. Откройте редактор заново.",
                                 reply_markup=keyboard(("Редактор бота", "admin:content")))

    async def show_queues(message: Message) -> None:
        rows = await Operations(store.engine).queues()
        await answer_menu(
            message,
            "Очереди и задержки\n\n" + "\n\n".join(queue_text(row) for row in rows) +
            "\n\n«По расписанию» показывает операции, для которых уже наступил срок попытки. "
            "«Начато» показывает подготовленную выдачу или начатую отправку. "
            "По возрасту старейшей записи можно увидеть, как долго ждёт заявка.",
            keyboard_rows(
                (("Обновить", "admin:queues"),),
                (("На проверке", "admin:reviews:0"), ("VPN-серверы", "admin:nodes:0")),
                (ADMIN_HOME,), primary="admin:queues",
            ),
        )

    async def show_reviews(message: Message, page: int) -> None:
        rows = await Operations(store.engine).reviews(page * PAGE_SIZE, PAGE_SIZE + 1)
        lines = ["На ручной проверке\n", "Откройте карточку клиента, чтобы сверить операцию. "
                 "Этот список показывает причину проверки и идентификатор записи."]
        buttons = []
        for row in rows[:PAGE_SIZE]:
            reason = REVIEW_REASONS.get(row["reason"], "Требуется ручная сверка")
            created = row["created_at"].astimezone(timezone.utc)
            lines.append(
                f"\n{REVIEW_KINDS[row['kind']]} · {created:%d.%m %H:%M} UTC\n"
                f"Клиент: {row['user_id']}\n"
                f"ID: {row['reference']}\n{reason}"
            )
            buttons.append((f"Клиент {row['user_id']}", f"admin:user:{row['user_id']}"))
        if not rows:
            lines.append("\nНа этой странице нет записей.")
        if page:
            buttons.append(("Назад", f"admin:reviews:{page - 1}"))
        if len(rows) > PAGE_SIZE:
            buttons.append(("Далее", f"admin:reviews:{page + 1}"))
        buttons.extend([("Обновить", f"admin:reviews:{page}"), ADMIN_HOME])
        await answer_menu(message, "\n".join(lines), keyboard(
            *buttons, primary=f"admin:reviews:{page}",
        ))

    async def show_customers(message: Message, page: int) -> None:
        rows = await customer_admin().list_users(page * PAGE_SIZE, PAGE_SIZE + 1)
        buttons = [
            (f"{'⛔' if user.blocked else '👤'} {user.id}", f"admin:user:{user.id}")
            for user in rows[:PAGE_SIZE]
        ]
        if page:
            buttons.append(("Назад", f"admin:users:{page - 1}"))
        if len(rows) > PAGE_SIZE:
            buttons.append(("Далее", f"admin:users:{page + 1}"))
        buttons.extend([("🔎 Найти пользователя", "admin:find"), ADMIN_HOME])
        await answer_menu(
            message,
            "Пользователи\n\nВыберите карточку, чтобы посмотреть подписку и статус доступа."
            if rows else "На странице нет пользователей. Можно поискать по Telegram ID.",
            keyboard(*buttons, primary="admin:find"),
        )

    async def show_customer(message: Message, user_id: int) -> None:
        card = await customer_admin().card(user_id)
        if card is None:
            await message.answer("Пользователь не найден.",
                                 reply_markup=keyboard(("Пользователи", "admin:users:0")))
            return
        user = card.customer
        lines = [
            f"Пользователь {user.id}",
            f"Регистрация: {user.registered_at.astimezone(timezone.utc):%d.%m.%Y %H:%M} UTC",
            "Доступ: заблокирован" if user.blocked else "Доступ: не заблокирован",
        ]
        if card.expires_at:
            status = "отозвана" if card.revoked else "до"
            lines.append(f"Подписка: {card.plan_name} · {status} {card.expires_at:%d.%m.%Y}")
        else:
            lines.append("Подписки нет.")
        lines.append("Ключ: назначен" if card.assigned else "Ключ: не назначен")
        if card.pending_revocation:
            lines.append("Отзыв ключа ожидает подтверждения VPN-сервера.")
        lines.append(f"Заказов в обработке/на проверке: {card.pending_fulfillment}")
        lines.append(f"Ручных выдач в обработке/на проверке: {card.pending_manual}")
        lines.append("\nПоследние заказы:")
        for order in card.recent_orders:
            amount = order.amount_kopecks
            statuses = {"paid": "оплачен", "pending": "ожидает оплаты",
                        "creating": "создаётся", "canceled": "отменён", "review": "проверка"}
            status = statuses.get(order.status, order.status)
            if order.refunded_kopecks:
                refund = order.refunded_kopecks
                status = f"возвращено {refund // 100}.{refund % 100:02d} ₽"
                if order.review_reason:
                    status += " · требуется проверка"
                elif order.refund_pending_ack:
                    status += " · ждём подтверждения VPN-сервера"
                elif order.refund_reconciled_at is None:
                    status += " · доступ проверяется"
            lines.append(
                f"{order.plan_name} · {amount // 100}.{amount % 100:02d} ₽ · {status}"
            )
        if not card.recent_orders:
            lines.append("Нет заказов.")
        action = "unblock" if user.blocked else "block"
        buttons = [
            ("Разблокировать" if user.blocked else "Заблокировать",
             f"admin:access:{user.id}:{user.access_revision}:{action}"),
        ]
        if card.assigned or (card.expires_at and not card.revoked):
            buttons.append((
                "Отозвать ключ", f"admin:access:{user.id}:{user.access_revision}:revoke",
            ))
        if not user.blocked and not card.pending_revocation:
            label = "Выдать новый доступ" if card.revoked else "Выдать / продлить"
            buttons.append((label, f"admin:grant:{user.id}"))
        await answer_menu(
            message, "\n".join(lines),
            keyboard_rows(
                *((button,) for button in buttons),
                (("Пользователи", "admin:users:0"), ADMIN_HOME),
                primary=f"admin:grant:{user.id}",
            ),
        )

    async def grant_plans(message: Message, row, page: int):
        published_only = row["kind"] in {"ref_rule", "trial_rule"}
        plans = await store.list_plans(
            page * PAGE_SIZE, PAGE_SIZE + 1, include_hidden=not published_only,
        )
        token = row["id"].hex
        buttons = [
            (f"{plan.name[:40]} · {plan.duration_days} дн.", f"admin:gs:{token}:{plan.id:x}")
            for plan in plans[:PAGE_SIZE]
        ]
        if page:
            buttons.append(("Назад", f"admin:gp:{token}:{page - 1}"))
        if len(plans) > PAGE_SIZE:
            buttons.append(("Далее", f"admin:gp:{token}:{page + 1}"))
        buttons.append(("Отмена", f"admin:dcancel:{token}"))
        if row["kind"] == "ref_rule":
            title = "Выберите опубликованный тариф для бонуса."
        elif row["kind"] == "trial_rule":
            title = "Выберите опубликованный тариф для пробного доступа."
        else:
            title = f"Выберите тариф для пользователя {row['data']['target']}."
        await answer_menu(message, "Выбор тарифа\n\n" + (
            title if plans else "Нет доступных тарифов на этой странице."
        ), keyboard(*buttons))

    async def grant_preview(message: Message, request):
        await answer_menu(
            message,
            f"Тестовая ручная выдача: {request['plan_name']}\n"
            f"Пользователь: {request['user_id']}\nДобавить дней: {request['duration_days']}\n"
            "Оплата не создаётся. Активация после подтверждения VPN-сервера.",
            keyboard(
                ("Подтвердить", f"admin:grantok:{request['id'].hex}"),
                ("Отмена", f"admin:grantcancel:{request['id'].hex}"),
                primary=f"admin:grantok:{request['id'].hex}",
            ),
        )

    @router.message(Command("grant"))
    async def draft_grant(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        if not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        try:
            _, *args = (message.text or "").split()
            if len(args) not in (3, 4):
                raise ValueError
            target, revision, plan_id = (positive_id(v) for v in args[:3])
            if target in settings.admin_ids:
                raise GrantConflict
            days = positive_id(args[3]) if len(args) == 4 else None
            request = await ManualGrants(store.engine).draft(
                actor.id, message.message_id, target, revision, plan_id, days,
            )
        except (ValueError, GrantConflict):
            await message.answer("Команда: /grant ID Версия ID_тарифа [Дней]. "
                                 "Откройте актуальную карточку пользователя.")
            return
        await grant_preview(message, request)

    @router.message(Command("user"))
    async def find_user(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        if not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        try:
            _, raw = (message.text or "").split(maxsplit=1)
            user_id = positive_id(raw.strip())
            if user_id >= 2**52:
                raise ValueError
        except ValueError:
            await message.answer("Введите /user Telegram_ID")
            return
        await show_customer(message, user_id)

    async def show_plans(message: Message, page: int, *, admin: bool, user_id: int) -> None:
        control_access = can_admin(user_id, message.chat.type, settings.admin_ids)
        plans = await store.list_plans(
            page * PAGE_SIZE, PAGE_SIZE + 1, include_hidden=admin, rub_only=not admin,
            include_admin_only=control_access and payment_billing is None,
        )
        lines = []
        for plan in plans[:PAGE_SIZE]:
            price = (f"{rub_text(plan.price_kopecks)} ₽" if plan.price_kopecks is not None
                     else "цена в рублях не задана")
            line = f"{plan.name} · {plan.duration_days} дн. · {price}"
            if admin:
                line += " · " + ("виден" if plan.published else "скрыт")
                if plan.admin_only:
                    line += " · только администраторы"
            lines.append(line)
        title = "Все тарифы" if admin else "Тарифы"
        empty = "На этой странице нет тарифов." if page else "Тарифов пока нет."
        guide = (
            "Выберите тариф, чтобы изменить цену, срок или публикацию."
            if admin else "Рядом с каждым тарифом указаны срок и полная стоимость в рублях. "
            "Оплата временно недоступна. Обратитесь в поддержку."
        )
        if not lines:
            guide = (
                "Нажмите «Создать тариф», чтобы добавить предложение."
                if admin else "Загляните сюда позже или напишите в поддержку, если нужен доступ."
            )
        body = "\n".join(lines) or empty
        prefix = "admin:catalog" if admin else "catalog"
        buttons = []
        if not admin and payment_billing is not None and lines:
            guide = "Выберите тариф ниже. Бот подготовит ссылку на оплату в ЮKassa."
            label = "Оформить"
            buttons.extend(
                (f"{label} · {plan.name[:35]}", f"{payment_action}:{plan.id:x}:{plan.revision:x}")
                for plan in plans[:PAGE_SIZE]
            )
        if not admin and payment_billing is None and lines:
            if lava_billing is not None and lava_checkout_enabled:
                if not lava_admin_only:
                    guide = "Выберите тариф. Для оформления оплаты потребуется email."
                elif control_access:
                    guide = "Доступна контрольная оплата. Оплата обычных тарифов пока недоступна."
            buttons.extend(
                (f"Оформить · {plan.name[:35]}", f"lava_pay:{plan.id:x}:{plan.revision:x}")
                for plan in plans[:PAGE_SIZE]
            )
        if admin:
            buttons.append(("➕ Создать тариф", "admin:new"))
            buttons.extend(
                (f"#{plan.id} · {plan.name[:40]}", f"admin:plan:{plan.id}")
                for plan in plans[:PAGE_SIZE]
            )
        if page:
            buttons.append(("Предыдущая страница", f"{prefix}:{page - 1}"))
        if len(plans) > PAGE_SIZE:
            buttons.append(("Следующая страница", f"{prefix}:{page + 1}"))
        buttons.append(ADMIN_HOME if admin else HOME)
        await answer_menu(
            message, f"{title}\n\n{body}\n\n{guide}",
            keyboard(*buttons, primary="admin:new" if admin else None),
        )

    @router.callback_query(F.data.regexp(
        r"\Avpn:(?:test|live)_pay:[0-9a-f]{1,16}:[0-9a-f]{1,16}\Z",
    ))
    async def tariff_payment(callback: CallbackQuery) -> None:
        message = callback.message
        user_id = callback.from_user.id
        if (
            payment_billing is None or not isinstance(message, Message)
            or not is_private(message, user_id)
            or callback.data.split(":")[1] != payment_action
        ):
            await callback.answer("Доступ запрещён.", show_alert=True)
            return
        await callback.answer("Готовим ссылку ЮKassa…")
        bot_user = await callback.bot.get_me()
        if not bot_user.username:
            await message.answer("Не удалось подготовить ссылку. Проверьте имя бота в Telegram.")
            return
        _, _, raw_plan, raw_revision = callback.data.split(":")
        plan_id, revision = int(raw_plan, 16), int(raw_revision, 16)
        if not 0 < plan_id < 2**63 or not 0 < revision < 2**63:
            await message.answer("Номер тарифа недоступен. Откройте список тарифов заново.")
            return
        mode = "test" if payment_test else "live"
        order_id = uuid5(
            NAMESPACE_URL,
            f"tudasudavpn:{mode}:{bot_user.id}:{user_id}:{message.message_id}:{plan_id}:{revision}",
        )
        try:
            await store.register(user_id)
            await asyncio.to_thread(
                payment_billing.create_order, order_id, user_id, plan_id, revision,
                f"https://t.me/{bot_user.username}",
            )
            order = await asyncio.to_thread(payment_billing.reconcile, order_id)
        except OrderConflict:
            await message.answer(
                "Заказ недоступен. Откройте актуальный список тарифов.",
                reply_markup=keyboard(("Тарифы", "catalog:0")),
            )
            return
        except PaymentError:
            await message.answer(
                "ЮKassa пока не вернула ссылку. Нажмите ту же кнопку тарифа ещё раз. "
                "Бот проверит текущий заказ.",
            )
            return
        if order["status"] == "pending" and order["checkout_url"]:
            text = (f"Заказ готов к оплате\n\n{order['plan_name']} · "
                    f"{rub_text(order['amount_kopecks'])} ₽\n"
                    "Откройте страницу ЮKassa, чтобы продолжить.")
            await message.answer(
                text, entities=menu_heading(text),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text="Открыть ЮKassa", url=order["checkout_url"], style="primary",
                    ),
                ]]),
                parse_mode=None, protect_content=True,
            )
        elif order["status"] == "paid":
            await message.answer(
                "ЮKassa подтвердила оплату. Проверьте доступ в разделе «Моя подписка».",
                reply_markup=keyboard(("Моя подписка", "subscription")),
            )
        elif order["status"] == "canceled":
            await message.answer(
                "ЮKassa отменила заказ. Для новой попытки снова откройте список тарифов.",
                reply_markup=keyboard(("Тарифы", "catalog:0")),
            )
        else:
            await message.answer(
                "Ссылка пока недоступна. Нажмите ту же кнопку тарифа, чтобы проверить заказ.",
            )

    async def show_plan(message: Message, plan: Plan) -> None:
        visible = "Опубликован" if plan.published else "Скрыт"
        if plan.admin_only:
            visible += " · только администраторы"
        rub = plan.price_kopecks
        rub_label = "не задана" if rub is None else f"{rub // 100}.{rub % 100:02d} ₽"
        target = 0 if plan.published else 1
        test_payment = (
            ((("Контрольная оплата Lava.top", f"lava_pay:{plan.id:x}:{plan.revision:x}"),),)
            if plan.admin_only and plan.published and rub
            else ()
        )
        await answer_menu(
            message,
            f"Тариф #{plan.id}\n{plan.name}\n{plan.duration_days} дн. · {plan.price_stars} ⭐\n"
            f"Статус: {visible}\n\n"
            f"Цена для сайта: {rub_label}",
            keyboard_rows(
                (("Редактировать тариф", f"admin:pe:{plan.id}:{plan.revision}"),
                 ("Изменить цену ₽", f"admin:pr:{plan.id}:{plan.revision}")),
                (("Скрыть" if plan.published else "Опубликовать",
                  f"admin:vis:{plan.id}:{plan.revision}:{target}"),),
                *test_payment,
                (("Все тарифы", "admin:catalog:0"), ADMIN_HOME),
                primary=f"admin:pe:{plan.id}:{plan.revision}",
            ),
        )

    @router.message(Command("plan_create", "plan_edit", "plan_rub"))
    async def change_plan(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        if not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        try:
            command, arguments = (message.text or "").split(maxsplit=1)
            command = command.split("@", 1)[0]
            if command == "/plan_create":
                result = await store.create_plan(
                    actor.id, message.message_id, parse_terms(arguments),
                )
            elif command == "/plan_rub":
                raw_id, raw_revision, raw_price = arguments.split()
                result = await store.set_rub_price(
                    actor.id, positive_id(raw_id), positive_id(raw_revision), parse_rub(raw_price),
                )
            else:
                identity, raw_terms = arguments.split("|", 1)
                plan_id, revision = (positive_id(part) for part in identity.split())
                result = await store.edit_plan(actor.id, plan_id, revision, parse_terms(raw_terms))
        except ValueError:
            await message.answer(
                "Проверьте название, срок (дни) и цену (целое число ⭐). "
                "Откройте карточку тарифа для примера команды.",
                reply_markup=keyboard(("Все тарифы", "admin:catalog:0")),
            )
            return
        except PlanConflict:
            await message.answer(
                "Тариф изменился. Откройте актуальную карточку.",
                reply_markup=keyboard(("Все тарифы", "admin:catalog:0")),
            )
            return
        await show_plan(message, result)

    async def show_subscription(message: Message, user_id: int) -> None:
        subscription = await store.subscription(user_id)
        monthly = (await asyncio.to_thread(lava_billing.monthly_status, user_id)
                   if lava_billing is not None else None)
        monthly_button = ([("Автопродление", "lava_monthly")]
                          if isinstance(monthly, Mapping) else [])
        pending = await pending_fulfillment(store.engine, user_id)
        manual_pending = await ManualGrants(store.engine).pending(user_id)
        notice = "\nОплата подтверждена. Готовим ваш VPN-доступ." if pending else ""
        if manual_pending:
            notice += "\nГотовим доступ по заявке от поддержки."
        if await Trials(store.engine).pending(user_id):
            notice += "\nПробный доступ готовится."
        if subscription is None:
            text = (
                notice.strip() + "\n\nОткройте этот раздел чуть позже, чтобы проверить статус."
                if notice else "У вас пока нет подписки.\n\nВ разделе «Тарифы» можно "
                "посмотреть варианты доступа. Если вы уже оплатили заказ, проверьте "
                "его статус на сайте и убедитесь, что вошли с этого аккаунта Telegram."
            )
            await answer_menu(message, text, keyboard_rows(
                (("Посмотреть тарифы", "catalog:0"),),
                *paired_rows(*monthly_button),
                (HOME, ("Поддержка", "support")), primary="catalog:0",
            ))
            return
        expiry = subscription.expires_at.astimezone(timezone.utc)
        status = "Активна" if subscription.active else "Неактивна"
        guide = (
            "Подготовим данные для подключения. Проверьте этот раздел чуть позже."
            if subscription.active else "Чтобы снова подключиться, посмотрите доступные тарифы."
        )
        buttons = [("Поддержка", "support"), HOME]
        if not subscription.active:
            buttons.insert(0, ("Посмотреть тарифы", "catalog:0"))
        if subscription.active and subscription.has_config and cipher is not None:
            guide = ("Откройте и скопируйте ключ или воспользуйтесь QR-кодом. "
                     "Шаги для вашего устройства есть в разделе «Как подключиться».")
            buttons = [("Показать ключ", "config"), ("Показать QR", "qr"),
                       ("Как подключиться", "instructions"), HOME]
            if subscription_links is not None:
                buttons.insert(0, ("Ссылка подписки", "sub_link"))
                guide = (
                    "Для Happ и других клиентов импортируйте ссылку подписки: "
                    "так приложение получает срок действия и обновления. "
                    "Отдельный ключ и QR создают локальную конфигурацию (LOCAL)."
                )
        if subscription.active and cipher is not None and control_cipher is not None:
            reissues = Reissues(store.engine, control_cipher, cipher)
            changing, revision = await reissues.status(user_id)
            if changing:
                notice += "\nНовый ключ ждёт подтверждения VPN-сервера."
            elif revision is not None:
                buttons.insert(-1, ("Перевыпустить ключ", f"key_reissue:{revision}"))
        buttons[-1:-1] = monthly_button
        main_action = buttons[0]
        await answer_menu(
            message,
            f"Моя подписка\n\n{await Content(store.engine).profile_title()}\n"
            f"Тариф: {subscription.plan_name}\n"
            f"Статус: {status}\nДо {expiry:%d.%m.%Y %H:%M} UTC{notice}\n\n{guide}",
            keyboard_rows(
                (main_action,), *paired_rows(*buttons[1:-1]), (HOME,),
                primary=main_action[1] if main_action[1] != "support" else None,
            ),
        )

    async def send_config(message: Message, user_id: int, *, qr: bool) -> None:
        config = (
            decrypt_vless_config(cipher, await store.active_config(user_id))
            if cipher is not None else None
        )
        if config is None:
            await message.answer(
                "Конфигурация сейчас недоступна. Проверьте статус подписки. "
                "Если подписка активна, а ключ не появился, напишите в поддержку.",
                reply_markup=keyboard(("Моя подписка", "subscription"),
                                      ("Поддержка", "support"), HOME),
            )
            return
        title = await Content(store.engine).profile_title()
        config = branded_vless_uri(config, title)
        if qr:
            data = await asyncio.to_thread(qr_png, config.encode("ascii"))
            await message.answer_photo(
                BufferedInputFile(data, filename="vpn.png"), protect_content=True,
                caption=f"{title}\n\nОткройте этот код на одном устройстве и отсканируйте "
                        "его в VPN-приложении на другом. Храните QR-код у себя.",
            )
        else:
            buttons = keyboard(("Как подключиться", "instructions"), ("Показать QR", "qr"))
            await message.answer(**key_message(config, title, buttons.inline_keyboard))

    @router.callback_query(F.data.regexp(
        r"\Avpn:(?:home|subscription|instructions|support|config|qr|trial|faq|"
        r"news|news:on|news:off|"
        rf"guide:(?:{GUIDE_ROUTE_PATTERN})|"
        r"referral|admin:referrals:[0-9]{1,9}|admin:ref[pc]:[0-9]{1,16}:[0-9a-f]{32}|"
        r"admin:find|admin:p[er]:[0-9]{1,19}:[0-9]{1,19}|"
        r"admin:promo_new|admin:promos:[0-9]{1,9}|"
        r"admin:ps:[A-Z0-9][A-Z0-9-]{2,31}:[0-9a-f]{1,16}:[01]|"
        r"admin:rf:[0-9a-f]{1,16}:[01]|"
        r"admin:nt:(?:payment|ready|reminder|expired|support_reply):[0-9a-f]{1,16}|"
        r"admin:ns:(?:payment|ready|reminder|expired|support_reply):[0-9a-f]{1,16}:[01]|"
        r"admin:d(?:save|cancel):[0-9a-f]{32}|admin:bnew:(?:all|active|inactive)|"
        r"sub_link|sub_link_(?:rotate|confirm):[0-9]{1,19}|"
        r"key_(?:reissue|confirm):[0-9]{1,19}|"
        r"admin|admin:(?:overview|keys|masters|settings|queues)|admin:reviews:[0-9]{1,9}|"
        r"admin:promos|admin:broadcasts|admin:bc(?:go|stop)?:[0-9a-f]{32}|"
        r"admin:trial|admin:notices(?::(?:payment|ready|reminder|expired|support_reply))?|"
        r"admin:finance(?:csv)?:(?:day|week|month)|"
        r"admin:content(?::[a-z_]{1,24})?|"
        r"admin:c[er]:[a-z_]{1,24}:[0-9a-f]{1,16}|"
        r"admin:tr:[0-9a-f]{1,16}:[01]|admin:ta:[0-9a-f]{1,16}:[0-9a-f]{1,16}|"
        r"(?:admin:)?tickets:[0-9]{1,9}|"
        r"ticket_new|ticket_reply:[0-9a-f]{1,16}:[0-9a-f]{1,16}|"
        r"ticket_d(?:save|cancel):[0-9a-f]{32}|admin:expense_new|"
        r"(?:admin:)?ticket:[0-9]{1,19}:[0-9]{1,9}|"
        r"(?:admin:)?tclose:[0-9]{1,19}:[0-9]{1,19}|"
        r"(?:admin:)?catalog:[0-9]{1,9}|admin:new|admin:plan:[0-9]{1,19}|"
        r"admin:(?:vis|apply):[0-9]{1,19}:[0-9]{1,19}:[01]|"
        r"admin:users:[0-9]{1,9}|admin:user:[0-9]{1,16}|"
        r"admin:(?:access|commit):[0-9]{1,16}:[0-9]{1,19}:(?:block|unblock|revoke)|"
        r"admin:grant:[0-9]{1,16}|admin:grant(?:ok|cancel):[0-9a-f]{32}|"
        r"admin:nodes:[0-9]{1,9}|admin:node:[0-9a-f]{32}|"
        r"admin:gp:[0-9a-f]{32}:[0-9]{1,9}|admin:gs:[0-9a-f]{32}:[0-9a-f]{1,16}|"
        r"admin:n(?:m|c|e):[0-9a-f]{32}:[0-9a-f]{1,16})\Z",
    ))
    async def navigate(callback: CallbackQuery) -> None:
        message = callback.message
        user_id = callback.from_user.id
        if not isinstance(message, Message) or not is_private(message, user_id):
            await callback.answer("Откройте бота в личном чате.", show_alert=True)
            return
        action = (callback.data or "").removeprefix("vpn:")
        admin_action = action == "admin" or action.startswith("admin:")
        if admin_action and not can_admin(user_id, message.chat.type, settings.admin_ids):
            await callback.answer("Доступ запрещён.", show_alert=True)
            return
        await callback.answer()

        if action == "home":
            await show_home(message, user_id)
        elif action == "admin":
            await show_admin(message, callback.from_user.first_name)
        elif action == "admin:keys":
            await answer_menu(
                message,
                "🔑 Управление ключами\n\n"
                "Выберите клиента, чтобы выдать, продлить или отозвать доступ. "
                "Незавершённые операции доступны в очередях.",
                keyboard_rows(
                    (("👥 Клиенты", "admin:users:0"), ("🔎 Поиск", "admin:find")),
                    (("На проверке", "admin:reviews:0"), ("Очереди", "admin:queues")),
                    (ADMIN_HOME,),
                ),
            )
        elif action == "admin:masters":
            await answer_menu(
                message, "🧑‍💻 Мастера\n\nВыберите действие. Изменения требуют подтверждения.",
                keyboard_rows(
                    (("Создать тариф", "admin:new"), ("Создать промокод", "admin:promo_new")),
                    (("Выдать доступ", "admin:find"), ("Добавить расход", "admin:expense_new")),
                    (("Создать рассылку", "admin:broadcasts"),),
                    (ADMIN_HOME,),
                ),
            )
        elif action == "admin:settings":
            await answer_menu(
                message, "⚙️ Настройки\n\nУправляйте содержимым бота и правилами доступа.",
                keyboard_rows(
                    (("Редактор бота", "admin:content"), ("Пробный доступ", "admin:trial")),
                    (("Приглашения", "admin:referrals:0"), ("Уведомления", "admin:notices")),
                    (ADMIN_HOME,),
                ),
            )
        elif action == "referral":
            service = Referrals(store.engine, test_mode=payment_test)
            await store.register(user_id)
            invited, approved, delivered, _ = await service.stats(user_id)
            text = (f"Пригласить друга\n\nПриглашено: {invited}\nОдобрено бонусов: {approved}\n"
                    f"Выдано бонусов: {delivered}")
            try:
                code = await service.code(user_id, settings.admin_ids)
                bot_user = await callback.bot.get_me()
                if not bot_user.username:
                    raise ReferralConflict
                text += f"\n\nhttps://t.me/{bot_user.username}?start=r_{code}"
                text += ("\n\nОтправьте эту ссылку другу. Бонус можно получить после "
                         "оплаты и проверки его заказа. Здесь можно следить за статусом.")
            except ReferralConflict:
                text += "\nНовые приглашения сейчас недоступны."
            await answer_menu(message, text, keyboard(HOME))
        elif action.startswith("admin:referrals:"):
            await show_referrals(message, int(action.rsplit(":", 1)[1]))
        elif action.startswith(("admin:refp:", "admin:refc:")):
            _, mode, raw_id, raw_order = action.split(":")
            if mode == "refp":
                await message.answer(
                    f"Одобрить бонус за пользователя {raw_id}?\n"
                    "Условия заказа проверяются повторно. Деньги не начисляются.",
                    reply_markup=keyboard(
                        ("Подтвердить", f"admin:refc:{raw_id}:{raw_order}"),
                        ("Отмена", "admin:referrals:0"),
                    ),
                )
            else:
                try:
                    await Referrals(store.engine, test_mode=payment_test).approve(
                        user_id, int(raw_id), UUID(hex=raw_order), settings.admin_ids,
                    )
                    await message.answer(
                        "Бонус поставлен в очередь. Выдача после проверки платежа и узла.",
                        reply_markup=keyboard(("Партнёрская программа", "admin:referrals:0")),
                    )
                except ReferralConflict:
                    await message.answer("Заказ не подходит или бонус уже обработан.")
        elif action == "admin:promos" or action.startswith("admin:promos:"):
            page = 0 if action == "admin:promos" else int(action.rsplit(":", 1)[1])
            await show_promos(message, page)
        elif action == "admin:promo_new":
            await start_input(message, user_id, "promo_new", "promo_code", {})
        elif action.startswith("admin:ps:"):
            _, _, code, raw_revision, target = action.split(":")
            row = await Promotions(store.engine).get(code)
            revision = int(raw_revision, 16)
            if row is None or row["revision"] != revision or row["enabled"] == (target == "1"):
                await message.answer("Промокод изменился. Откройте список заново.",
                                     reply_markup=keyboard(("Промокоды", "admin:promos")))
            else:
                draft = await admin_drafts().begin(user_id, "promo_state", "confirm", {
                    "promo_code": code, "revision": revision, "enabled": target == "1",
                })
                await input_preview(message, draft)
        elif action.startswith("admin:rf:"):
            _, _, raw_revision, target = action.split(":")
            revision = int(raw_revision, 16)
            rule = await Referrals(store.engine, test_mode=payment_test).rule()
            if revision != (rule["revision"] if rule else 0):
                await message.answer("Настройки изменились. Откройте раздел заново.",
                                     reply_markup=keyboard(("Партнёрская программа",
                                                           "admin:referrals:0")))
            elif target == "1":
                draft = await admin_drafts().begin(user_id, "ref_rule", "select", {
                    "revision": revision, "enabled": True,
                })
                await grant_plans(message, draft, 0)
            elif rule and rule["enabled"]:
                draft = await admin_drafts().begin(user_id, "ref_rule", "confirm", {
                    "revision": revision, "enabled": False,
                })
                await input_preview(message, draft)
            else:
                await show_referrals(message)
        elif action == "admin:content":
            buttons = [(label, f"admin:content:{key}") for key, label in CONTENT_LABELS.items()]
            await answer_menu(
                message,
                "Редактор бота\n\nВыберите экран, чтобы посмотреть текст или изменить его. "
                "Здесь же можно заменить фото приветствия и названия кнопок.",
                keyboard_rows(*paired_rows(*buttons), (ADMIN_HOME,)),
            )
        elif action.startswith("admin:content:"):
            await show_content(message, action.rsplit(":", 1)[1])
        elif action.startswith(("admin:ce:", "admin:cr:")):
            _, mode, key, raw_revision = action.split(":")
            if key not in CONTENT_LABELS:
                await message.answer("Элемент редактора недоступен.")
                return
            revision = int(raw_revision, 16)
            rows = await Content(store.engine).read(key)
            if revision != (rows.get(key) or {}).get("revision", 0):
                await message.answer("Настройки изменились. Откройте редактор заново.",
                                     reply_markup=keyboard(("Редактор бота", "admin:content")))
                return
            data = {"content_key": key, "revision": revision}
            if mode == "ce":
                step = "content_photo" if key == "photo" else "content_value"
                await start_input(message, user_id, "content", step, data)
            else:
                data["content_value"] = None
                draft = await admin_drafts().begin(user_id, "content", "confirm", data)
                await input_preview(message, draft)
        elif action.startswith("admin:ta:"):
            _, _, raw_id, raw_revision = action.split(":")
            try:
                ticket_id, revision = int(raw_id, 16), int(raw_revision, 16)
                if not 1 <= ticket_id < 2**63 or not 1 <= revision < 2**63:
                    raise TicketConflict
                ticket, _ = await Support(store.engine).card(ticket_id, None, 0, 1)
                if ticket["closed_at"] is not None or ticket["revision"] != revision:
                    raise TicketConflict
                await start_input(message, user_id, "ticket_reply", "ticket_body", {
                    "ticket_id": ticket_id, "revision": revision,
                })
            except TicketConflict:
                await message.answer("Обращение изменилось. Откройте его заново.",
                                     reply_markup=keyboard(("Обращения", "admin:tickets:0")))
        elif action == "ticket_new":
            await store.register(user_id)
            await start_input(message, user_id, "customer_open", "customer_title", {})
        elif action.startswith("ticket_reply:"):
            _, raw_id, raw_revision = action.split(":")
            try:
                ticket_id, revision = int(raw_id, 16), int(raw_revision, 16)
                if not 1 <= ticket_id < 2**63 or not 1 <= revision < 2**63:
                    raise TicketConflict
                ticket, _ = await Support(store.engine).card(ticket_id, user_id, 0, 1)
                if ticket["closed_at"] is not None or ticket["revision"] != revision:
                    raise TicketConflict
                await start_input(message, user_id, "customer_reply", "customer_body", {
                    "ticket_id": ticket_id, "revision": revision,
                })
            except TicketConflict:
                await message.answer("Обращение недоступно или изменилось.",
                                     reply_markup=keyboard(("Мои обращения", "tickets:0")))
        elif action.startswith(("ticket_dsave:", "ticket_dcancel:")):
            mode, raw_id = action.split(":")
            draft_id = UUID(hex=raw_id)
            try:
                row = await admin_drafts().read(user_id, draft_id, "confirm")
                if row is None or row["kind"] not in CUSTOMER_DRAFTS:
                    raise DraftConflict
                if mode == "ticket_dcancel":
                    await admin_drafts().cancel(user_id, draft_id)
                    await show_tickets(message, user_id, 0, admin=False)
                else:
                    ticket_id = await admin_drafts().finish(
                        user_id, draft_id, apply_customer_input,
                    )
                    await show_ticket(message, user_id, ticket_id, 0, admin=False)
            except (DraftConflict, TicketConflict):
                await message.answer(
                    "Запрос устарел или уже обработан. Проверьте свои обращения.",
                    reply_markup=keyboard(("Мои обращения", "tickets:0")),
                )
        elif action == "admin:expense_new":
            await start_input(message, user_id, "expense", "expense_date", {})
        elif action.startswith(("tickets:", "admin:tickets:")):
            await show_tickets(message, user_id, int(action.rsplit(":", 1)[1]), admin=admin_action)
        elif action.startswith(("ticket:", "admin:ticket:", "tclose:", "admin:tclose:")):
            route, raw_id, suffix = action.removeprefix("admin:").split(":")
            try:
                ticket_id = positive_id(raw_id)
                if route == "tclose":
                    await Support(store.engine).close(
                        user_id, ticket_id, positive_id(suffix), admin=admin_action,
                    )
                await show_ticket(
                    message, user_id, ticket_id, int(suffix) if route == "ticket" else 0,
                    admin=admin_action,
                )
            except (TicketConflict, ValueError):
                await message.answer("Обращение недоступно или уже изменилось.")
        elif action.startswith(("admin:finance:", "admin:financecsv:")):
            period = action.rsplit(":", 1)[1]
            report = await Finance(store.engine, test_mode=payment_test).report(period)
            if action.startswith("admin:financecsv:"):
                await message.answer_document(
                    BufferedInputFile(report.csv_bytes(), filename=f"finance-{period}.csv"),
                    protect_content=True,
                )
                return
            await answer_menu(
                message,
                f"Финансы {'тестового' if payment_test else 'боевого'} контура · "
                f"{PERIOD_LABELS[period]}\n"
                f"С {report.start:%d.%m.%Y %H:%M} по {report.end:%d.%m.%Y %H:%M} UTC\n\n"
                f"Оплаты: {signed_rub(report.gross)} ₽ ({report.payments})\n"
                f"Возвраты: {signed_rub(report.refunds)} ₽\n"
                f"Учтённые расходы: {signed_rub(report.expenses)} ₽\n"
                f"Остаток после возвратов и учтённых расходов: "
                f"{signed_rub(report.operating_balance)} ₽\n\n"
                f"Оплатили из новых пользователей: {report.converted} из {report.registrations}\n"
                f"Повторно купили из покупателей прошлого периода: "
                f"{report.returning_buyers} из {report.prior_buyers}",
                keyboard_rows(
                    tuple((label, f"admin:finance:{key}") for key, label in PERIOD_LABELS.items()),
                    (("Добавить расход", "admin:expense_new"),
                     ("Экспорт CSV", f"admin:financecsv:{period}")),
                    (ADMIN_HOME,), primary=f"admin:finance:{period}",
                ),
            )
        elif action == "trial":
            try:
                result = await Trials(store.engine).request(user_id)
                text = {
                    "pending": "Готовим пробный доступ. Когда ключ будет готов, "
                               "он появится в разделе «Моя подписка».",
                    "used": "Пробный доступ для этого аккаунта уже выдан. "
                            "Проверьте его срок в разделе «Моя подписка».",
                    "review": "Заявка на пробный доступ на проверке. "
                              "Если у вас есть вопрос о заявке, напишите в поддержку.",
                }[result]
            except TrialConflict:
                text = ("Пробный доступ для этого аккаунта сейчас недоступен. "
                        "Если вы считаете, что это ошибка, напишите в поддержку.")
            await answer_menu(message, text, keyboard_rows(
                (("Моя подписка", "subscription"),),
                (HOME, ("Поддержка", "support")), primary="subscription",
            ))
        elif action == "admin:trial":
            await show_trial_settings(message)
        elif action.startswith("admin:tr:"):
            _, _, raw_revision, target = action.split(":")
            revision = int(raw_revision, 16)
            rule = await Trials(store.engine).rule()
            if rule is None or rule["revision"] != revision:
                await message.answer("Настройки изменились. Откройте раздел заново.",
                                     reply_markup=keyboard(("Пробный доступ", "admin:trial")))
            elif target == "1":
                draft = await admin_drafts().begin(user_id, "trial_rule", "select", {
                    "revision": revision, "enabled": True,
                })
                await grant_plans(message, draft, 0)
            elif rule["enabled"]:
                draft = await admin_drafts().begin(user_id, "trial_rule", "confirm", {
                    "revision": revision, "enabled": False,
                })
                await input_preview(message, draft)
            else:
                await show_trial_settings(message)
        elif action == "news":
            await answer_menu(
                message,
                "Новости и предложения\n\n"
                "Подпишитесь, если хотите получать новости сервиса и предложения в этом чате. "
                "Изменить выбор можно здесь в любой момент.",
                keyboard_rows((("Подписаться", "news:on"), ("Отписаться", "news:off")),
                              (HOME,), primary="news:on"),
            )
        elif action in {"news:on", "news:off"}:
            enabled = action == "news:on"
            await broadcasts().consent(user_id, enabled)
            await message.answer("Готово! Будем присылать новости в этот чат."
                                 if enabled else "Готово. Вы отписались от новостей.",
                                 reply_markup=keyboard(HOME))
        elif action == "admin:notices":
            choices = [(LABELS[row["kind"]], f'admin:notices:{row["kind"]}')
                       for row in await Notices(store.engine).list_rules()]
            await answer_menu(
                message,
                "Служебные уведомления\n\nВыберите событие, чтобы посмотреть сообщение "
                "и настройки его отправки.",
                keyboard_rows(*paired_rows(*choices), (ADMIN_HOME,)),
            )
        elif action.startswith("admin:notices:"):
            await show_notice(message, action.rsplit(":", 1)[1])
        elif action.startswith(("admin:nt:", "admin:ns:")):
            _, mode, kind, raw_revision, *target = action.split(":")
            revision = int(raw_revision, 16)
            row = next((item for item in await Notices(store.engine).list_rules()
                        if item["kind"] == kind), None)
            if row is None or row["revision"] != revision:
                await message.answer("Настройки изменились. Откройте уведомление заново.",
                                     reply_markup=keyboard(("Уведомления", "admin:notices")))
            else:
                data = {"notice_kind": kind, "revision": revision, "enabled": row["enabled"],
                        "notice_hours": row["offset_hours"], "notice_body": row["body"]}
                if mode == "nt":
                    await start_input(message, user_id, "notice", "notice_hours", data)
                else:
                    data["enabled"] = target[0] == "1"
                    draft = await admin_drafts().begin(user_id, "notice", "confirm", data)
                    await input_preview(message, draft)
        elif action == "admin:broadcasts":
            recent = await broadcasts().recent(user_id)
            buttons = [(f"{item.segment} · {item.status}", f"admin:bc:{item.id.hex}")
                       for item in recent]
            audiences = [
                (f"➕ {label}", f"admin:bnew:{segment}") for segment, label in SEGMENTS.items()
            ]
            await answer_menu(
                message,
                "Рассылки\nВыберите аудиторию новой рассылки.\n"
                "Отправка только после подтверждения.",
                keyboard_rows(*paired_rows(*audiences), *((button,) for button in buttons),
                              (ADMIN_HOME,)),
            )
        elif action.startswith(("admin:bc:", "admin:bcgo:", "admin:bcstop:")):
            _, mode, raw_id = action.split(":")
            campaign_id = UUID(hex=raw_id)
            try:
                if mode != "bc":
                    await broadcasts().change(
                        user_id, campaign_id, "confirm" if mode == "bcgo" else "cancel",
                    )
                await show_broadcast(message, user_id, campaign_id)
            except BroadcastConflict:
                await message.answer("Рассылка недоступна или срок подтверждения истёк.",
                                     reply_markup=keyboard(("Рассылки", "admin:broadcasts")))
        elif action == "admin:overview":
            overview = await dashboard(
                store.engine, test_mode=payment_test, freshness=node_freshness,
            )
            await answer_menu(
                message,
                f"📊 Статистика\n\nПользователи: {overview.users}\n"
                f"Опубликованные тарифы: {overview.published_plans}\n"
                f"Активные подписки: {overview.active}\n"
                f"Истекшие подписки: {overview.expired}\n"
                f"Выручка сегодня: {display_rub(overview.today_gross)} ₽\n"
                f"Выручка за месяц: {display_rub(overview.month_gross)} ₽\n"
                f"Серверы на связи: {overview.healthy_nodes}/{overview.total_nodes}\n"
                "Выручка до возвратов · UTC",
                keyboard_rows(
                    (("Финансы", "admin:finance:day"), ("Клиенты", "admin:users:0")),
                    (("Очереди", "admin:queues"), ("VPN-серверы", "admin:nodes:0")),
                    (ADMIN_HOME,),
                ),
            )
        elif action == "admin:queues":
            await show_queues(message)
        elif action.startswith("admin:reviews:"):
            await show_reviews(message, int(action.rsplit(":", 1)[1]))
        elif action.startswith(("catalog:", "admin:catalog:")):
            await show_plans(
                message, int(action.rsplit(":", 1)[1]), admin=admin_action, user_id=user_id,
            )
        elif action.startswith("admin:nodes:"):
            await show_nodes(message, int(action.rsplit(":", 1)[1]))
        elif action.startswith("admin:node:"):
            await show_node(message, UUID(hex=action.rsplit(":", 1)[1]))
        elif action.startswith("admin:ne:"):
            _, _, raw_id, raw_revision = action.split(":")
            node_id = UUID(hex=raw_id)
            revision = int(raw_revision, 16)
            card = await node_admin().card(node_id)
            if card is None or card.revision != revision:
                await message.answer("Настройки изменились. Откройте актуальную карточку.",
                                     reply_markup=keyboard(("Серверы", "admin:nodes:0")))
            else:
                await start_input(message, user_id, "node_edit", "node_label", {
                    "node_id": raw_id, "revision": revision, "node_label": card.label,
                    "node_capacity": card.capacity,
                })
        elif action.startswith(("admin:nm:", "admin:nc:")):
            _, mode, raw_id, raw_revision = action.split(":")
            node_id, revision = UUID(hex=raw_id), int(raw_revision, 16)
            try:
                if not 1 <= revision <= 2**63 - 1:
                    raise NodeConflict
                card = await node_admin().card(node_id)
                if card is None or card.revision != revision:
                    raise NodeConflict
                if mode == "nm":
                    prompt = ("Возобновить приём?" if card.maintenance else
                              "Остановить приём новых ключей? Действующие сохранятся.")
                    await message.answer(
                        prompt, reply_markup=keyboard(
                            ("Подтвердить", f"admin:nc:{raw_id}:{raw_revision}"),
                            ("Отмена", f"admin:node:{raw_id}"),
                        ),
                    )
                else:
                    await node_admin().maintenance(
                        user_id, node_id, revision, not card.maintenance,
                    )
                    await show_node(message, node_id)
            except NodeConflict:
                await message.answer("Настройки изменились. Откройте актуальную карточку.",
                                     reply_markup=keyboard(("Сервер", f"admin:node:{raw_id}")))
        elif action.startswith("admin:grant:"):
            target = int(action.rsplit(":", 1)[1])
            card = await customer_admin().card(target)
            if (card is None or card.customer.blocked or card.pending_revocation
                    or target in settings.admin_ids):
                await message.answer("Ручная выдача недоступна.")
            else:
                row = await admin_drafts().begin(
                    user_id, "grant", "select", {
                        "target": target, "revision": card.customer.access_revision,
                    },
                )
                await grant_plans(message, row, 0)
        elif action.startswith(("admin:gp:", "admin:gs:")):
            _, mode, raw_draft, value = action.split(":")
            try:
                row = await admin_drafts().read(user_id, UUID(hex=raw_draft), "select")
                if row is None or row["kind"] not in {"grant", "ref_rule", "trial_rule"}:
                    raise DraftConflict
                if mode == "gp":
                    await grant_plans(message, row, int(value))
                else:
                    plan_id = int(value, 16)
                    if not 1 <= plan_id <= 2**63 - 1:
                        raise DraftConflict
                    plan = await store.plan(plan_id)
                    if plan is None or (row["kind"] != "grant"
                                        and (not plan.published or plan.admin_only)):
                        raise DraftConflict
                    data = dict(row["data"])
                    if row["kind"] in {"ref_rule", "trial_rule"}:
                        data.update(plan_id=plan.id, plan_name=plan.name)
                        step = "ref_days" if row["kind"] == "ref_rule" else "trial_days"
                    else:
                        data.update(plan_id=plan.id, plan_revision=plan.revision,
                                    default_days=plan.duration_days, grant_days=plan.duration_days)
                        step = "grant_days"
                    updated = await admin_drafts().advance(row, step, data)
                    await ask_input(message, updated, f"{plan.name}\n")
            except (DraftConflict, ValueError):
                await message.answer("Запрос устарел. Откройте нужный раздел заново.",
                                     reply_markup=ADMIN_MENU)
        elif action.startswith("admin:grantok:"):
            try:
                request = await ManualGrants(store.engine).confirm(
                    user_id, UUID(hex=action.rsplit(":", 1)[1]),
                    protected_ids=settings.admin_ids,
                )
                await message.answer(
                    "Запрос сохранён. Подписка изменится после подтверждения сервера.",
                    reply_markup=keyboard(("Карточка", f"admin:user:{request['user_id']}")),
                )
            except GrantConflict:
                await message.answer("Запрос устарел или недоступен. Создайте новый.")
        elif action.startswith("admin:grantcancel:"):
            try:
                target = await ManualGrants(store.engine).cancel(
                    user_id, UUID(hex=action.rsplit(":", 1)[1]),
                )
                await message.answer(
                    "Ручная выдача отменена.",
                    reply_markup=keyboard(("Карточка", f"admin:user:{target}")),
                )
            except GrantConflict:
                await message.answer("Запрос недоступен или уже подтверждён.")
        elif action.startswith("admin:users:"):
            await show_customers(message, int(action.rsplit(":", 1)[1]))
        elif action.startswith("admin:user:"):
            await show_customer(message, int(action.rsplit(":", 1)[1]))
        elif action.startswith(("admin:access:", "admin:commit:")):
            _, mode, raw_id, raw_rev, operation = action.split(":")
            target = int(raw_id)
            try:
                revision = positive_id(raw_rev)
                if target in settings.admin_ids:
                    raise AccessConflict("Cannot change administrator access")
                if mode == "access":
                    card = await customer_admin().card(target)
                    if card is None or card.customer.access_revision != revision:
                        raise AccessConflict("Stale card")
                    labels = {"block": "Заблокировать и отозвать ключ",
                              "unblock": "Разблокировать без восстановления ключа",
                              "revoke": "Отозвать ключ"}
                    confirm = f"admin:commit:{target}:{revision}:{operation}"
                    await message.answer(
                        f"{labels[operation]} пользователя {target}?",
                        reply_markup=keyboard(
                            ("Подтвердить", confirm),
                            ("Отмена", f"admin:user:{target}"),
                            primary=confirm if operation == "unblock" else None,
                            danger=confirm if operation in {"block", "revoke"} else None,
                        ),
                    )
                else:
                    await customer_admin().change(user_id, target, revision, operation)
                    await show_customer(message, target)
            except (ValueError, AccessConflict):
                await message.answer(
                    "Действие недоступно или карточка устарела. Проверьте конфигурацию.",
                    reply_markup=keyboard(("Открыть карточку", f"admin:user:{target}")),
                )
        elif action == "admin:new":
            await start_input(message, user_id, "plan_new", "name", {})
        elif action == "admin:find":
            await start_input(message, user_id, "user_search", "user", {})
        elif action.startswith("admin:bnew:"):
            segment = action.rsplit(":", 1)[1]
            await start_input(message, user_id, "broadcast", "body", {"segment": segment})
        elif action.startswith(("admin:pe:", "admin:pr:")):
            _, mode, raw_id, raw_revision = action.split(":")
            try:
                plan = await store.plan(positive_id(raw_id))
                if plan is None or plan.revision != positive_id(raw_revision):
                    raise PlanConflict
                data = {"plan_id": plan.id, "revision": plan.revision,
                        "name": plan.name, "days": plan.duration_days, "stars": plan.price_stars}
                await start_input(
                    message, user_id, "plan_edit" if mode == "pe" else "plan_rub",
                    "name" if mode == "pe" else "rub", data,
                )
            except (ValueError, PlanConflict):
                await message.answer("Тариф изменился. Откройте актуальную карточку.",
                                     reply_markup=keyboard(("Все тарифы", "admin:catalog:0")))
        elif action.startswith(("admin:dsave:", "admin:dcancel:")):
            _, mode, raw_id = action.split(":")
            draft_id = UUID(hex=raw_id)
            if mode == "dcancel":
                await admin_drafts().cancel(user_id, draft_id)
                await message.answer("Изменения отменены.", reply_markup=ADMIN_MENU)
            else:
                try:
                    result = await admin_drafts().finish(user_id, draft_id, apply_input)
                    if isinstance(result, UUID):
                        await show_node(message, result)
                    elif result == "promos":
                        await show_promos(message)
                    elif result == "referrals":
                        await show_referrals(message)
                    elif result == "trial":
                        await show_trial_settings(message)
                    elif isinstance(result, str) and result.startswith("expense:"):
                        await message.answer(
                            f"Расход №{result.split(':', 1)[1]} записан.",
                            reply_markup=keyboard(("Финансы", "admin:finance:day"), ADMIN_HOME),
                        )
                    elif isinstance(result, str) and result.startswith("content:"):
                        await show_content(message, result.split(":", 1)[1])
                    elif isinstance(result, str) and result.startswith("ticket:"):
                        await show_ticket(
                            message, user_id, int(result.split(":", 1)[1]), 0, admin=True,
                        )
                    elif isinstance(result, str) and result.startswith("notice:"):
                        await show_notice(message, result.split(":", 1)[1])
                    else:
                        await show_plan(message, result)
                except (DraftConflict, PlanConflict, NodeConflict, NoticeConflict,
                        ReferralConflict, TrialConflict, ContentConflict, TicketConflict,
                        ValueError):
                    await message.answer(
                        "Черновик устарел или уже обработан. Откройте актуальную карточку.",
                        reply_markup=ADMIN_MENU,
                    )
        elif action.startswith(("admin:plan:", "admin:vis:", "admin:apply:")):
            try:
                parts = action.split(":")
                plan_id = positive_id(parts[2])
                plan = await store.plan(plan_id)
                if plan is None:
                    raise PlanConflict
                if parts[1] == "plan":
                    await show_plan(message, plan)
                else:
                    revision = positive_id(parts[3])
                    published = parts[4] == "1"
                    if plan.revision != revision:
                        raise PlanConflict
                    if parts[1] == "vis":
                        verb = "Опубликовать" if published else "Скрыть"
                        await message.answer(
                            f"{verb} тариф #{plan.id} «{plan.name}»?",
                            reply_markup=keyboard(
                                ("Подтвердить", f"admin:apply:{plan_id}:{revision}:{parts[4]}"),
                                ("Отмена", f"admin:plan:{plan_id}"),
                            ),
                        )
                    else:
                        updated = await store.set_plan_visibility(
                            user_id, plan_id, revision, published,
                        )
                        await show_plan(message, updated)
            except (ValueError, PlanConflict):
                await message.answer(
                    "Тариф изменился или не найден. Откройте актуальную карточку.",
                    reply_markup=keyboard(("Все тарифы", "admin:catalog:0")),
                )
        elif action == "subscription":
            await show_subscription(message, user_id)
        elif action.startswith("sub_link_rotate:"):
            revision = action.rsplit(":", 1)[1]
            await message.answer(
                "Заменить ссылку подписки?\n\nПосле замены старая ссылка перестанет "
                "обновлять профиль. Добавьте новую ссылку на каждом устройстве, "
                "где используется подписка.",
                reply_markup=keyboard_rows(
                    (("Заменить ссылку", f"sub_link_confirm:{revision}"),
                     ("К подписке", "subscription")),
                    danger=f"sub_link_confirm:{revision}",
                ),
            )
        elif action == "sub_link" or action.startswith("sub_link_confirm:"):
            try:
                if subscription_links is None:
                    raise LinkConflict
                revision = (positive_id(action.rsplit(":", 1)[1])
                            if action.startswith("sub_link_confirm:") else None)
                link = await subscription_links.get_or_issue(user_id, rotate_revision=revision)
            except (LinkConflict, ValueError):
                await message.answer(
                    "Ссылка подписки сейчас недоступна. Проверьте статус подписки. "
                    "Если она активна, ключ или QR-код можно взять там же.",
                    reply_markup=keyboard(("К подписке", "subscription")),
                )
                return
            actions = keyboard(("Заменить ссылку", f"sub_link_rotate:{link.revision}"),
                               ("К подписке", "subscription"))
            await message.answer(
                f"{await Content(store.engine).profile_title()}\n\n"
                "Личная ссылка подписки\n\nНажмите «Скопировать ссылку» и добавьте её "
                "в Happ или другое VPN-приложение именно как подписку. "
                "Срок действия обновляется при обновлении профиля. "
                "Храните ссылку у себя. Если она попала "
                "к другому человеку, замените её здесь.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Скопировать ссылку", style="primary",
                                          copy_text=CopyTextButton(text=link.url))],
                    *actions.inline_keyboard,
                ]),
                protect_content=True,
            )
        elif action.startswith("key_reissue:"):
            revision = action.rsplit(":", 1)[1]
            await message.answer(
                "Перевыпустить ключ?\n\nПосле замены старый ключ перестанет открывать "
                "новые подключения. Когда новый ключ появится в подписке, добавьте его "
                "на устройствах, где вы пользовались старым.",
                reply_markup=keyboard_rows(
                    (("Перевыпустить", f"key_confirm:{revision}"), ("К подписке", "subscription")),
                    danger=f"key_confirm:{revision}",
                ),
            )
        elif action.startswith("key_confirm:"):
            try:
                if cipher is None or control_cipher is None:
                    raise ReissueConflict
                revision = positive_id(action.rsplit(":", 1)[1])
                await Reissues(store.engine, control_cipher, cipher).prepare(user_id, revision)
            except (ReissueConflict, ValueError):
                await message.answer(
                    "Ключ сейчас нельзя перевыпустить. Откройте актуальную подписку.",
                    reply_markup=keyboard(("К подписке", "subscription")),
                )
                return
            await show_subscription(message, user_id)
        elif action in {"config", "qr"}:
            await send_config(message, user_id, qr=action == "qr")
        elif action == "support":
            contact = await store.support_contact()
            text = (
                "Поддержка\n\nПоможем разобраться с подключением, подпиской и оплатой. "
                "Создайте обращение и кратко опишите, что произошло. Если VPN не "
                "подключается, добавьте модель устройства, название приложения и текст ошибки.\n\n"
                "Ответ появится в разделе «Мои обращения». Пароли, ключи VPN, "
                "QR-коды и данные карты отправлять не нужно."
            )
            if contact:
                text += f"\n\nКонтакт поддержки\n{contact}"
            await answer_menu(message, text, keyboard_rows(
                (("Создать обращение", "ticket_new"),),
                (HOME, ("Мои обращения", "tickets:0")), primary="ticket_new",
            ))
        elif action == "instructions":
            rows = await Content(store.engine).read("instructions")
            text = value_or(rows, "instructions", INSTRUCTIONS)
            await answer_menu(
                message, text,
                keyboard_rows(
                    *(tuple(guide_button(key) for key in row) for row in DEVICE_GUIDE_ROWS),
                    (("🔑 Моя подписка", "subscription"),),
                    (HOME, ("Помощь", "support")),
                    primary="subscription",
                ),
            )
        elif action.startswith("guide:"):
            key = "guide_" + action.split(":", 1)[1]
            rows = await Content(store.engine).read(key)
            text = value_or(rows, key, GUIDES[key][1])
            button_rows = []
            if key == "guide_router":
                button_rows.extend(paired_rows(*(guide_button(router) for router in ROUTER_GUIDES)))
            else:
                button_rows.append((("🔑 Показать ключ", "config"),))
            button_rows.extend([
                (("Моя подписка", "subscription"), ("Помощь", "support")),
                (("‹ Все устройства", "instructions"),),
            ])
            if key in ROUTER_GUIDES:
                button_rows.insert(-1, (("‹ Все роутеры", "guide:router"),))
            await answer_menu(message, text, keyboard_rows(*button_rows, primary="config"))
        elif action == "faq":
            rows = await Content(store.engine).read("faq")
            await answer_menu(
                message,
                value_or(rows, "faq", FAQ),
                keyboard_rows(
                    (("Как подключиться", "instructions"),),
                    (("Моя подписка", "subscription"), ("Поддержка", "support")),
                    (HOME,), primary="instructions",
                ),
            )

    return router


async def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("tudasudavpn.lava_diagnostics").setLevel(logging.INFO)
    load_dotenv()
    settings = Settings.from_env(os.environ)
    config_key = os.environ.get("VPN_CONFIG_KEY", "").strip()
    cipher = Fernet(config_key.encode("ascii")) if config_key else None
    engine = create_async_engine(
        os.environ["DATABASE_URL"], pool_pre_ping=True, hide_parameters=True,
    )
    payment_billing = None
    lava_billing = None
    try:
        payment_test = payment_test_mode()
        mode = "TEST" if payment_test else "LIVE"
        selected_provider = new_order_provider()
        if (selected_provider == "yookassa"
                and os.environ.get(f"BOT_YOOKASSA_{mode}") == "1"
                and os.environ.get(f"YOOKASSA_{mode}_ENABLED") == "1"):
            payment_billing = billing_from_env()
        lava_admin_only = os.environ.get("BOT_LAVA_ADMIN_SMOKE") == "1"
        lava_checkout_enabled = os.environ.get("BOT_LAVA_LIVE") == "1" or lava_admin_only
        if selected_provider == "lava_top" and not payment_test:
            lava_billing = lava_from_env()
        dispatcher = Dispatcher()
        control_key = os.environ.get("CONTROL_ENCRYPTION_KEY", "").strip()
        control_cipher = Fernet(control_key) if control_key else None
        freshness = int(os.environ.get("VPN_NODE_FRESHNESS_SECONDS", "120"))
        if not 1 <= freshness <= 3600:
            raise ValueError("Invalid node freshness threshold")
        link_origin = os.environ.get("VPN_SUBSCRIPTION_ORIGIN", "").strip()
        subscription_links = (
            SubscriptionLinks(engine, Fernet(os.environ["VPN_SUBSCRIPTION_LINK_KEY"]), link_origin)
            if link_origin else None
        )
        dispatcher.include_router(
            build_router(settings, BotStore(engine), cipher, control_cipher, freshness,
                         subscription_links,
                         test_billing=payment_billing if payment_test else None,
                         live_billing=payment_billing if not payment_test else None,
                         payment_test=payment_test, lava_billing=lava_billing,
                         lava_admin_only=lava_admin_only,
                         lava_checkout_enabled=lava_checkout_enabled),
        )
        async with Bot(token=settings.bot_token) as bot:
            await dispatcher.start_polling(
                bot,
                close_bot_session=False,
                allowed_updates=dispatcher.resolve_used_update_types(),
            )
    finally:
        if payment_billing is not None:
            payment_billing.provider.http.close()
            payment_billing.engine.dispose()
        if lava_billing is not None:
            lava_billing.http.close()
            lava_billing.engine.dispose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
