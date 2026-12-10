"""The one place that talks to Claude, plus the recorded-fixture parser used by tests.

Two kinds of call. `ClaudeParser` reads: it turns a message into a ParsedMessage (structured
output, cheap model). `ClaudeVoice` speaks: it puts what code decided into words (free text,
cheap model, or the deep one for coaching). Ranking, load, the plan, rest days and every number
stay in code. Every call first passes the monthly budget gate and then books its cost in the
spend ledger.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TypeVar

import anthropic
from anthropic import AsyncAnthropic
from pydantic import ValidationError

from second_brain.bot.budget import Budget, BudgetExhaustedError
from second_brain.core.budget import CHARS_PER_TOKEN, Tier, estimate_cost
from second_brain.core.intake import (
    FORWARD_READ_CHARS,
    FORWARD_SYSTEM,
    PHOTO_SYSTEM,
    ForwardIn,
    ForwardRead,
    PhotoIn,
    PhotoRead,
    WireForwardRead,
    WirePhotoRead,
)
from second_brain.core.parse import ParsedMessage, ParseResult, WireMessage, clip
from second_brain.core.voice import Speech, Utterance, clean_speech

# Room for MAX_TASKS tasks (about 70 output tokens each) plus the model's own adaptive
# thinking; a cut-off answer fails the schema and nothing gets filed. It is also the upper bound
# the budget gate prices before each parse (under half a cent on the cheap model).
PARSE_MAX_TOKENS = 8192
PARSE_TIMEOUT_S = 30.0
# Seconds before a voice call is abandoned and the reply falls back to plain text, and how
# often it is retried. Telegram updates are handled one at a time, so a slow voice holds up the
# next message: a failed voice costs only the wording (the plain text still goes out).
VOICE_TIMEOUT_S: dict[Tier, float] = {"cheap": 30.0, "deep": 60.0}
VOICE_RETRIES = 1
# Server-side refusal fallback: on a policy decline the API re-runs the request on the model's
# default fallback. On a model without one the request simply runs alone.
VOICE_BETAS = ["server-side-fallback-2026-07-01"]


# A photo or forward read: room for five notes and a follow-up plus adaptive thinking; also the
# upper bound the budget gate prices (about a tenth of a cent on the cheap model).
READ_MAX_TOKENS = 4096
READ_TIMEOUT_S = 45.0
# The most input tokens one image can cost: the API scales an image down to about 1.15
# megapixels before reading it, which is about 1,600 tokens; this bound leaves room to spare.
IMAGE_TOKEN_BOUND = 5000
Read = TypeVar("Read", WirePhotoRead, WireForwardRead)


class ParseError(RuntimeError):
    """Claude answered but gave no usable ParsedMessage (refusal, truncation)."""


class VoiceError(RuntimeError):
    """Claude answered but said nothing usable (refusal, truncation, empty text)."""


class ClaudeParser:
    """`client.messages.parse` against the flat WireMessage schema, system prompt cached.

    Optionally appends every call to a JSONL fixture file (`record_path`) so tests can replay
    real responses with no network.
    """

    def __init__(
        self,
        client: AsyncAnthropic,
        model: str,
        budget: Budget | None = None,
        record_path: Path | None = None,
    ) -> None:
        self.client = client
        self.model = model
        self.budget = budget
        self.record_path = record_path

    async def parse(self, text: str, system: str, user_turn: str) -> ParseResult:
        estimate = estimate_cost(self.model, len(system) + len(user_turn), PARSE_MAX_TOKENS)
        if self.budget is not None:
            self.budget.check(self.model, estimate, "cheap")  # raises BudgetExhaustedError
        # Adaptive thinking is the model default: no `thinking` param, and no forced tool_choice.
        try:
            response = await self.client.messages.parse(
                model=self.model,
                max_tokens=PARSE_MAX_TOKENS,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user_turn}],
                output_config={"effort": "low"},
                output_format=WireMessage,
                timeout=PARSE_TIMEOUT_S,
            )
        except ValidationError as exc:
            # The model ran and was billed, but the SDK raised before handing back usage.
            if self.budget is not None:
                self.budget.record_estimate(self.model, "parse", estimate)
            raise ParseError(f"output did not match the schema: {exc}") from exc
        except anthropic.APITimeoutError:
            # A call that timed out may still have been billed: book the gate's upper bound.
            if self.budget is not None:
                self.budget.record_estimate(self.model, "parse", estimate)
            raise
        usage = response.usage.model_dump(mode="json", exclude_none=True)
        if self.budget is not None:
            self.budget.record(self.model, "parse", usage)
        if response.stop_reason != "end_turn" or response.parsed_output is None:
            raise ParseError(f"stop_reason={response.stop_reason}")
        parsed = response.parsed_output.to_parsed()
        if self.record_path is not None:
            record_fixture(self.record_path, text, user_turn, parsed, usage)
        return ParseResult(parsed=parsed, usage=usage)


class ClaudeVoice:
    """Free-text speech for the brain, through the budget gate and the model tiers.

    A deep utterance (coaching, and the Sunday review on its own model) falls back to the cheap
    model when the deep share of the month is used up; when even the cheap model would pass the
    cap, BudgetExhaustedError reaches the
    caller, which then answers the Phase 1 way, without Claude.
    """

    def __init__(
        self, client: AsyncAnthropic, models: Mapping[Tier, str], budget: Budget | None = None
    ) -> None:
        self.client = client.with_options(max_retries=VOICE_RETRIES)
        self.models = dict(models)
        self.budget = budget

    async def speak(self, utterance: Utterance) -> Speech:
        tiers: list[Tier] = ["deep", "cheap"] if utterance.tier == "deep" else ["cheap"]
        size = len(utterance.system) + len(utterance.brief)
        for n, tier in enumerate(tiers):
            model = utterance.model if tier == utterance.tier and utterance.model else None
            model = model or self.models[tier]
            estimate = estimate_cost(model, size, utterance.max_tokens)
            if self.budget is not None:
                try:
                    self.budget.check(model, estimate, tier)
                except BudgetExhaustedError:
                    if n == len(tiers) - 1:
                        raise
                    continue
            return await self._call(model, tier, utterance, estimate)
        raise AssertionError("unreachable: the last tier either speaks or raises")

    async def _call(self, model: str, tier: Tier, u: Utterance, estimate: float) -> Speech:
        try:
            response = await self.client.beta.messages.create(
                model=model,
                max_tokens=u.max_tokens,
                system=[{"type": "text", "text": u.system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": u.brief}],
                output_config={"effort": u.effort},
                betas=VOICE_BETAS,
                fallbacks="default",
                timeout=VOICE_TIMEOUT_S[tier],
            )
        except anthropic.APITimeoutError:
            # A call that timed out may still have been billed: book the gate's upper bound.
            if self.budget is not None:
                self.budget.record_estimate(model, u.purpose, estimate)
            raise
        usage = response.usage.model_dump(mode="json", exclude_none=True)
        # A refusal fallback is billed at the serving model's price, which is response.model.
        served = response.model or model
        if self.budget is not None:
            self.budget.record(served, u.purpose, usage)
        if response.stop_reason != "end_turn":
            raise VoiceError(f"stop_reason={response.stop_reason}")
        text = clean_speech("".join(b.text for b in response.content if b.type == "text"))
        if not text:
            raise VoiceError("empty reply")
        return Speech(text=text, model=served, usage=usage)


class ClaudeReader:
    """The two intake reads that need understanding: a photo (vision) and a forwarded text (its
    gist). Each is one structured-output call on the reading model, through the budget gate
    and the ledger like every other call. Code decides what of the read is filed."""

    def __init__(
        self,
        client: AsyncAnthropic,
        model: str,
        vision_model: str | None = None,
        budget: Budget | None = None,
    ) -> None:
        self.client = client
        self.model = model
        self.vision_model = vision_model or model
        self.budget = budget

    async def read_photo(self, photo: PhotoIn, context: str) -> PhotoRead:
        image_chars = int(IMAGE_TOKEN_BOUND * CHARS_PER_TOKEN)
        estimate = estimate_cost(
            self.vision_model, len(PHOTO_SYSTEM) + len(context) + image_chars, READ_MAX_TOKENS
        )
        content: list[Any] = [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": photo.media_type,
                    "data": base64.b64encode(photo.data).decode("ascii"),
                },
            },
            {"type": "text", "text": context},
        ]
        wire = await self._read(
            self.vision_model, PHOTO_SYSTEM, content, WirePhotoRead, "vision", estimate
        )
        return wire.to_read()

    async def read_forward(self, forward: ForwardIn, context: str) -> ForwardRead:
        who = f"forwarded from: {forward.sender}\n" if forward.sender else ""
        text = f"{context}\n{who}message: {json.dumps(clip(forward.text, FORWARD_READ_CHARS))}"
        estimate = estimate_cost(self.model, len(FORWARD_SYSTEM) + len(text), READ_MAX_TOKENS)
        wire = await self._read(self.model, FORWARD_SYSTEM, text, WireForwardRead, "gist", estimate)
        return wire.to_read()

    async def _read(
        self,
        model: str,
        system: str,
        content: str | list[Any],
        schema: type[Read],
        purpose: str,
        estimate: float,
    ) -> Read:
        if self.budget is not None:
            self.budget.check(model, estimate, "cheap")  # raises BudgetExhaustedError
        try:
            response = await self.client.messages.parse(
                model=model,
                max_tokens=READ_MAX_TOKENS,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": content}],
                output_config={"effort": "low"},
                output_format=schema,
                timeout=READ_TIMEOUT_S,
            )
        except (ValidationError, anthropic.APITimeoutError) as exc:
            # The model ran (or may have) and was billed, but no usage came back.
            if self.budget is not None:
                self.budget.record_estimate(model, purpose, estimate)
            if isinstance(exc, ValidationError):
                raise ParseError(f"output did not match the schema: {exc}") from exc
            raise
        usage = response.usage.model_dump(mode="json", exclude_none=True)
        if self.budget is not None:
            self.budget.record(model, purpose, usage)
        out = response.parsed_output
        if response.stop_reason != "end_turn" or not isinstance(out, schema):
            raise ParseError(f"stop_reason={response.stop_reason}")
        return out


# Errors a parse can end in that leave nothing changed and the message to be retried.
PARSE_FAILURES = (anthropic.APIError, ParseError)
# Errors a photo or forward read can end in; the intake is then kept without the read.
READ_FAILURES = (anthropic.APIError, ParseError)
# Errors a voice call can end in; the reply then falls back to the plain, code-written text.
VOICE_FAILURES = (anthropic.APIError, VoiceError)


def record_fixture(
    path: Path, text: str, user_turn: str, parsed: ParsedMessage, usage: dict[str, Any]
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {
        "message": text,
        "user_turn": user_turn,
        "parsed": parsed.model_dump(mode="json", exclude_defaults=True),
        "usage": usage,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False) + "\n")


class FixtureParser:
    """Replays recorded responses keyed by message text. An unknown message is a test bug."""

    def __init__(self, path: Path) -> None:
        self.fixtures: dict[str, tuple[ParsedMessage, dict[str, Any]]] = {}
        for raw in path.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            entry = json.loads(raw)
            parsed = ParsedMessage.model_validate(entry["parsed"])
            self.fixtures[entry["message"]] = (parsed, dict(entry.get("usage") or {}))
        self.calls: list[tuple[str, str, str]] = []

    async def parse(self, text: str, system: str, user_turn: str) -> ParseResult:
        self.calls.append((text, system, user_turn))
        if text not in self.fixtures:
            raise KeyError(f"no recorded fixture for message {text!r}")
        parsed, usage = self.fixtures[text]
        return ParseResult(parsed=parsed, usage=usage)
