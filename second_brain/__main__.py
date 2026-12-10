"""Entry point: `python -m second_brain` runs the bot in long-polling mode."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from anthropic import AsyncAnthropic
from telegram import Update
from telegram.ext import Application

from second_brain.bot.brain import Brain
from second_brain.bot.budget import Budget
from second_brain.bot.claude import ClaudeParser, ClaudeReader, ClaudeVoice
from second_brain.bot.dispatch import Dispatcher
from second_brain.bot.handlers import register
from second_brain.bot.intake import Intake
from second_brain.bot.push import Pusher
from second_brain.bot.transcribe import WhisperCpp
from second_brain.config import Config, ConfigError, load_config
from second_brain.jobs import register_jobs
from second_brain.store.db import connect, migrate
from second_brain.store.repo import Store


def build_app(config: Config) -> Application:  # type: ignore[type-arg]
    """The bot as it runs: the store, the budget, the parser, the brain and the handlers."""
    conn = connect(config.db_path)
    version = migrate(conn)
    logging.getLogger(__name__).info("database %s at schema %d", config.db_path, version)
    store = Store(conn, config.tz)

    record = os.environ.get("SB_RECORD_FIXTURES")
    budget = Budget(store, config.monthly_budget_usd)
    client = AsyncAnthropic(api_key=config.anthropic_api_key)
    parser = ClaudeParser(
        client,
        config.model_cheap,
        budget=budget,
        record_path=Path(record) if record else None,
    )
    voice = ClaudeVoice(client, {"cheap": config.model_cheap, "deep": config.model_deep}, budget)
    brain = Brain(
        store,
        voice,
        cap_usd=config.monthly_budget_usd,
        name=config.captain_name,
        review_model=config.model_review,
    )
    dispatcher = Dispatcher(
        store, parser, brain=brain, push_policy=config.push, push_enabled=config.push_enabled
    )
    reader = ClaudeReader(client, config.model_cheap, config.model_vision, budget)
    intake = Intake(
        dispatcher, reader, config.photo_dir, photo_max_bytes=int(config.photo_max_mb * 1_000_000)
    )

    app = Application.builder().token(config.telegram_bot_token).build()
    transcriber = WhisperCpp(config.whisper_bin, config.whisper_model)
    register(
        app,
        dispatcher,
        config.allowed_chat_id,
        transcriber=transcriber,
        voice_max_seconds=config.voice_max_seconds,
        intake=intake,
    )
    pusher = Pusher(dispatcher, enabled=config.push_enabled)
    register_jobs(app, dispatcher, pusher, config.allowed_chat_id)
    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # httpx logs every request URL at INFO, and Telegram URLs carry the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"second-brain: {exc}", file=sys.stderr)
        sys.exit(2)
    build_app(config).run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])


if __name__ == "__main__":
    main()
