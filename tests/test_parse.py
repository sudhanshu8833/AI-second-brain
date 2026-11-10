from __future__ import annotations

from anthropic.lib._parse._transform import transform_schema
from pydantic import TypeAdapter

from second_brain.core.parse import ParseContext, ParsedMessage, SliceLine, build_user_turn
from tests.conftest import NOW


def test_schema_is_structured_output_ready() -> None:
    schema = transform_schema(TypeAdapter(ParsedMessage).json_schema())
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["intent"]
    assert schema["properties"]["soft_deadline"]["anyOf"][0]["format"] == "date"


def test_user_turn_carries_the_volatile_context() -> None:
    ctx = ParseContext(
        now=NOW,
        last_slice=[SliceLine(1, 41, "Renew SSL cert")],
        current_item=SliceLine(0, 38, "Fix OTP race"),
    )
    turn = build_user_turn("done 1", ctx, "Asia/Kolkata")
    assert turn.splitlines() == [
        "now: 2026-11-11T09:14+05:30 Wednesday",
        "current item: #38 Fix OTP race",
        "last list shown:",
        "  1. #41 Renew SSL cert",
        'message: "done 1"',
    ]
