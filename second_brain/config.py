"""Configuration, read from the environment only. Secrets never live in the repo."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_MODEL = "claude-opus-5-5"


class ConfigError(RuntimeError):
    """A required setting is missing or malformed."""


@dataclass(frozen=True)
class Config:
    telegram_bot_token: str
    allowed_chat_id: int
    anthropic_api_key: str
    db_path: Path
    tz: ZoneInfo
    model: str = DEFAULT_MODEL


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set")
    return value


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Build the config from `env` (defaults to the process environment)."""
    source: Mapping[str, str] = os.environ if env is None else env
    chat_raw = _required(source, "TELEGRAM_ALLOWED_CHAT_ID")
    try:
        chat_id = int(chat_raw)
    except ValueError as exc:
        raise ConfigError("TELEGRAM_ALLOWED_CHAT_ID must be an integer chat id") from exc
    return Config(
        telegram_bot_token=_required(source, "TELEGRAM_BOT_TOKEN"),
        allowed_chat_id=chat_id,
        anthropic_api_key=_required(source, "ANTHROPIC_API_KEY"),
        db_path=Path(source.get("SB_DB_PATH", "data/sb.sqlite")).expanduser(),
        tz=ZoneInfo(source.get("SB_TZ", "Asia/Kolkata")),
    )
