"""python-telegram-bot glue: the single-chat guard, then text, commands and taps."""

from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from second_brain.bot.dispatch import Dispatcher
from second_brain.core.render import Reply

log = logging.getLogger(__name__)

Ctx = ContextTypes.DEFAULT_TYPE
COMMANDS = ("help", "start", "mood", "projects", "today")


def _markup(reply: Reply) -> InlineKeyboardMarkup | None:
    if not reply.buttons:
        return None
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(b.label, callback_data=b.data) for b in row]
            for row in reply.buttons
        ]
    )


def register(app: Application, dispatcher: Dispatcher, allowed_chat_id: int) -> None:  # type: ignore[type-arg]
    async def guard(update: Update, context: Ctx) -> None:
        """Exactly one chat may talk to the bot. Anything else is dropped with no reply."""
        chat = update.effective_chat
        if chat is None or chat.id != allowed_chat_id:
            raise ApplicationHandlerStop

    async def send(update: Update, context: Ctx, replies: list[Reply]) -> None:
        chat = update.effective_chat
        assert chat is not None
        for reply in replies:
            sent = await context.bot.send_message(chat.id, reply.text, reply_markup=_markup(reply))
            dispatcher.store.record_message("out", reply.text, dispatcher.clock(), sent.message_id)

    async def on_text(update: Update, context: Ctx) -> None:
        message = update.effective_message
        if message is None or message.text is None:
            return
        await send(update, context, await dispatcher.handle_text(message.text, message.message_id))

    async def on_command(update: Update, context: Ctx) -> None:
        message = update.effective_message
        if message is None or message.text is None:
            return
        head = message.text.split(maxsplit=1)[0]
        rest = message.text[len(head) :].strip()  # keeps line breaks for /projects seeding
        name = head.lstrip("/").split("@", 1)[0].lower()
        await send(update, context, dispatcher.command(name, rest, message.message_id))

    async def on_tap(update: Update, context: Ctx) -> None:
        query = update.callback_query
        if query is None or query.data is None:
            return
        await query.answer()
        message_id = query.message.message_id if query.message is not None else None
        await send(update, context, dispatcher.handle_tap(query.data, message_id))

    app.add_handler(TypeHandler(Update, guard), group=-1)
    app.add_handler(CommandHandler(list(COMMANDS), on_command))
    app.add_handler(CallbackQueryHandler(on_tap))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
