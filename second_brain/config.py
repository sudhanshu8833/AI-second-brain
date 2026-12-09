"""Configuration, read from the environment only. Secrets never live in the repo.

The same variables are used on the Mac and on a server; only the process runner differs.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

# The everyday voice (filing every message) and the one kept for rare deep moments.
DEFAULT_MODEL_CHEAP = "claude-haiku-5-5"
DEFAULT_MODEL_DEEP = "claude-opus-5-5"
DEFAULT_MONTHLY_BUDGET_USD = 20.0
DEFAULT_VOICE_MAX_SECONDS = 180


class ConfigError(RuntimeError):
    """A required setting is missing or malformed."""


@dataclass(frozen=True)
class StoreConfig:
    """What the database alone needs: enough for the inbound to-do entrypoint."""

    db_path: Path
    tz: ZoneInfo


@dataclass(frozen=True)
class Config(StoreConfig):
    telegram_bot_token: str
    allowed_chat_id: int
    anthropic_api_key: str
    model_cheap: str = DEFAULT_MODEL_CHEAP
    model_deep: str = DEFAULT_MODEL_DEEP
    monthly_budget_usd: float = DEFAULT_MONTHLY_BUDGET_USD
    # What the brain calls him. Empty: his Telegram first name.
    captain_name: str = ""
    # Voice notes are transcribed locally with whisper.cpp. Empty: voice is not set up and the
    # bot says so when a voice note arrives. `whisper_bin` is a path or a name found on PATH.
    whisper_bin: str = ""
    whisper_model: str = ""
    # Longest voice note it will transcribe, in seconds.
    voice_max_seconds: int = DEFAULT_VOICE_MAX_SECONDS


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set")
    return value


def _optional(env: Mapping[str, str], name: str, default: str) -> str:
    return env.get(name, "").strip() or default


def load_store_config(env: Mapping[str, str] | None = None) -> StoreConfig:
    source: Mapping[str, str] = os.environ if env is None else env
    return StoreConfig(
        db_path=Path(_optional(source, "SB_DB_PATH", "data/sb.sqlite")).expanduser(),
        tz=ZoneInfo(_optional(source, "SB_TZ", "Asia/Kolkata")),
    )


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Build the config from `env` (defaults to the process environment)."""
    source: Mapping[str, str] = os.environ if env is None else env
    store = load_store_config(source)
    chat_raw = _required(source, "TELEGRAM_ALLOWED_CHAT_ID")
    try:
        chat_id = int(chat_raw)
    except ValueError as exc:
        raise ConfigError("TELEGRAM_ALLOWED_CHAT_ID must be an integer chat id") from exc
    budget_raw = _optional(source, "SB_MONTHLY_BUDGET_USD", str(DEFAULT_MONTHLY_BUDGET_USD))
    try:
        budget = float(budget_raw)
    except ValueError as exc:
        raise ConfigError("SB_MONTHLY_BUDGET_USD must be a number of US dollars") from exc
    if budget < 0:
        raise ConfigError("SB_MONTHLY_BUDGET_USD must not be negative")
    voice_raw = _optional(source, "SB_VOICE_MAX_SECONDS", str(DEFAULT_VOICE_MAX_SECONDS))
    try:
        voice_max = int(voice_raw)
    except ValueError as exc:
        raise ConfigError("SB_VOICE_MAX_SECONDS must be a whole number of seconds") from exc
    if voice_max <= 0:
        raise ConfigError("SB_VOICE_MAX_SECONDS must be positive")
    return Config(
        db_path=store.db_path,
        tz=store.tz,
        telegram_bot_token=_required(source, "TELEGRAM_BOT_TOKEN"),
        allowed_chat_id=chat_id,
        anthropic_api_key=_required(source, "ANTHROPIC_API_KEY"),
        model_cheap=_optional(source, "SB_MODEL_CHEAP", DEFAULT_MODEL_CHEAP),
        model_deep=_optional(source, "SB_MODEL_DEEP", DEFAULT_MODEL_DEEP),
        monthly_budget_usd=budget,
        captain_name=source.get("SB_CAPTAIN_NAME", "").strip(),
        whisper_bin=source.get("SB_WHISPER_BIN", "").strip(),
        whisper_model=source.get("SB_WHISPER_MODEL", "").strip(),
        voice_max_seconds=voice_max,
    )
