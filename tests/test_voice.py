"""The voice's pure helpers: how its speech is cleaned for Telegram, how an item reads to it."""

from __future__ import annotations

from datetime import timedelta

import pytest

from second_brain.core.voice import clean_speech, item_brief
from tests.conftest import TODAY, make_item


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("**Morning.** Two things today.", "Morning. Two things today."),
        ('"Go for it, send them one per line."', "Go for it, send them one per line."),
        ("## Today\nTwo things.", "Today\nTwo things."),
        ("Two things.\n\n\n\nThat's it.", "Two things.\n\nThat's it."),
        # The persona bans filler openers; the few a small model still slips in are dropped.
        ("Sure, dump away. One per line.", "Dump away. One per line."),
        ("Sure thing, sorry for the runaround.", "Sorry for the runaround."),
        ("Great! Two things today.", "Two things today."),
        ("Of course.\n\nHere's the plan.", "Here's the plan."),
        # Praise with substance, look-alike words and a lone word stay as they are.
        ("Great work closing the Mercor reply.", "Great work closing the Mercor reply."),
        ("Surely not today.", "Surely not today."),
        ("Sure.", "Sure."),
        # A note to self about him, ahead of what is said to him, is dropped.
        (
            "He's ready to dump tasks, so invite him to go ahead.\nGo ahead, one per line.",
            "Go ahead, one per line.",
        ),
        (
            "He asked what it means, so explain my last message.\n\nIt means one task per line.",
            "It means one task per line.",
        ),
        # Words about someone else that also speak to him, or a reply of one line, stay.
        (
            "He sounds like he has your back.\nCall him today.",
            "He sounds like he has your back.\nCall him today.",
        ),
        ("He's right.", "He's right."),
    ],
)
def test_speech_is_cleaned_for_telegram(raw: str, clean: str) -> None:
    assert clean_speech(raw) == clean


def test_an_item_reads_with_its_due_day_in_words() -> None:
    def brief(days: int | None, *, with_id: bool = True) -> str:
        due = None if days is None else TODAY + timedelta(days=days)
        item = make_item(
            12,
            title="Renew passport",
            project_slug="life-admin",
            priority=2,
            energy="admin",
            soft_deadline=due,
        )
        return item_brief(item, {}, TODAY, with_id=with_id)

    assert brief(None) == "#12 Renew passport · life-admin · admin · 30m · P2"
    assert brief(None, with_id=False) == "Renew passport · life-admin · admin · 30m · P2"
    assert brief(0).endswith(" · P2 · due today")
    assert brief(1).endswith(" · P2 · due tomorrow")
    assert brief(9).endswith(" · P2 · due Fri 20 Nov")
    assert brief(-2).endswith(" · P2 · OVERDUE since Mon 9 Nov")
