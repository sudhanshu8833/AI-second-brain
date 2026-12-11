"""python-telegram-bot glue: the single-chat guard, then text, voice notes, commands and taps,
and the intake kinds: shared contacts, location pins, photos and forwarded messages."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta

from telegram import (
    Document,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageOrigin,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginHiddenUser,
    MessageOriginUser,
    PhotoSize,
    Update,
    Voice,
)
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
from second_brain.bot.intake import Intake
from second_brain.bot.transcribe import TranscribeError, Transcriber, VoiceNotSetUp
from second_brain.config import DEFAULT_VOICE_MAX_SECONDS
from second_brain.core.intake import (
    IMAGE_TYPES,
    ContactIn,
    ForwardIn,
    LocationIn,
    PhotoIn,
    PhotoSizeIn,
    best_photo_size,
)
from second_brain.core.render import Reply

log = logging.getLogger(__name__)

Ctx = ContextTypes.DEFAULT_TYPE
COMMANDS = ("help", "start", "mood", "projects", "today", "settings", "profile", "reminders")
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


PHOTO_TOO_BIG_TEXT = (
    "That image is too large for me to read (the limit is {limit} MB). "
    "Could you send it as a regular photo, or a smaller one?"
)
PHOTO_TYPE_TEXT = (
    "I can read JPEG, PNG, WebP and GIF images. Could you send that one as a regular photo?"
)
PHOTO_FAILED_TEXT = "I couldn't download that photo. Could you send it again?"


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


def forward_sender(origin: MessageOrigin | None) -> str | None:
    """Who a forwarded message came from, as Telegram tells it: a person, a hidden user's name,
    a group or a channel (with the author's signature when there is one)."""
    if isinstance(origin, MessageOriginUser):
        return origin.sender_user.full_name
    if isinstance(origin, MessageOriginHiddenUser):
        return origin.sender_user_name
    if isinstance(origin, MessageOriginChat):
        signed = f" ({origin.author_signature})" if origin.author_signature else ""
        return f"{origin.sender_chat.title or 'a group'}{signed}"
    if isinstance(origin, MessageOriginChannel):
        signed = f" ({origin.author_signature})" if origin.author_signature else ""
        return f"{origin.chat.title or 'a channel'}{signed}"
    return None


def forward_of(message: Message, text: str) -> ForwardIn | None:
    origin = message.forward_origin
    if origin is None:
        return None
    return ForwardIn(text=text, sender=forward_sender(origin), sent_at=origin.date)


def contact_of(message: Message) -> ContactIn:
    c = message.contact
    assert c is not None
    return ContactIn(c.first_name, c.last_name, c.phone_number, c.user_id, c.vcard)


def location_of(message: Message) -> LocationIn:
    venue = message.venue
    loc = venue.location if venue is not None else message.location
    assert loc is not None
    return LocationIn(
        latitude=loc.latitude,
        longitude=loc.longitude,
        accuracy_m=loc.horizontal_accuracy,
        title=venue.title if venue is not None else None,
        address=venue.address if venue is not None else None,
        live=bool(loc.live_period),
    )


async def photo_message(
    context: Ctx, message: Message, dispatcher: Dispatcher, intake: Intake
) -> None:
    """A photo (or an image sent as a file): checked, downloaded, then read and filed."""
    caption = message.caption
    mid = message.message_id
    async with typing(context, message.chat_id):
        if message.photo:
            sizes = {s.file_unique_id: s for s in message.photo}
            pick = best_photo_size(
                [
                    PhotoSizeIn(s.file_id, s.file_unique_id, s.width, s.height, s.file_size)
                    for s in message.photo
                ]
            )
            assert pick is not None
            source: PhotoSize | Document = sizes[pick.file_unique_id]
            media_type, size = "image/jpeg", pick.file_size
            unique, width, height = pick.file_unique_id, pick.width, pick.height
        else:
            doc = message.document
            assert doc is not None
            source, media_type, size = doc, (doc.mime_type or "").lower(), doc.file_size
            unique, width, height = doc.file_unique_id, None, None
        limit = intake.photo_max_bytes
        if media_type not in IMAGE_TYPES:
            replies = intake.refuse("photo", f"type {media_type}", PHOTO_TYPE_TEXT, mid)
        elif size is not None and size > limit:
            text = PHOTO_TOO_BIG_TEXT.format(limit=f"{limit / 1_000_000:g}")
            replies = intake.refuse("photo", f"{size} bytes", text, mid)
        else:
            try:
                tg_file = await source.get_file()
                data = bytes(await tg_file.download_as_bytearray())
            except (TelegramError, OSError) as exc:
                log.warning("photo could not be downloaded: %s", exc)
                replies = [Reply(PHOTO_FAILED_TEXT)]
            else:
                if len(data) > limit:
                    text = PHOTO_TOO_BIG_TEXT.format(limit=f"{limit / 1_000_000:g}")
                    replies = intake.refuse("photo", f"{len(data)} bytes", text, mid)
                else:
                    photo = PhotoIn(
                        data=data,
                        media_type=media_type,
                        file_unique_id=unique,
                        caption=caption,
                        width=width,
                        height=height,
                        forward=forward_of(message, caption or ""),
                    )
                    replies = await intake.photo(photo, mid)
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


def intake_handlers(dispatcher: Dispatcher, intake: Intake) -> list[MessageHandler]:  # type: ignore[type-arg]
    """Contacts, pins, photos and forwards. Registered before plain text, so a forwarded text is
    captured as a forward and not read as his own words."""

    async def send(update: Update, context: Ctx, replies: list[Reply]) -> None:
        chat = update.effective_chat
        assert chat is not None
        await send_replies(context, chat.id, replies, dispatcher)

    async def on_contact(update: Update, context: Ctx) -> None:
        message = update.effective_message
        if message is not None and message.contact is not None:
            await send(update, context, intake.contact(contact_of(message), message.message_id))

    async def on_location(update: Update, context: Ctx) -> None:
        message = update.effective_message
        if message is not None and message.location is not None:
            await send(update, context, intake.location(location_of(message), message.message_id))

    async def on_photo(update: Update, context: Ctx) -> None:
        message = update.effective_message
        if message is not None:
            await photo_message(context, message, dispatcher, intake)

    async def on_forward(update: Update, context: Ctx) -> None:
        message = update.effective_message
        if message is None or message.text is None:
            return
        forward = forward_of(message, message.text)
        assert forward is not None
        async with typing(context, message.chat_id):
            replies = await intake.forward(forward, message.message_id)
        await send(update, context, replies)

    return [
        MessageHandler(filters.FORWARDED & filters.TEXT, on_forward),
        MessageHandler(filters.CONTACT, on_contact),
        MessageHandler(filters.LOCATION, on_location),
        MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_photo),
    ]


def register(
    app: Application,  # type: ignore[type-arg]
    dispatcher: Dispatcher,
    allowed_chat_id: int,
    transcriber: Transcriber | None = None,
    voice_max_seconds: int = DEFAULT_VOICE_MAX_SECONDS,
    intake: Intake | None = None,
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
    app.add_handlers(
        [
            CommandHandler(list(COMMANDS), on_command),
            CallbackQueryHandler(on_tap),
            *(intake_handlers(dispatcher, intake) if intake is not None else []),
            MessageHandler(filters.TEXT & ~filters.COMMAND, on_text),
            MessageHandler(filters.VOICE, on_voice),
        ]
    )
    app.add_error_handler(on_error)
