"""The single-chat guard: any other chat is dropped before any handler runs."""

from __future__ import annotations

from datetime import datetime

import pytest
from telegram import CallbackQuery, Chat, Message, Update, User
from telegram.ext import Application, ApplicationHandlerStop, TypeHandler

from second_brain.bot.dispatch import Dispatcher
from second_brain.bot.handlers import register

ALLOWED = 1001


def _message(chat_id: int, text: str) -> Message:
    return Message(
        message_id=7,
        date=datetime(2026, 11, 11),
        chat=Chat(id=chat_id, type="private"),
        from_user=User(id=chat_id, first_name="x", is_bot=False),
        text=text,
    )


def _guard(bot: Dispatcher) -> TypeHandler:  # type: ignore[type-arg]
    app = Application.builder().token("123:TEST").build()
    register(app, bot, ALLOWED)
    [guard] = app.handlers[-1]
    assert isinstance(guard, TypeHandler) and guard.type is Update
    return guard


async def test_other_chats_stop_at_the_guard(bot: Dispatcher) -> None:
    guard = _guard(bot)
    others = [
        Update(update_id=1, message=_message(999, "book dentist")),
        Update(
            update_id=2,
            callback_query=CallbackQuery(
                id="q",
                from_user=User(id=999, first_name="x", is_bot=False),
                chat_instance="c",
                data="undo",
                message=_message(999, "x"),
            ),
        ),
        Update(update_id=3),
    ]
    for update in others:
        with pytest.raises(ApplicationHandlerStop):
            await guard.callback(update, None)


async def test_the_allowed_chat_passes(bot: Dispatcher) -> None:
    guard = _guard(bot)
    await guard.callback(Update(update_id=1, message=_message(ALLOWED, "hi")), None)
