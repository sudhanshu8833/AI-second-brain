"""The one place that talks to Claude, plus the recorded-fixture parser used by tests.

Claude is used for language understanding only: it turns a message into a ParsedMessage.
Ranking, load and every number shown to the captain stay in code.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from anthropic import AsyncAnthropic
from pydantic import ValidationError

from second_brain.core.parse import ParsedMessage, ParseResult

PARSE_MAX_TOKENS = 1024


class ParseError(RuntimeError):
    """Claude answered but gave no usable ParsedMessage (refusal, truncation)."""


class ClaudeParser:
    """`client.messages.parse` against a Pydantic schema, with the system prompt cached.

    Optionally appends every call to a JSONL fixture file (`record_path`) so tests can replay
    real responses with no network.
    """

    def __init__(self, client: AsyncAnthropic, model: str, record_path: Path | None = None) -> None:
        self.client = client
        self.model = model
        self.record_path = record_path

    async def parse(self, text: str, system: str, user_turn: str) -> ParseResult:
        # Adaptive thinking is the model default: no `thinking` param, and no forced tool_choice.
        try:
            response = await self.client.messages.parse(
                model=self.model,
                max_tokens=PARSE_MAX_TOKENS,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user_turn}],
                output_config={"effort": "low"},
                output_format=ParsedMessage,
            )
        except ValidationError as exc:
            raise ParseError(f"output did not match the schema: {exc}") from exc
        usage = response.usage.model_dump(mode="json", exclude_none=True)
        if response.stop_reason != "end_turn" or response.parsed_output is None:
            raise ParseError(f"stop_reason={response.stop_reason}")
        parsed = response.parsed_output
        if self.record_path is not None:
            record_fixture(self.record_path, text, user_turn, parsed, usage)
        return ParseResult(parsed=parsed, usage=usage)


def record_fixture(
    path: Path, text: str, user_turn: str, parsed: ParsedMessage, usage: dict[str, Any]
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {
        "message": text,
        "user_turn": user_turn,
        "parsed": parsed.model_dump(mode="json"),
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
