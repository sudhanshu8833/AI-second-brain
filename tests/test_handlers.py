"""The single-chat guard: any other chat is dropped before any handler runs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from telegram import CallbackQuery, Chat, Message, Update, User
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import Application, ApplicationHandlerStop, TypeHandler

from second_brain.bot.dispatch import Dispatcher
from second_brain.bot.handlers import MAX_MESSAGE, chunks, register, send_replies
from second_brain.core.render import Button, voiced_reply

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


def test_long_replies_split_on_lines_to_fit_telegram() -> None:
    assert chunks("short") == ["short"]
    text = "\n".join(f"line {n:04d} " + "x" * 40 for n in range(200))
    parts = chunks(text, limit=1000)
    assert all(len(p) <= 1000 for p in parts)
    assert "\n".join(parts) == text
    assert chunks("y" * 2500, limit=1000) == ["y" * 1000, "y" * 1000, "y" * 500]


# -- sending replies ---------------------------------------------------------------------------


@dataclass
class Sent:
    message_id: int


class FakeTelegram:
    """Keeps what the bot sends; can refuse HTML the way Telegram does on markup it can't parse."""

    def __init__(self, *, refuse_html: bool = False) -> None:
        self.refuse_html = refuse_html
        self.sent: list[tuple[str, str | None, Any]] = []

    async def send_message(
        self, chat_id: int, text: str, parse_mode: str | None = None, reply_markup: Any = None
    ) -> Sent:
        if parse_mode == ParseMode.HTML and self.refuse_html:
            raise BadRequest("Can't parse entities")
        self.sent.append((text, parse_mode, reply_markup))
        return Sent(500 + len(self.sent))


HABITS = [[Button("✓ Workout", "habit:1")]]


def recorded(bot: Dispatcher) -> list[tuple[str, int]]:
    rows = bot.store.conn.execute(
        "SELECT text, telegram_message_id FROM messages WHERE direction = 'out' ORDER BY id"
    )
    return [(r["text"], r["telegram_message_id"]) for r in rows]


async def test_a_voiced_reply_goes_out_as_html_and_is_recorded_as_its_text(bot: Dispatcher) -> None:
    telegram = FakeTelegram()
    reply = voiced_reply("Morning. One thing today.", "Today, Wed 11 Nov · focus", HABITS)
    await send_replies(SimpleNamespace(bot=telegram), ALLOWED, [reply], bot)  # type: ignore[arg-type]
    [(text, mode, markup)] = telegram.sent
    assert (text, mode) == (reply.html, ParseMode.HTML) and markup is not None
    assert recorded(bot)[-1] == (reply.text, 501)


async def test_html_telegram_refuses_goes_out_as_plain_text(bot: Dispatcher) -> None:
    telegram = FakeTelegram(refuse_html=True)
    reply = voiced_reply("Morning.", "Today, Wed 11 Nov · focus", HABITS)
    await send_replies(SimpleNamespace(bot=telegram), ALLOWED, [reply], bot)  # type: ignore[arg-type]
    [(text, mode, markup)] = telegram.sent
    assert (text, mode) == (reply.text, None) and markup is not None
    assert recorded(bot)[-1] == (reply.text, 501)


async def test_a_reply_too_long_for_one_message_is_split_with_the_buttons_last(
    bot: Dispatcher,
) -> None:
    telegram = FakeTelegram()
    plain = "\n".join(f"line {n} " + "x" * 90 for n in range(80))
    reply = voiced_reply("Here is the long one.", plain, HABITS)
    assert reply.html is not None and len(reply.html) > MAX_MESSAGE
    await send_replies(SimpleNamespace(bot=telegram), ALLOWED, [reply], bot)  # type: ignore[arg-type]
    assert [mode for _, mode, _ in telegram.sent] == [None, None]
    assert all(len(text) <= MAX_MESSAGE for text, _, _ in telegram.sent)
    assert [markup is not None for _, _, markup in telegram.sent] == [False, True]
    assert [text for text, _ in recorded(bot)[-2:]] == [text for text, _, _ in telegram.sent]
