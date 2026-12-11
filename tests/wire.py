"""Builders for the flat wire schema Claude fills, with every field at its "nothing" value."""

from __future__ import annotations

from typing import Any

from second_brain.core.parse import WireMessage, WireNote, WireTask


def wire_task(**overrides: Any) -> WireTask:
    fields: dict[str, Any] = {
        "title": "Book dentist",
        "project_slug": "life-admin",
        "alternative_project_slugs": [],
        "bucket_slug": "",
        "bucket_kind": "",
        "energy": "admin",
        "estimate_min": 15,
        "priority": 0,
        "soft_deadline": "",
        "confidence": 0.9,
    }
    fields.update(overrides)
    return WireTask(**fields)


def wire_note(**overrides: Any) -> WireNote:
    fields: dict[str, Any] = {
        "kind": "fact",
        "text": "the forex licence costs 15 lakh",
        "project_slug": "forex-brokerage",
        "person": "",
        "place": "",
        "resurface_on": "",
    }
    fields.update(overrides)
    return WireNote(**fields)


def wire(**overrides: Any) -> WireMessage:
    fields: dict[str, Any] = {
        "intent": "dump",
        "tasks": [wire_task()],
        "notes": [],
        "query": "",
        "settings": [],
        "minutes_available": 0,
        "mood_energy": "",
        "project_filter": "",
        "area_filter": "",
        "struggle": "",
        "item_refs": [],
        "edits": [],
        "defer_to": "",
        "assign_item_refs": [],
        "remind_what": "",
        "remind_when": "",
    }
    fields.update(overrides)
    return WireMessage(**fields)
