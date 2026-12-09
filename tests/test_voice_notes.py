"""Voice notes: transcribed locally, then handled exactly like typed text. No audio, network or
whisper binary is needed here: the transcriber and the Telegram file download are fakes."""

from __future__ import annotations

import stat
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telegram import Chat, Message, Update, User
from telegram import Voice as TelegramVoice
from telegram.error import NetworkError
from telegram.ext import Application, ApplicationHandlerStop, MessageHandler, TypeHandler

from second_brain.bot.dispatch import Dispatcher
from second_brain.bot.handlers import (
    VOICE_EMPTY_TEXT,
    VOICE_FAILED_TEXT,
    VOICE_NOT_SET_UP_TEXT,
    register,
)
from second_brain.bot.transcribe import (
    TranscribeError,
    VoiceNotSetUp,
    WhisperCpp,
    clean,
)
from second_brain.config import ConfigError, load_config
from second_brain.core.render import Reply

ALLOWED = 1001
SAID = "renew the shankhanadha SSL cert before friday, 20 min job"


@dataclass
class FakeFile:
    audio: bytes
    fail: bool = False

    async def download_as_bytearray(self) -> bytearray:
        if self.fail:
            raise NetworkError("download failed")
        return bytearray(self.audio)


@dataclass
class FakeNote:
    """The `message.voice` of an incoming voice note."""

    duration: int = 5
    audio: bytes = b"ogg-bytes"
    download_fails: bool = False

    async def get_file(self) -> FakeFile:
        return FakeFile(self.audio, self.download_fails)


class FakeTranscriber:
    def __init__(self, text: str = SAID, *, error: Exception | None = None) -> None:
        self.text = text
        self.error = error
        self.heard: list[bytes] = []

    async def transcribe(self, audio: bytes) -> str:
        self.heard.append(audio)
        if self.error is not None:
            raise self.error
        return self.text


@dataclass
class Sent:
    message_id: int


@dataclass
class FakeTelegram:
    sent: list[str] = field(default_factory=list)

    async def send_message(self, chat_id: int, text: str, **_: Any) -> Sent:
        self.sent.append(text)
        return Sent(900 + len(self.sent))

    async def send_chat_action(self, chat_id: int, action: str) -> None:
        return None


def _app(bot: Dispatcher, transcriber: FakeTranscriber | None, max_seconds: int = 180) -> Any:
    app = Application.builder().token("123:TEST").build()
    register(app, bot, ALLOWED, transcriber=transcriber, voice_max_seconds=max_seconds)
    return app


def _voice_handler(app: Any) -> MessageHandler:  # type: ignore[type-arg]
    [handler] = [
        h
        for h in app.handlers[0]
        if isinstance(h, MessageHandler) and h.check_update(_voice_update(ALLOWED))
    ]
    return handler


def _voice_message(chat_id: int) -> Message:
    return Message(
        message_id=7,
        date=datetime(2026, 11, 11),
        chat=Chat(id=chat_id, type="private"),
        from_user=User(id=chat_id, first_name="x", is_bot=False),
        voice=TelegramVoice(file_id="f", file_unique_id="u", duration=4),
    )


def _voice_update(chat_id: int) -> Update:
    return Update(update_id=1, message=_voice_message(chat_id))


async def _send_note(
    bot: Dispatcher,
    transcriber: FakeTranscriber | None,
    note: FakeNote | None = None,
    max_seconds: int = 180,
) -> FakeTelegram:
    """Run a voice note through the registered handler; return what the bot sent back."""
    telegram = FakeTelegram()
    handler = _voice_handler(_app(bot, transcriber, max_seconds))
    message = SimpleNamespace(
        voice=note or FakeNote(), chat_id=ALLOWED, message_id=7, text=None, chat=None
    )
    update = SimpleNamespace(effective_message=message)
    await handler.callback(update, SimpleNamespace(bot=telegram))  # type: ignore[arg-type]
    return telegram


# -- the voice path reuses the text path -------------------------------------------------------


async def test_the_transcript_goes_through_handle_text_and_its_replies_are_sent(
    bot: Dispatcher,
) -> None:
    bot.handle_text = AsyncMock(return_value=[Reply("Filed it."), Reply("Anything else?")])  # type: ignore[method-assign]
    transcriber = FakeTranscriber()
    telegram = await _send_note(bot, transcriber)
    bot.handle_text.assert_awaited_once_with(SAID, 7)
    assert transcriber.heard == [b"ogg-bytes"]
    assert telegram.sent == [f"Heard: {SAID}", "Filed it.", "Anything else?"]


async def test_a_spoken_task_is_filed_like_a_typed_one(bot: Dispatcher) -> None:
    await _send_note(bot, FakeTranscriber())
    [row] = bot.store.conn.execute("SELECT title FROM items").fetchall()
    assert row["title"] == "Renew SSL cert"
    [msg] = bot.store.conn.execute(
        "SELECT text, telegram_message_id FROM messages WHERE direction = 'in'"
    ).fetchall()
    assert (msg["text"], msg["telegram_message_id"]) == (SAID, 7)


# -- the voice handler sits behind the single-chat guard --------------------------------------


async def test_voice_from_another_chat_is_dropped_by_the_guard(bot: Dispatcher) -> None:
    app = _app(bot, FakeTranscriber())
    [guard] = app.handlers[-1]
    assert isinstance(guard, TypeHandler)
    with pytest.raises(ApplicationHandlerStop):
        await guard.callback(_voice_update(999), None)
    assert _voice_handler(app) is not None  # and the allowed chat's note does match it


