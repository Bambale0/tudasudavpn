import asyncio
import os

from aiogram import Bot, Dispatcher, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message
from dotenv import load_dotenv

from tudasudavpn.config import Settings, can_admin


def build_router(settings: Settings) -> Router:
    router = Router()

    @router.message(CommandStart())
    async def start(message: Message) -> None:
        if message.chat.type == "private":
            await message.answer("👋 tuda suda VPN\nСервис пока не запущен.")

    @router.message(Command("admin"))
    async def admin(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not can_admin(user_id, message.chat.type, settings.admin_ids):
            if message.chat.type == "private":
                await message.answer("Доступ запрещён.")
            return
        await message.answer(
            "⚙️ tuda suda VPN\nДоступ администратора подтверждён.\n"
            "Управление сервисом ещё не подключено."
        )

    return router


async def main() -> None:
    load_dotenv()
    settings = Settings.from_env(os.environ)
    dispatcher = Dispatcher()
    dispatcher.include_router(build_router(settings))
    async with Bot(token=settings.bot_token) as bot:
        await dispatcher.start_polling(bot, close_bot_session=False)


if __name__ == "__main__":
    asyncio.run(main())
