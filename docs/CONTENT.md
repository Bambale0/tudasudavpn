# Telegram content editor

The private admin menu opens **Редактор бота**. It supports the welcome message,
connection instructions, FAQ and the labels of existing customer menu buttons.
The bot shows built-in FAQ text and a FAQ button until an administrator customizes
the text. Publishing custom text shows the button. Resetting that text removes it.
Resetting other text restores the built-in value.

Open an editor card and use its versioned command. Telegram sends all text as
plain text and suppresses link previews. Buttons keep their existing actions.
To set the welcome image, send a photo to the bot with the admin command shown
on the image card as its caption. The bot stores the Telegram file ID for that
bot. If the file ID is unavailable after a bot change, the bot shows the text
welcome and its buttons.