# -- friendly replies instead of crashes -------------------------------------------------------


@pytest.mark.parametrize(
    ("transcriber", "note", "expected"),
    [
        (None, FakeNote(), VOICE_NOT_SET_UP_TEXT),
        (FakeTranscriber(error=VoiceNotSetUp("no binary")), FakeNote(), VOICE_NOT_SET_UP_TEXT),
        (FakeTranscriber(error=TranscribeError("boom")), FakeNote(), VOICE_FAILED_TEXT),
        (FakeTranscriber(error=OSError("disk")), FakeNote(), VOICE_FAILED_TEXT),
        (FakeTranscriber(), FakeNote(download_fails=True), VOICE_FAILED_TEXT),
        (FakeTranscriber(" \n"), FakeNote(), VOICE_EMPTY_TEXT),
    ],
)
async def test_a_voice_note_that_cannot_be_read_gets_a_short_text_reply(
    bot: Dispatcher, transcriber: FakeTranscriber | None, note: FakeNote, expected: str
) -> None:
    bot.handle_text = AsyncMock()  # type: ignore[method-assign]
    telegram = await _send_note(bot, transcriber, note)
    assert telegram.sent == [expected]
    bot.handle_text.assert_not_awaited()


async def test_an_over_long_note_is_refused_before_it_is_downloaded(bot: Dispatcher) -> None:
    transcriber = FakeTranscriber()
    telegram = await _send_note(bot, transcriber, FakeNote(duration=200), max_seconds=180)
    [text] = telegram.sent
    assert "too long" in text and "3 min" in text
    assert transcriber.heard == []


# -- the local transcriber ---------------------------------------------------------------------


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


async def test_whisper_cpp_decodes_with_ffmpeg_then_transcribes(tmp_path: Path) -> None:
    # A fake ffmpeg copies the input to the last argument; a fake whisper-cli prints text only
    # if it was handed that wav and the model, the way whisper.cpp's -nt -np output looks.
    ffmpeg = _script(tmp_path / "ffmpeg", 'for a; do last="$a"; done; cp "$5" "$last"')
    whisper = _script(
        tmp_path / "whisper-cli",
        'test "$2" = "$MODEL" || exit 3\ngrep -q ogg-bytes "$4" || exit 4\n'
        'echo " Renew the SSL cert,"\necho " before Friday."',
    )
    model = tmp_path / "ggml-test.bin"
    model.write_bytes(b"model")
    whisper.write_text(whisper.read_text().replace("$MODEL", str(model)))
    transcriber = WhisperCpp(str(whisper), str(model), ffmpeg=str(ffmpeg))
    assert await transcriber.transcribe(b"ogg-bytes") == "Renew the SSL cert, before Friday."


async def test_whisper_cpp_failure_raises_a_transcribe_error(tmp_path: Path) -> None:
    ffmpeg = _script(tmp_path / "ffmpeg", "exit 1")
    whisper = _script(tmp_path / "whisper-cli", "exit 0")
    model = tmp_path / "m.bin"
    model.write_bytes(b"m")
    with pytest.raises(TranscribeError):
        await WhisperCpp(str(whisper), str(model), ffmpeg=str(ffmpeg)).transcribe(b"x")


@pytest.mark.parametrize(
    ("binary", "model"),
    [("", ""), ("/nonexistent/whisper-cli", "/nonexistent/model.bin"), ("", "/etc/hosts")],
)
async def test_unset_or_missing_whisper_means_voice_is_not_set_up(binary: str, model: str) -> None:
    with pytest.raises(VoiceNotSetUp):
        await WhisperCpp(binary, model).transcribe(b"x")


def test_whisper_output_is_one_line_without_non_speech_markers() -> None:
    assert clean(" Hello there,\n and more.\n") == "Hello there, and more."
    assert clean(" [BLANK_AUDIO]\n") == ""
    assert clean("(music)\n [ Silence ]\n") == ""
    assert clean(" you\n") == ""  # what whisper makes of pure silence
    assert clean(" Thank you for the update.\n") == "Thank you for the update."


# -- config ------------------------------------------------------------------------------------

BASE_ENV = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_ALLOWED_CHAT_ID": "1", "ANTHROPIC_API_KEY": "k"}


def test_voice_config_defaults_to_not_set_up() -> None:
    config = load_config(BASE_ENV)
    assert (config.whisper_bin, config.whisper_model, config.voice_max_seconds) == ("", "", 180)


def test_voice_config_is_read_from_the_environment() -> None:
    env = {
        **BASE_ENV,
        "SB_WHISPER_BIN": "whisper-cli",
        "SB_WHISPER_MODEL": "~/models/ggml-base.en.bin",
        "SB_VOICE_MAX_SECONDS": "90",
    }
    config = load_config(env)
    assert (config.whisper_bin, config.whisper_model, config.voice_max_seconds) == (
        "whisper-cli",
        "~/models/ggml-base.en.bin",
        90,
    )


@pytest.mark.parametrize("bad", ["soon", "0", "-5"])
def test_a_bad_voice_limit_is_a_config_error(bad: str) -> None:
    with pytest.raises(ConfigError):
        load_config({**BASE_ENV, "SB_VOICE_MAX_SECONDS": bad})
