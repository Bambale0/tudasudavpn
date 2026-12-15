import asyncio
import os
from datetime import timezone
from io import BytesIO

import qrcode
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from qrcode.image.pure import PyPNGImage
from sqlalchemy.ext.asyncio import create_async_engine

from tudasudavpn.bot_store import BotStore
from tudasudavpn.config import Settings, can_admin

PAGE_SIZE = 8


def keyboard(*buttons: tuple[str, str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"vpn:{action}")]
        for label, action in buttons
    ])


HOME = ("Главное меню", "home")
ADMIN_HOME = ("Админ-меню", "admin")
USER_MENU = keyboard(
    ("Тарифы", "catalog:0"),
    ("Моя подписка", "subscription"),
    ("Как подключиться", "instructions"),
    ("Поддержка", "support"),
)
ADMIN_MENU = keyboard(
    ("Сводка", "admin:overview"),
    ("Все тарифы", "admin:catalog:0"),
    HOME,
)


def is_private(message: Message, user_id: int) -> bool:
    return message.chat.type == "private" and message.chat.id == user_id


def qr_png(config: bytes) -> bytes:
    image = qrcode.make(config, image_factory=PyPNGImage)
    with BytesIO() as data:
        image.save(data)
        return data.getvalue()


def build_router(settings: Settings, store: BotStore, cipher: Fernet | None = None) -> Router:
    router = Router()

    async def show_home(message: Message, user_id: int) -> None:
        await store.register(user_id)
        await message.answer("tuda suda VPN", reply_markup=USER_MENU)

    @router.message(CommandStart())
    async def start(message: Message) -> None:
        actor = message.from_user
        if actor is not None and is_private(message, actor.id):
            await show_home(message, actor.id)

    @router.message(Command("admin"))
    async def admin(message: Message) -> None:
        actor = message.from_user
        if actor is None or not is_private(message, actor.id):
            return
        if not can_admin(actor.id, message.chat.type, settings.admin_ids):
            await message.answer("Доступ запрещён.")
            return
        await message.answer("Управление tuda suda VPN", reply_markup=ADMIN_MENU)

    async def show_plans(message: Message, page: int, *, admin: bool) -> None:
        plans = await store.list_plans(page * PAGE_SIZE, PAGE_SIZE + 1, include_hidden=admin)
        lines = []
        for plan in plans[:PAGE_SIZE]:
            line = f"{plan.name} · {plan.duration_days} дн. · {plan.price_stars} ⭐"
            if admin:
                line += " · " + ("виден" if plan.published else "скрыт")
            lines.append(line)
        title = "Все тарифы" if admin else "Тарифы"
        empty = "На этой странице нет тарифов." if page else "Тарифов пока нет."
        body = "\n".join(lines) or empty
        prefix = "admin:catalog" if admin else "catalog"
        buttons = []
        if page:
            buttons.append(("Предыдущая страница", f"{prefix}:{page - 1}"))
        if len(plans) > PAGE_SIZE:
            buttons.append(("Следующая страница", f"{prefix}:{page + 1}"))
        buttons.append(ADMIN_HOME if admin else HOME)
        await message.answer(f"{title}\n\n{body}", reply_markup=keyboard(*buttons))

    async def show_subscription(message: Message, user_id: int) -> None:
        subscription = await store.subscription(user_id)
        if subscription is None:
            await message.answer("У вас пока нет подписки.", reply_markup=keyboard(HOME))
            return
        expiry = subscription.expires_at.astimezone(timezone.utc)
        status = "Активна" if subscription.active else "Неактивна"
        buttons = [HOME]
        if subscription.active and subscription.has_config and cipher is not None:
            buttons = [("Скачать конфигурацию", "config"), ("Показать QR", "qr"), HOME]
        await message.answer(
            f"{subscription.plan_name}\nСтатус: {status}\nДо {expiry:%d.%m.%Y %H:%M} UTC",
            reply_markup=keyboard(*buttons),
        )

    async def send_config(message: Message, user_id: int, *, qr: bool) -> None:
        encrypted = await store.active_config(user_id) if cipher is not None else None
        config = b""
        if cipher is not None and encrypted is not None:
            try:
                config = cipher.decrypt(encrypted)
            except InvalidToken:
                pass
        if not (8 < len(config) <= 1024 and config.startswith(b"vless://")
                and all(33 <= byte <= 126 for byte in config)):
            await message.answer("Конфигурация сейчас недоступна.", reply_markup=keyboard(HOME))
            return
        if qr:
            data = await asyncio.to_thread(qr_png, config)
            await message.answer_photo(
                BufferedInputFile(data, filename="vpn.png"), protect_content=True,
            )
        else:
            await message.answer_document(
                BufferedInputFile(config, filename="vpn.txt"), protect_content=True,
            )

    @router.callback_query(F.data.regexp(
        r"\Avpn:(?:home|subscription|instructions|support|config|qr|admin|admin:overview|"
        r"(?:admin:)?catalog:[0-9]{1,9})\Z",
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
            await message.answer("Управление tuda suda VPN", reply_markup=ADMIN_MENU)
        elif action == "admin:overview":
            overview = await store.overview()
            await message.answer(
                f"Пользователи: {overview.users}\n"
                f"Опубликованные тарифы: {overview.published_plans}\n"
                f"Активные подписки: {overview.active_subscriptions}",
                reply_markup=keyboard(ADMIN_HOME),
            )
        elif action.startswith(("catalog:", "admin:catalog:")):
            await show_plans(message, int(action.rsplit(":", 1)[1]), admin=admin_action)
        elif action == "subscription":
            await show_subscription(message, user_id)
        elif action in {"config", "qr"}:
            await send_config(message, user_id, qr=action == "qr")
        elif action == "support":
            contact = await store.support_contact()
            await message.answer(contact or "Контакт поддержки пока не указан.",
                                 reply_markup=keyboard(HOME))
        elif action == "instructions":
            await message.answer(
                "Установите клиент с поддержкой VLESS на телефон или компьютер. "
                "В разделе «Моя подписка» скачайте конфигурацию и импортируйте ссылку "
                "из файла в клиент. Если клиент умеет сканировать QR, откройте код "
                "на другом устройстве и отсканируйте его. Затем включите соединение.",
                reply_markup=keyboard(("Моя подписка", "subscription"), HOME),
            )

    return router


async def main() -> None:
    load_dotenv()
    settings = Settings.from_env(os.environ)
    config_key = os.environ.get("VPN_CONFIG_KEY", "").strip()
    cipher = Fernet(config_key.encode("ascii")) if config_key else None
    engine = create_async_engine(
        os.environ["DATABASE_URL"], pool_pre_ping=True, hide_parameters=True,
    )
    try:
        dispatcher = Dispatcher()
        dispatcher.include_router(build_router(settings, BotStore(engine), cipher))
        async with Bot(token=settings.bot_token) as bot:
            await dispatcher.start_polling(
                bot,
                close_bot_session=False,
                allowed_updates=dispatcher.resolve_used_update_types(),
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
