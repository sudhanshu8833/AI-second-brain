"""Configuration, read from the environment only. Secrets never live in the repo.

The same variables are used on the Mac and on a server; only the process runner differs.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

from second_brain.core.push import CATCH_UP_UNTIL, PushPolicy, Window

# The everyday voice (filing every message) and the one kept for rare deep moments.
DEFAULT_MODEL_CHEAP = "claude-haiku-5-5"
DEFAULT_MODEL_DEEP = "claude-opus-5-5"
# The one weekly deep moment: the Sunday review.
DEFAULT_MODEL_REVIEW = "claude-sonnet-5-5"
DEFAULT_MONTHLY_BUDGET_USD = 20.0
DEFAULT_VOICE_MAX_SECONDS = 180
# Largest photo it reads, in megabytes. The API takes images up to 5 MB; Telegram lets a bot
# download files up to 20 MB.
DEFAULT_PHOTO_MAX_MB = 5.0
PHOTO_MAX_MB_LIMIT = 5.0
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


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
    model_review: str = DEFAULT_MODEL_REVIEW
    monthly_budget_usd: float = DEFAULT_MONTHLY_BUDGET_USD
    # What the brain calls him. Empty: his Telegram first name.
    captain_name: str = ""
    # Voice notes are transcribed locally with whisper.cpp. Empty: voice is not set up and the
    # bot says so when a voice note arrives. `whisper_bin` is a path or a name found on PATH.
    whisper_bin: str = ""
    whisper_model: str = ""
    # Longest voice note it will transcribe, in seconds.
    voice_max_seconds: int = DEFAULT_VOICE_MAX_SECONDS
    # The push engine: the bot writes first (morning note, evening close, one nudge a day).
    # Off: nothing is ever sent unasked.
    push_enabled: bool = True
    push: PushPolicy = field(default_factory=PushPolicy)
    # Photos: the model that reads them (empty: the cheap one), where the downloaded images are
    # kept (empty: a photos folder beside the database), and the largest one it takes.
    model_vision: str = DEFAULT_MODEL_CHEAP
    photo_dir: Path = Path("data/photos")
    photo_max_mb: float = DEFAULT_PHOTO_MAX_MB


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set")
    return value


def _optional(env: Mapping[str, str], name: str, default: str) -> str:
    return env.get(name, "").strip() or default


def _clock(env: Mapping[str, str], name: str, default: time) -> time:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        return time.fromisoformat(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a local time like 07:00") from exc


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ConfigError(f"{name} must be 1 or 0 (true/false, yes/no, on/off)")


def load_push_policy(env: Mapping[str, str]) -> PushPolicy:
    """SB_MORNING_AT, SB_EVENING_AT, SB_NUDGE_AT, SB_REVIEW_AT, SB_QUIET_HOURS and
    SB_PUSH_DAILY_CAP: the defaults; his dials from the chat override them at run time."""
    default = PushPolicy()
    quiet = default.quiet
    quiet_raw = env.get("SB_QUIET_HOURS", "").strip()
    if quiet_raw:
        start, sep, end = quiet_raw.partition("-")
        try:
            if not sep:
                raise ValueError(quiet_raw)
            quiet = Window(time.fromisoformat(start.strip()), time.fromisoformat(end.strip()))
        except ValueError as exc:
            raise ConfigError("SB_QUIET_HOURS must be a local window like 22:00-08:00") from exc
    cap_raw = env.get("SB_PUSH_DAILY_CAP", "").strip() or str(default.daily_cap)
    try:
        cap = int(cap_raw)
    except ValueError as exc:
        raise ConfigError("SB_PUSH_DAILY_CAP must be a whole number of messages") from exc
    if cap < 0:
        raise ConfigError("SB_PUSH_DAILY_CAP must not be negative")
    policy = PushPolicy(
        morning_at=_clock(env, "SB_MORNING_AT", default.morning_at),
        evening_at=_clock(env, "SB_EVENING_AT", default.evening_at),
        nudge_at=_clock(env, "SB_NUDGE_AT", default.nudge_at),
        review_at=_clock(env, "SB_REVIEW_AT", default.review_at),
        quiet=quiet,
        daily_cap=cap,
    )
    if policy.morning_at >= CATCH_UP_UNTIL:
        raise ConfigError(
            "SB_MORNING_AT must be before 12:00 (a missed morning is caught up until noon)"
        )
    if policy.nudge_at >= policy.evening_at:
        raise ConfigError("SB_NUDGE_AT must be before SB_EVENING_AT (the nudge window closes then)")
    return policy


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
    photo_raw = _optional(source, "SB_PHOTO_MAX_MB", str(DEFAULT_PHOTO_MAX_MB))
    try:
        photo_max = float(photo_raw)
    except ValueError as exc:
        raise ConfigError("SB_PHOTO_MAX_MB must be a number of megabytes") from exc
    if not 0 < photo_max <= PHOTO_MAX_MB_LIMIT:
        raise ConfigError(f"SB_PHOTO_MAX_MB must be above 0 and at most {PHOTO_MAX_MB_LIMIT:g}")
    model_cheap = _optional(source, "SB_MODEL_CHEAP", DEFAULT_MODEL_CHEAP)
    photo_dir = source.get("SB_PHOTO_DIR", "").strip()
    return Config(
        db_path=store.db_path,
        tz=store.tz,
        telegram_bot_token=_required(source, "TELEGRAM_BOT_TOKEN"),
        allowed_chat_id=chat_id,
        anthropic_api_key=_required(source, "ANTHROPIC_API_KEY"),
        model_cheap=model_cheap,
        model_deep=_optional(source, "SB_MODEL_DEEP", DEFAULT_MODEL_DEEP),
        model_review=_optional(source, "SB_MODEL_REVIEW", DEFAULT_MODEL_REVIEW),
        monthly_budget_usd=budget,
        captain_name=source.get("SB_CAPTAIN_NAME", "").strip(),
        whisper_bin=source.get("SB_WHISPER_BIN", "").strip(),
        whisper_model=source.get("SB_WHISPER_MODEL", "").strip(),
        voice_max_seconds=voice_max,
        push_enabled=_flag(source, "SB_PUSH_ENABLED", True),
        push=load_push_policy(source),
        model_vision=_optional(source, "SB_MODEL_VISION", model_cheap),
        photo_dir=Path(photo_dir).expanduser() if photo_dir else store.db_path.parent / "photos",
        photo_max_mb=photo_max,
    )
