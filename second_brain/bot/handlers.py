"""python-telegram-bot glue: the single-chat guard, then text, voice notes, commands and taps."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update, Voice
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, TelegramError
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
from second_brain.bot.transcribe import TranscribeError, Transcriber, VoiceNotSetUp
from second_brain.config import DEFAULT_VOICE_MAX_SECONDS
from second_brain.core.render import Reply

log = logging.getLogger(__name__)

Ctx = ContextTypes.DEFAULT_TYPE
COMMANDS = ("help", "start", "mood", "projects", "today")
# Telegram's limit is 4096 characters a message; leave room for safety.
MAX_MESSAGE = 4000
# Telegram shows "typing..." for about 5 seconds per chat action.
TYPING_EVERY_S = 4.0
SORRY_TEXT = "Sorry, something broke on my side. Try that again in a moment."
VOICE_NOT_SET_UP_TEXT = (
    "Voice notes aren't set up on my side yet - please type it for now, and I'll read it."
)
VOICE_FAILED_TEXT = "I couldn't make out that voice note. Could you try again, or type it?"
VOICE_EMPTY_TEXT = "I didn't hear any words in that voice note. Could you try again, or type it?"
VOICE_TOO_LONG_TEXT = (
    "That voice note is too long for me to transcribe (the limit is {limit}). "
    "Could you send it in shorter pieces, or type it?"
)


class VoiceProblem(Exception):  # noqa: N818 - carries the friendly reply, not a failure class
    """A voice note that cannot become text; the message is what to tell the captain."""


def _limit_words(seconds: int) -> str:
    return f"{seconds // 60} min" if seconds >= 120 else f"{seconds} seconds"


async def hear(voice: Voice, transcriber: Transcriber | None, max_seconds: int) -> str:
    """Download a voice note and transcribe it locally; raise VoiceProblem with a friendly
    reply when it cannot be done. Never returns an empty transcript."""
    if transcriber is None:
        raise VoiceProblem(VOICE_NOT_SET_UP_TEXT)
    duration = voice.duration
    if (duration.total_seconds() if isinstance(duration, timedelta) else duration) > max_seconds:
        raise VoiceProblem(VOICE_TOO_LONG_TEXT.format(limit=_limit_words(max_seconds)))
    try:
        audio = bytes(await (await voice.get_file()).download_as_bytearray())
        transcript = (await transcriber.transcribe(audio)).strip()
    except VoiceNotSetUp as exc:
        log.warning("voice note received but voice is not set up: %s", exc)
        raise VoiceProblem(VOICE_NOT_SET_UP_TEXT) from exc
    except (TranscribeError, TelegramError, OSError) as exc:
        log.warning("voice note could not be transcribed: %s", exc)
        raise VoiceProblem(VOICE_FAILED_TEXT) from exc
    if not transcript:
        raise VoiceProblem(VOICE_EMPTY_TEXT)
    return transcript


async def voice_note(
    context: Ctx,
    message: Message,
    dispatcher: Dispatcher,
    transcriber: Transcriber | None,
    max_seconds: int,
) -> None:
    """A voice note becomes text, then takes exactly the path typed text takes. When it cannot
    become text, the reply is a short friendly line saying why."""
    assert message.voice is not None
    async with typing(context, message.chat_id):
        try:
            transcript = await hear(message.voice, transcriber, max_seconds)
        except VoiceProblem as problem:
            replies = [Reply(str(problem))]
        else:
            # Show what was heard (not recorded as a brain message) so a mishearing is visible.
            await context.bot.send_message(message.chat_id, f"Heard: {transcript}")
            replies = await dispatcher.handle_text(transcript, message.message_id)
    await send_replies(context, message.chat_id, replies, dispatcher)


def _markup(reply: Reply) -> InlineKeyboardMarkup | None:
    if not reply.buttons:
        return None
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(b.label, callback_data=b.data) for b in row]
            for row in reply.buttons
        ]
    )


def chunks(text: str, limit: int = MAX_MESSAGE) -> list[str]:
    """Split a long plain reply on line breaks so each part fits in one Telegram message."""
    if len(text) <= limit:
        return [text]
    parts: list[str] = []
    current = ""
    for raw in text.split("\n"):
        rest = raw
        while len(rest) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(rest[:limit])
            rest = rest[limit:]
        candidate = f"{current}\n{rest}" if current else rest
        if len(candidate) > limit:
            parts.append(current)
            current = rest
        else:
            current = candidate
    if current:
        parts.append(current)
    return parts


@asynccontextmanager
async def typing(context: Ctx, chat_id: int) -> AsyncIterator[None]:
    """Show "typing..." while the brain thinks; a voiced reply can take a few seconds."""

    async def keep_typing() -> None:
        while True:
            with suppress(TelegramError):
                await context.bot.send_chat_action(chat_id, ChatAction.TYPING)
            await asyncio.sleep(TYPING_EVERY_S)

    task = asyncio.create_task(keep_typing())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def send_replies(
    context: Ctx, chat_id: int, replies: list[Reply], dispatcher: Dispatcher
) -> None:
    """Send each reply (HTML when it has some, plain otherwise) and record what was sent."""
    for reply in replies:
        if reply.html is not None and len(reply.html) <= MAX_MESSAGE:
            try:
                sent = await context.bot.send_message(
                    chat_id, reply.html, parse_mode=ParseMode.HTML, reply_markup=_markup(reply)
                )
            except BadRequest as exc:  # HTML Telegram would not take: send it plain
                log.warning("HTML reply refused (%s); sending plain text", exc)
            else:
                dispatcher.store.record_message(
                    "out", reply.text, dispatcher.clock(), sent.message_id
                )
                continue
        parts = chunks(reply.text)
        for n, part in enumerate(parts):
            markup = _markup(reply) if n == len(parts) - 1 else None
            sent = await context.bot.send_message(chat_id, part, reply_markup=markup)
            dispatcher.store.record_message("out", part, dispatcher.clock(), sent.message_id)


def register(
    app: Application,  # type: ignore[type-arg]
    dispatcher: Dispatcher,
    allowed_chat_id: int,
    transcriber: Transcriber | None = None,
    voice_max_seconds: int = DEFAULT_VOICE_MAX_SECONDS,
) -> None:
    async def guard(update: Update, context: Ctx) -> None:
        """Exactly one chat may talk to the bot. Anything else is dropped with no reply."""
        chat = update.effective_chat
        if chat is None or chat.id != allowed_chat_id:
            raise ApplicationHandlerStop
        user = update.effective_user
        if dispatcher.brain is not None and user is not None:
            dispatcher.brain.learn_name(user.first_name)

    async def send(update: Update, context: Ctx, replies: list[Reply]) -> None:
        chat = update.effective_chat
        assert chat is not None
        await send_replies(context, chat.id, replies, dispatcher)

    async def on_text(update: Update, context: Ctx) -> None:
        message = update.effective_message
        if message is None or message.text is None:
            return
        async with typing(context, message.chat_id):
            replies = await dispatcher.handle_text(message.text, message.message_id)
        await send(update, context, replies)

    async def on_voice(update: Update, context: Ctx) -> None:
        message = update.effective_message
        if message is not None and message.voice is not None:
            await voice_note(context, message, dispatcher, transcriber, voice_max_seconds)

    async def on_command(update: Update, context: Ctx) -> None:
        message = update.effective_message
        if message is None or message.text is None:
            return
        head = message.text.split(maxsplit=1)[0]
        rest = message.text[len(head) :].strip()  # keeps line breaks for /projects seeding
        name = head.lstrip("/").split("@", 1)[0].lower()
        async with typing(context, message.chat_id):
            replies = await dispatcher.command(name, rest, message.message_id)
        await send(update, context, replies)

    async def on_tap(update: Update, context: Ctx) -> None:
        query = update.callback_query
        if query is None or query.data is None:
            return
        await query.answer()
        message_id = query.message.message_id if query.message is not None else None
        await send(update, context, await dispatcher.handle_tap(query.data, message_id))

    async def on_error(update: object, context: Ctx) -> None:
        """Log it, and tell him something went wrong rather than leaving him in silence."""
        log.error("handler failed", exc_info=context.error)
        chat = update.effective_chat if isinstance(update, Update) else None
        if chat is not None and chat.id == allowed_chat_id:
            with suppress(TelegramError):
                await context.bot.send_message(chat.id, SORRY_TEXT)

    app.add_handler(TypeHandler(Update, guard), group=-1)
    app.add_handler(CommandHandler(list(COMMANDS), on_command))
    app.add_handler(CallbackQueryHandler(on_tap))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.VOICE, on_voice))
    app.add_error_handler(on_error)
