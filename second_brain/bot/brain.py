"""The brain: what the bot knows right now, put into words by the voice.

The dispatcher has already acted (filed, planned, dropped) by the time the brain speaks; the
brain only says it. Each method assembles the compact context, builds one utterance and asks
the voice. When the voice cannot speak (the month's budget is spent, the API failed, or it
said nothing usable) the method returns `Said(None)` and the dispatcher answers with the plain
Phase 1 text instead, so nothing is ever lost to a missing reply.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from second_brain.bot.budget import BudgetExhaustedError
from second_brain.bot.claude import VOICE_FAILURES
from second_brain.bot.context import build_snapshot
from second_brain.bot.knowing import profile_text
from second_brain.core.coaches import Coach
from second_brain.core.model import Item
from second_brain.core.notes import Note
from second_brain.core.parse import Struggle
from second_brain.core.voice import (
    Effort,
    Purpose,
    Snapshot,
    Utterance,
    Voice,
    coach_brief,
    coach_system,
    evening_brief,
    morning_brief,
    nudge_brief,
    recall_brief,
    review_brief,
    table_brief,
    talk_brief,
    voice_system,
)
from second_brain.store.repo import Store

log = logging.getLogger(__name__)

# (max_tokens, effort) per purpose. max_tokens covers adaptive thinking plus the reply, and is
# also the upper bound the budget gate prices before each call.
SHAPE: dict[Purpose, tuple[int, Effort]] = {
    # Talk thinks a little before it speaks: at "low" a small model sometimes narrates its
    # reasoning into the reply ("He's asking what my last message meant"); "medium" costs
    # about a hundredth of a cent more a reply.
    "talk": (2000, "medium"),
    "morning": (3000, "medium"),
    "coach": (4000, "medium"),
    "evening": (2000, "medium"),
    "nudge": (1500, "medium"),
    # The Sunday review: the one weekly deep moment, a longer reflection.
    "review": (6000, "medium"),
}
NAME_CHARS = 40
_VOWELS = frozenset("aeiouy")


def looks_like_a_name(name: str) -> bool:
    """'Sudhanshu', 'Al' or 'सुधांशु', but not initials or an abbreviation: 'Sr', 'AK', 'J.'.

    A Telegram first name is whatever he typed into his profile; one that reads like initials
    would make the voice sound like a form letter ("Hey Sr."), so it is not used.
    """
    letters = [c for c in name if c.isalpha()]
    if len(letters) < 2 or "." in name:
        return False
    if all(c.isascii() for c in letters):
        if not any(c.lower() in _VOWELS for c in letters):
            return False
        if len(letters) <= 3 and name.isupper():
            return False
    return True


@dataclass(frozen=True)
class Said:
    text: str | None  # None: the voice could not speak, answer with the plain text
    budget: bool = False  # it could not speak because the month's budget is spent
    model: str | None = None  # the model that spoke


class Brain:
    def __init__(
        self,
        store: Store,
        voice: Voice,
        *,
        cap_usd: float,
        name: str = "",
        review_model: str | None = None,
    ) -> None:
        self.store = store
        self.voice = voice
        self.cap_usd = cap_usd
        # The Sunday review speaks with this model at the deep tier (None: the deep model).
        self.review_model = review_model
        self.name = name.strip()[:NAME_CHARS]
        self._name_is_set = bool(self.name)

    def learn_name(self, first_name: str | None) -> None:
        """Use his Telegram first name unless SB_CAPTAIN_NAME already says what to call him, or
        the Telegram name doesn't read like a name."""
        name = (first_name or "").strip()[:NAME_CHARS]
        if not self._name_is_set and looks_like_a_name(name):
            self.name = name

    def snapshot(
        self,
        now: datetime,
        live_ids: Sequence[int],
        before_id: int,
        message: str | None = None,
        notes: Sequence[Note] | None = None,
    ) -> Snapshot:
        """`before_id` is the message being answered (left out of the recent lines); 0 means
        there is none: the bot is writing first. `message` picks the notes the voice sees."""
        return build_snapshot(
            self.store,
            now,
            cap_usd=self.cap_usd,
            live_ids=live_ids,
            before_id=before_id or None,
            message=message,
            notes=notes,
        )

    def _system(self) -> str:
        return voice_system(
            self.name,
            self.store.projects(active_only=True),
            self.store.areas(),
            profile_text(self.store),
        )

    async def morning(
        self,
        now: datetime,
        op: int,
        live_ids: Sequence[int],
        message: str | None,
        *,
        pushed: bool = False,
    ) -> Said:
        snapshot = self.snapshot(now, live_ids, op, message)
        brief = morning_brief(snapshot, message, pushed=pushed)
        return await self._say("morning", "cheap", self._system(), brief)

    async def evening(self, now: datetime, habits_open: Sequence[str]) -> Said:
        """The evening close, written first."""
        brief = evening_brief(self.snapshot(now, (), 0), habits_open)
        return await self._say("evening", "cheap", self._system(), brief)

    async def nudge(self, now: datetime, item: Item, reason: str) -> Said:
        """One nudge about the one item code picked, written first."""
        brief = nudge_brief(self.snapshot(now, (), 0), item, reason)
        return await self._say("nudge", "cheap", self._system(), brief)

    async def review(self, now: datetime, facts: Sequence[str]) -> Said:
        """The Sunday review, written first: the deep tier, on the review model."""
        brief = review_brief(now.astimezone(self.store.tz), facts)
        return await self._say("review", "deep", self._system(), brief, model=self.review_model)

    async def table(
        self, now: datetime, op: int, live_ids: Sequence[int], message: str, listing: str
    ) -> Said:
        """A line or two leading into the list he asked for."""
        brief = table_brief(self.snapshot(now, live_ids, op, message), message, listing)
        return await self._say("talk", "cheap", self._system(), brief)

    async def talk(
        self,
        now: datetime,
        op: int,
        live_ids: Sequence[int],
        message: str,
        action: str | None = None,
    ) -> Said:
        brief = talk_brief(self.snapshot(now, live_ids, op, message), message, action)
        return await self._say("talk", "cheap", self._system(), brief)

    async def recall(
        self,
        now: datetime,
        op: int,
        live_ids: Sequence[int],
        message: str,
        query: str,
        notes: Sequence[Note],
        items: Sequence[Item],
    ) -> Said:
        """Answer a recall question from what code found: `notes` and `items`, nothing else."""
        snapshot = self.snapshot(now, live_ids, op, message, notes)
        brief = recall_brief(snapshot, message, query, items)
        return await self._say("talk", "cheap", self._system(), brief)

    async def coach(
        self,
        coach: Coach,
        now: datetime,
        op: int,
        live_ids: Sequence[int],
        message: str,
        *,
        struggle: Struggle | None,
        first_turn: bool,
        action: str | None = None,
    ) -> Said:
        snapshot = self.snapshot(now, live_ids, op, message)
        brief = coach_brief(snapshot, message, struggle, first_turn, action)
        system = coach_system(
            coach,
            self.name,
            self.store.projects(active_only=True),
            self.store.areas(),
            profile_text(self.store),
        )
        return await self._say("coach", coach.tier, system, brief)

    async def _say(
        self, purpose: Purpose, tier: str, system: str, brief: str, model: str | None = None
    ) -> Said:
        max_tokens, effort = SHAPE[purpose]
        utterance = Utterance(
            purpose=purpose,
            tier="deep" if tier == "deep" else "cheap",
            system=system,
            brief=brief,
            max_tokens=max_tokens,
            effort=effort,
            model=model,
        )
        try:
            speech = await self.voice.speak(utterance)
        except BudgetExhaustedError:
            return Said(None, budget=True)
        except VOICE_FAILURES as exc:
            log.warning("voice (%s) failed, answering in plain text: %s", purpose, exc)
            return Said(None)
        return Said(speech.text, model=speech.model)
