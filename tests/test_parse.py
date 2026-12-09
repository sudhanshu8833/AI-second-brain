from __future__ import annotations

import json
from datetime import date
from typing import Any

from anthropic.lib._parse._transform import transform_schema
from pydantic import TypeAdapter

from second_brain.core.parse import (
    MAX_TASKS,
    RECENT_CHARS,
    ParseContext,
    ParsedMessage,
    RecentLine,
    SliceLine,
    TaskSpec,
    WireMessage,
    WireTask,
    build_user_turn,
    clip,
)
from tests.conftest import NOW
from tests.wire import wire, wire_task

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
    assert set(WireTask.model_fields) == set(TaskSpec.model_fields)


def test_wire_sentinels_become_none() -> None:
    assert wire(intent="ask", tasks=[]).to_parsed() == ParsedMessage(intent="ask")
    [task] = wire(tasks=[wire_task(project_slug="", energy="", estimate_min=0)]).to_parsed().tasks
    assert (task.project_slug, task.energy, task.estimate_min) == (None, None, None)


def test_wire_values_are_validated_in_code() -> None:
    parsed = wire(
        tasks=[
            wire_task(
                title=" Renew SSL cert ",
                project_slug="#Shankhanadha",
                alternative_project_slugs=["coinova", "", "a", "b"],
                estimate_min=20,
                priority=7,
                soft_deadline="2026-11-13",
                confidence=1.7,
            )
        ],
        minutes_available=-5,
        mood_energy="light",
        area_filter="Income",
        struggle="low",
        defer_to="next friday",
    ).to_parsed()
    [task] = parsed.tasks
    assert task.title == "Renew SSL cert"
    assert task.project_slug == "shankhanadha"
    assert task.alternative_project_slugs == ["coinova"]
    assert (task.estimate_min, task.priority, task.confidence) == (30, None, 1.0)
    assert task.soft_deadline == date(2026, 11, 13)
    assert parsed.defer_to is None
    assert parsed.minutes_available is None
    assert parsed.area_filter == "income"
    assert parsed.struggle == "low"


def test_a_dump_with_nothing_to_file_is_talk() -> None:
    """ "Dump a few tasks" names no task: there is nothing to file, so it is talk."""
    parsed = wire(tasks=[wire_task(title="  ")]).to_parsed()
    assert parsed == ParsedMessage(intent="talk")


def test_tasks_belong_to_dumps_and_are_capped() -> None:
    many = [wire_task(title=f"Task {n}") for n in range(MAX_TASKS + 3)]
    assert len(wire(tasks=many).to_parsed().tasks) == MAX_TASKS
    assert wire(intent="ask", tasks=many).to_parsed().tasks == []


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


def test_user_turn_carries_the_recent_conversation_clipped() -> None:
    ctx = ParseContext(
        now=NOW,
        recent=[
            RecentLine("captain", NOW, "Dump something"),
            RecentLine("you", NOW, "Filed #1 in inbox · light · 30m · P3 " + "x" * 400),
        ],
    )
    lines = build_user_turn("What it means?", ctx, "Asia/Kolkata").splitlines()
    assert lines[1] == "recent conversation, oldest first (you = the second brain):"
    assert lines[2] == '  captain: "Dump something"'
    assert lines[3].startswith('  you: "Filed #1 in inbox') and lines[3].endswith('…"')
    assert len(lines[3]) < RECENT_CHARS + 20
    assert lines[4] == 'message: "What it means?"'


def test_clip_cuts_on_a_word() -> None:
    assert clip("one two  three", 50) == "one two three"
    assert clip("alpha beta gamma delta", 12) == "alpha beta…"
