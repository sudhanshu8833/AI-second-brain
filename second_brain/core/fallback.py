"""Reading a message with no Claude call, for when the month's budget is spent.

Deliberately small: item verbs with a number, undo, help, an ask, a plainly worded note
("remember that ...") or recall ("what do I know about ..."), and otherwise a dump to the inbox
with the explicit markers applied. Nothing is lost; the captain can refile later.
"""

from __future__ import annotations

import re
from typing import Literal

from second_brain.core.markers import extract_markers
from second_brain.core.parse import Intent, ItemRef, NoteSpec, ParsedMessage, TaskSpec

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

# "remember that X", "note: X", "keep in mind X": X is kept as a fact. "remember to X" is a task.
_NOTE = re.compile(
    r"^\s*(?:remember\s+that|note\s+that|keep\s+in\s+mind(?:\s+that)?|(?:note|remember)\s*:)"
    r"\s*(?P<text>.+)$",
    re.IGNORECASE | re.DOTALL,
)
_RECALL = re.compile(
    r"^\s*(?:what\s+do\s+(?:i|you)\s+know\s+about|what\s+did\s+i\s+(?:say|tell\s+you|decide)"
    r"\s+about|where\s+(?:is|was)|who\s+is|find\s+my\s+notes?\s+(?:on|about))\s+(?P<q>.+?)"
    r"\s*\??\s*$",
    re.IGNORECASE | re.DOTALL,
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
    note = _NOTE.match(stripped)
    if note:
        return ParsedMessage(
            intent="note", notes=[NoteSpec(kind="fact", text=note.group("text").strip())]
        )
    recall = _RECALL.match(stripped)
    if recall:
        return ParsedMessage(intent="recall", query=recall.group("q").strip())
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
