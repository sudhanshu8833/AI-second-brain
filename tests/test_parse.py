from __future__ import annotations

import json
from datetime import date
from typing import Any

from anthropic.lib._parse._transform import transform_schema
from pydantic import TypeAdapter

from second_brain.core.parse import (
    ParseContext,
    ParsedMessage,
    SliceLine,
    WireMessage,
    build_user_turn,
)
from tests.conftest import NOW

# The live API compiles the output schema into a grammar and answers HTTP 400 "Schema is too
# complex" past its limits (24 optional and 16 union-typed parameters, plus an internal grammar
# size cap that optional x union combinations hit first). The fixture tests never send the
# schema, which is how the original schema shipped broken. These tests pin the wire shape;
# tests/test_live.py sends it for real when SB_LIVE_SMOKE=1.
MAX_WIRE_FIELDS = 20


def _wire_schema() -> dict[str, Any]:
    return transform_schema(TypeAdapter(WireMessage).json_schema())


def _objects(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if node.get("type") == "object":
            found.append(node)
        for value in node.values():
            found.extend(_objects(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_objects(value))
    return found


def test_wire_schema_has_no_optional_or_union_fields() -> None:
    schema = _wire_schema()
    text = json.dumps(schema)
    assert "anyOf" not in text and "oneOf" not in text
    assert '"null"' not in text
    for obj in _objects(schema):
        assert obj["additionalProperties"] is False
        assert sorted(obj["required"]) == sorted(obj["properties"]), obj
    assert len(schema["properties"]) <= MAX_WIRE_FIELDS


def test_wire_schema_carries_every_parsed_field() -> None:
    assert set(WireMessage.model_fields) == set(ParsedMessage.model_fields)


def test_wire_sentinels_become_none() -> None:
    wire = WireMessage(
        intent="ask",
        title="",
        project_slug="",
        alternative_project_slugs=[],
        bucket_slug="",
        bucket_kind="",
        energy="",
        estimate_min=0,
        priority=0,
        soft_deadline="",
        confidence=1.0,
        minutes_available=0,
        mood_energy="",
        project_filter="",
        area_filter="",
        item_refs=[],
        edits=[],
        defer_to="",
        assign_item_refs=[],
    )
    assert wire.to_parsed() == ParsedMessage(intent="ask")


def test_wire_values_are_validated_in_code() -> None:
    wire = WireMessage(
        intent="dump",
        title=" Renew SSL cert ",
        project_slug="#Shankhanadha",
        alternative_project_slugs=["coinova", "", "a", "b"],
        bucket_slug="",
        bucket_kind="",
        energy="admin",
        estimate_min=20,
        priority=7,
        soft_deadline="2026-11-13",
        confidence=1.7,
        minutes_available=-5,
        mood_energy="light",
        project_filter="",
        area_filter="Income",
        item_refs=[],
        edits=[],
        defer_to="next friday",
        assign_item_refs=[],
    )
    parsed = wire.to_parsed()
    assert parsed.title == "Renew SSL cert"
    assert parsed.project_slug == "shankhanadha"
    assert parsed.alternative_project_slugs == ["coinova"]
    assert (parsed.estimate_min, parsed.priority, parsed.confidence) == (30, None, 1.0)
    assert parsed.soft_deadline == date(2026, 11, 13)
    assert parsed.defer_to is None
    assert parsed.minutes_available is None
    assert parsed.area_filter == "income"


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
