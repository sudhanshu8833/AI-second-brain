"""The push engine at run time: on every tick, ask the policy what may go out, then send it.

Code decides: `core.push.decide` says whether a kind may go out now (daily cap, quiet hours,
rest days, catch-up until noon), and `core.push.plan_nudge` picks the one item worth a nudge.
The policy is read on every tick: the env defaults with the dials he turned from the chat, so
a change takes effect on the next tick. On Sundays code assembles the week's facts and the
review model words the review.
The brain only words what was decided, through the same budget gate and ledger as every other
Claude call; when it cannot speak the plain text goes out instead. Telegram-free: the caller
hands in `send`, so the whole engine is tested without a bot.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from second_brain.bot.dispatch import EVENING_WORDS, PUSH_OP, Dispatcher
from second_brain.bot.knowing import refresh_profile, week_facts
from second_brain.core.push import (
    PUSH_KINDS,
    DayFacts,
    PushKind,
    PushPolicy,
    decide,
    plan_nudge,
)
from second_brain.core.render import (
    Reply,
    evening_buttons,
    evening_text,
    nudge_buttons,
    nudge_text,
    voiced_reply,
)
from second_brain.core.review import facts_lines, review_text, review_week
from second_brain.core.timeutil import local_date

log = logging.getLogger(__name__)

Send = Callable[[list[Reply]], Awaitable[None]]
# How far back the nudge planner reads the nudge log (demotion and the once-a-week rule).
HISTORY_DAYS = 60


class Pusher:
    def __init__(self, dispatcher: Dispatcher, *, enabled: bool = True) -> None:
        self.dispatcher = dispatcher
        self.store = dispatcher.store
        self.enabled = enabled

    @property
    def policy(self) -> PushPolicy:
        """The policy in force now: the env defaults with his dials from the chat applied."""
        return self.dispatcher.current_push_policy()

    def facts(self, now: datetime) -> DayFacts:
        today = local_date(now, self.store.tz)
        sent = self.store.pushes_sent(today)
        return DayFacts(
            now=now.astimezone(self.store.tz),
            rest_day=self.store.is_rest_day(today),
            sent=frozenset(sent),
            sent_count=len(sent),
            plan_seen=self.dispatcher.plan_seen(now),
            last_inbound=self.store.last_inbound_at(),
            review_pending=self.store.review_for(review_week(today)) is None,
        )

    async def tick(self, send: Send) -> list[PushKind]:
        """Send whatever is due now; return the kinds sent. Safe to call as often as liked:
        each kind goes out at most once a day, and never past the cap."""
        if not self.enabled:
            return []
        now = self.dispatcher.clock()
        today = local_date(now, self.store.tz)
        self.store.ensure_rest_days(today, self.dispatcher.rng, now)
        self.store.resolve_nudges(today, now)
        sent: list[PushKind] = []
        policy = self.policy
        for kind in PUSH_KINDS:
            decision = decide(kind, self.facts(now), policy)
            if not decision.send:
                continue
            if await self._push(kind, now, send):
                self.store.record_push(today, kind, now)
                log.info("push: sent the %s (%s)", kind, decision.reason)
                sent.append(kind)
        return sent

    async def _push(self, kind: PushKind, now: datetime, send: Send) -> bool:
        """Compose and send one kind; False when there was nothing to send or the send failed."""
        if kind == "morning":
            replies = await self.dispatcher.today(now, PUSH_OP, self.dispatcher.brain, pushed=True)
            return await self._send(kind, replies, send)
        if kind == "evening":
            return await self._send(kind, await self._evening(now), send)
        if kind == "review":
            return await self._review(now, send)
        return await self._nudge(now, send)

    async def _send(self, kind: PushKind, replies: list[Reply], send: Send) -> bool:
        try:
            await send(replies)
        except Exception:
            # Not recorded as sent, so the next tick tries again (within the kind's window).
            log.exception("push: sending the %s failed", kind)
            return False
        return True

    async def _evening(self, now: datetime) -> list[Reply]:
        today = local_date(now, self.store.tz)
        done = self.store.habits_done(today)
        habits_open = [h for h in self.store.habits() if h.id not in done]
        day_start = datetime.combine(today, datetime.min.time(), self.store.tz)
        done_items = self.store.done_between(day_start, now + timedelta(seconds=1))
        buttons = evening_buttons(habits_open, list(EVENING_WORDS))
        plain = evening_text([i.title for i in done_items], habits_open)
        brain = self.dispatcher.brain
        if brain is not None:
            said = await brain.evening(now, [h.title for h in habits_open])
            if said.text is not None:
                return [voiced_reply(said.text, None, buttons)]
        return [Reply(plain, buttons)]

    async def _review(self, now: datetime, send: Send) -> bool:
        """The Sunday review: the profile refreshed, the week's facts assembled by code, then
        worded by the review model (the plain review when it cannot speak). Kept, so it goes
        out once for the week."""
        week = review_week(local_date(now, self.store.tz))
        refresh_profile(self.store, now)
        facts = week_facts(self.store, week, now)
        lines = facts_lines(facts)
        reply, model = Reply(review_text(facts)), None
        brain = self.dispatcher.brain
        if brain is not None:
            said = await brain.review(now, lines)
            if said.text is not None:
                reply, model = Reply(said.text), said.model
        if not await self._send("review", [reply], send):
            return False
        self.store.save_review(week, "\n".join(lines), reply.text, model, now)
        return True

    async def _nudge(self, now: datetime, send: Send) -> bool:
        today = local_date(now, self.store.tz)
        pick = plan_nudge(
            self.store.open_items(),
            self.store.nudge_history(today - timedelta(days=HISTORY_DAYS)),
            today,
            now,
        )
        if pick is None:
            return False
        nudge_id = self.store.record_nudge(pick.item.id, pick.kind, today, now)
        buttons = nudge_buttons(nudge_id)
        reply = Reply(nudge_text(pick.item, pick.reason), buttons)
        brain = self.dispatcher.brain
        if brain is not None:
            said = await brain.nudge(now, pick.item, pick.reason)
            if said.text is not None:
                reply = voiced_reply(said.text, None, buttons)
        if not await self._send("nudge", [reply], send):
            self.store.forget_nudge(nudge_id)
            return False
        log.info("push: nudged #%d (%s: %s)", pick.item.id, pick.kind, pick.reason)
        return True
