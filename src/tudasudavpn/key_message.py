"""Telegram formatting for a private VPN key message."""

from html import escape

from aiogram.types import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
)

COPY_TEXT_LIMIT = 256


def key_message(
    key: str, heading: str, buttons: list[list[InlineKeyboardButton]],
) -> dict:
    inline_copy = len(key) <= COPY_TEXT_LIMIT
    if inline_copy:
        buttons = [[InlineKeyboardButton(
            text="Скопировать ключ", copy_text=CopyTextButton(text=key), style="primary",
        )], *buttons]
        formatted_key = f"<code>{escape(key)}</code>"
        instruction = "Нажмите «Скопировать ключ» и вставьте его в VPN-приложение."
    else:
        formatted_key = f'<pre><code class="language-text">{escape(key)}</code></pre>'
        instruction = "Скопируйте ключ из блока выше и вставьте его в VPN-приложение."
    return {
        "text": f"{escape(heading)}\n\nВаш ключ VPN\n{formatted_key}\n\n"
                f"{instruction} Храните ключ у себя.",
        "parse_mode": "HTML",
        "reply_markup": InlineKeyboardMarkup(inline_keyboard=buttons),
        "link_preview_options": LinkPreviewOptions(is_disabled=True),
        "protect_content": inline_copy,
    }
