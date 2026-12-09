"""Reading a message with no Claude call, for when the month's budget is spent.

Deliberately small: item verbs with a number, undo, help, an ask, and otherwise a dump to the
inbox with the explicit markers applied. Nothing is lost; the captain can refile later.
"""

from __future__ import annotations

import re
from typing import Literal

from second_brain.core.markers import extract_markers
from second_brain.core.parse import Intent, ItemRef, ParsedMessage, TaskSpec

_VERBS: dict[str, Intent] = {
    "done": "close",
    "close": "close",
    "start": "start",
    "pick": "start",
    "park": "park",
    "drop": "drop",
    "defer": "defer",
}
_VERB_REF = re.compile(r"^\s*(done|close|start|pick|park|drop|defer)\b\s*(#?)(\d{1,6})?\s*$", re.I)
_ASK = re.compile(
    r"\b(table|what should i do|what'?s on|whats on|plan my day|today)\b", re.IGNORECASE
)


def fallback_parse(text: str) -> ParsedMessage:
    stripped = text.strip()
    lowered = stripped.lower()
    match = _VERB_REF.match(stripped)
    if match:
        intent = _VERBS[match.group(1).lower()]
        refs = []
        if match.group(3):
            kind: Literal["id", "list_number"] = "id" if match.group(2) else "list_number"
            refs = [ItemRef(kind=kind, value=match.group(3))]
        return ParsedMessage(intent=intent, item_refs=refs)
    if lowered in ("undo", "undo that"):
        return ParsedMessage(intent="undo")
    if lowered in ("help", "how does this work", "?"):
        return ParsedMessage(intent="help")
    if _ASK.search(stripped) and (stripped.endswith("?") or len(stripped.split()) <= 6):
        return ParsedMessage(intent="ask")
    markers = extract_markers(stripped)
    return ParsedMessage(
        intent="dump",
        tasks=[
            TaskSpec(
                title=markers.clean_text or stripped,
                project_slug=markers.project_slug or "inbox",
                confidence=1.0,
            )
        ],
    )
