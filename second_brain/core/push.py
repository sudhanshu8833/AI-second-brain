"""The push engine's rules: whether, when and what the bot sends unasked. Pure functions.

Code decides every push; Claude only puts the one code chose into words. Four kinds exist:
two fixed daily digests (the morning note and the evening close), the Sunday review once a
week, and at most one nudge a day, the batching pattern of Fitz et al. 2019 (a few fixed times
beat a steady trickle) and Duolingo's
one conditional reminder a day with demotion when ignored.

Hard limits, enforced here and nowhere else:
- at most `daily_cap` unasked messages in a local calendar day (default 3);
- nothing discretionary in quiet hours (default 22:00-08:00). The two fixed digests go out at
  the times the captain set, inside quiet hours or not (his decision, December 2026: a 07:00
  morning note with quiet hours 22:00-08:00); only the nudge, which is discretionary, obeys
  them;
- on a rest day only the morning note (the rest note) goes out. A Sunday review that falls on
  a rest day (or that the machine slept through) is caught up on Monday morning, outside quiet
  hours, until noon;
- no nudge on review Sunday: the review covers the week.

The times, quiet hours, the cap and the nudge and review switches are the captain's dials: env
defaults (second_brain.config), overridden from the chat (second_brain.core.dials).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal

from second_brain.core.forgotten import days_since, is_forgotten
from second_brain.core.model import Item, item_importance
from second_brain.core.timeutil import long_day

PushKind = Literal["morning", "evening", "nudge", "review"]
NudgeKind = Literal["follow_up", "deadline_tomorrow", "forgotten"]
NudgeResponse = Literal["start", "done", "snooze", "drop", "acted", "ignored"]

PUSH_KINDS: tuple[PushKind, ...] = ("morning", "evening", "nudge", "review")
NUDGE_KINDS: tuple[NudgeKind, ...] = ("follow_up", "deadline_tomorrow", "forgotten")
# A morning note missed (the machine was asleep or off) is caught up once, until local noon.
CATCH_UP_UNTIL = time(12, 0)
# The weekly review goes out on Sundays (date.weekday(): Monday is 0).
REVIEW_WEEKDAY = 6
# A missed evening close is still worth sending this long after its time, never past midnight.
EVENING_CATCH_UP = timedelta(hours=2)
# No nudge while he is in the chat: he was active this recently, so he is already here.
ACTIVE_MINUTES = 60
# Never the same item twice in this many days (unless he snoozed it and the snooze is over).
SAME_ITEM_DAYS = 7
SNOOZE_DAYS = 3
# A forgotten item is nudged only when it has also gone untouched this long.
FORGOTTEN_UNTOUCHED_DAYS = 7
# A nudge kind ignored this many times in a row is demoted: it only wins when nothing else
# qualifies.
DEMOTE_AFTER_IGNORES = 2
DEMOTION_FACTOR = 0.25
KIND_WEIGHT: dict[NudgeKind, float] = {
    "follow_up": 1.5,
    "deadline_tomorrow": 1.3,
    "forgotten": 1.0,
}
NEVER_NUDGED_BONUS = 1.2


@dataclass(frozen=True)
class Window:
    """A daily time window [start, end) in local time; it may wrap past midnight."""

    start: time
    end: time

    def contains(self, t: time) -> bool:
        if self.start == self.end:
            return False
        if self.start < self.end:
            return self.start <= t < self.end
        return t >= self.start or t < self.end

    def __str__(self) -> str:
        return f"{self.start:%H:%M}-{self.end:%H:%M}"


@dataclass(frozen=True)
class PushPolicy:
    morning_at: time = time(7, 0)
    evening_at: time = time(21, 0)
    nudge_at: time = time(13, 0)
    quiet: Window = Window(time(22, 0), time(8, 0))
    daily_cap: int = 3
    review_at: time = time(18, 0)
    # The captain's switches: the daily nudge and the Sunday review.
    nudges: bool = True
    review: bool = True


def policy_problem(policy: PushPolicy) -> str | None:
    """Why a policy cannot run, in plain words; None when it can."""
    if policy.morning_at >= CATCH_UP_UNTIL:
        return "the morning note must come before 12:00 (a missed one is caught up until noon)"
    if policy.nudge_at >= policy.evening_at:
        return "the nudge window must open before the evening close (it closes then)"
    if policy.daily_cap < 0:
        return "the daily cap cannot be negative"
    return None


@dataclass(frozen=True)
class DayFacts:
    """What the policy needs to know about today, read from the store by the caller."""

    now: datetime  # local time
    rest_day: bool
    sent: frozenset[PushKind]  # kinds already sent today
    sent_count: int  # unasked messages sent today
    plan_seen: bool  # he already asked for and saw today's plan
    last_inbound: datetime | None  # his last message or tap
    # The week the review covers has had no review yet (see core.review.review_week).
    review_pending: bool = False


@dataclass(frozen=True)
class Decision:
    send: bool
    reason: str


def _after(t: time, start: time, span: timedelta) -> bool:
    """t is in [start, start + span), never wrapping past midnight."""
    base = datetime(2000, 1, 1)
    at = datetime.combine(base, t)
    begin = datetime.combine(base, start)
    end = min(begin + span, datetime.combine(base, time.max))
    return begin <= at < end


def decide(kind: PushKind, facts: DayFacts, policy: PushPolicy) -> Decision:
    """May `kind` go out now? The single place every unasked message is allowed or refused."""
    t = facts.now.timetz().replace(tzinfo=None)
    if kind in facts.sent:
        return Decision(False, f"the {kind} already went out today")
    if facts.sent_count >= policy.daily_cap:
        return Decision(False, f"daily cap of {policy.daily_cap} unasked messages reached")
    if kind == "morning":
        if t < policy.morning_at:
            return Decision(False, "not morning time yet")
        if t >= CATCH_UP_UNTIL:
            return Decision(False, "the morning note was missed; catch-up runs only until noon")
        if facts.plan_seen:
            return Decision(False, "he already asked for today's plan")
        return Decision(True, "the rest note" if facts.rest_day else "the morning note")
    if facts.rest_day:
        return Decision(False, "rest day: only the morning note goes out")
    weekday = facts.now.weekday()
    if kind == "review":
        if not policy.review:
            return Decision(False, "the Sunday review is switched off")
        if not facts.review_pending:
            return Decision(False, "this week's review already went out")
        if weekday == REVIEW_WEEKDAY:
            if t < policy.review_at:
                return Decision(False, "not review time yet")
            return Decision(True, "the Sunday review")
        if weekday == (REVIEW_WEEKDAY + 1) % 7 and t < CATCH_UP_UNTIL:
            if policy.quiet.contains(t):
                return Decision(False, f"quiet hours ({policy.quiet}) hold the review catch-up")
            return Decision(True, "the Sunday review, caught up")
        return Decision(False, "not the review day")
    if kind == "evening":
        if not _after(t, policy.evening_at, EVENING_CATCH_UP):
            return Decision(False, "outside the evening close window")
        return Decision(True, "the evening close")
    # The nudge: discretionary, so his switch, review Sunday and quiet hours hold it back.
    if not policy.nudges:
        return Decision(False, "nudges are switched off")
    if policy.review and weekday == REVIEW_WEEKDAY:
        return Decision(False, "review Sunday: the review covers the week")
    if policy.quiet.contains(t):
        return Decision(False, f"quiet hours ({policy.quiet})")
    if t < policy.nudge_at:
        return Decision(False, "not nudge time yet")
    if "evening" in facts.sent or t >= policy.evening_at:
        return Decision(False, "the nudge window closed at the evening close")
    if facts.last_inbound is not None and facts.now - facts.last_inbound < timedelta(
        minutes=ACTIVE_MINUTES
    ):
        return Decision(False, "he is active in the chat already")
    return Decision(True, "the nudge window is open")


# -- the nudge planner -------------------------------------------------------------------


@dataclass(frozen=True)
class NudgeRecord:
    """One nudge from the log, as the planner needs it."""

    item_id: int
    kind: NudgeKind
    day: date
    response: NudgeResponse | None
    snooze_until: date | None


@dataclass(frozen=True)
class NudgePick:
    item: Item
    kind: NudgeKind
    score: float
    reason: str  # a fact for the voice and the plain text: "due tomorrow", "overdue since ..."


def nudge_kind(item: Item, today: date, now: datetime) -> NudgeKind | None:
    """Which kind of nudge an open item qualifies for, if any; the strongest first."""
    if item.status != "table" or not item.project_active:
        return None
    if item.soft_deadline is not None and item.soft_deadline <= today:
        return "follow_up"
    if item.soft_deadline is not None and item.soft_deadline == today + timedelta(days=1):
        return "deadline_tomorrow"
    if (
        is_forgotten(item, now)
        and days_since(item.last_touched_at, now) >= FORGOTTEN_UNTOUCHED_DAYS
    ):
        return "forgotten"
    return None


def nudge_reason(item: Item, kind: NudgeKind, today: date, now: datetime) -> str:
    if kind == "deadline_tomorrow":
        return "due tomorrow"
    if kind == "follow_up":
        assert item.soft_deadline is not None
        if item.soft_deadline == today:
            return "due today"
        return f"overdue since {long_day(item.soft_deadline)}"
    days = int(days_since(item.last_touched_at, now))
    return f"untouched for {days} days, and it is P{item.priority}"


def demoted_kinds(history: Sequence[NudgeRecord]) -> set[NudgeKind]:
    """Kinds whose last DEMOTE_AFTER_IGNORES resolved nudges were all ignored."""
    out: set[NudgeKind] = set()
    for kind in NUDGE_KINDS:
        resolved = [r for r in history if r.kind == kind and r.response is not None]
        resolved.sort(key=lambda r: r.day)
        last = resolved[-DEMOTE_AFTER_IGNORES:]
        if len(last) == DEMOTE_AFTER_IGNORES and all(r.response == "ignored" for r in last):
            out.add(kind)
    return out


def _blocked(item_id: int, history: Sequence[NudgeRecord], today: date) -> bool:
    """Nudged in the last week (a finished snooze excepted), or snoozed until later."""
    mine = sorted((r for r in history if r.item_id == item_id), key=lambda r: r.day)
    if not mine:
        return False
    last = mine[-1]
    if last.snooze_until is not None:
        return last.snooze_until > today
    return (today - last.day).days < SAME_ITEM_DAYS


def plan_nudge(
    items: Collection[Item],
    history: Sequence[NudgeRecord],
    today: date,
    now: datetime,
) -> NudgePick | None:
    """The one item worth a nudge right now, or None. Deterministic: same inputs, same pick.

    `history` is the nudge log (at least the last few weeks). Items he touched today are left
    alone: he is on them already.
    """
    demoted = demoted_kinds(history)
    nudged = {r.item_id for r in history}
    best: NudgePick | None = None
    best_key: tuple[float, date, int] | None = None
    for item in items:
        kind = nudge_kind(item, today, now)
        if kind is None or _blocked(item.id, history, today):
            continue
        if item.last_touched_at.astimezone(now.tzinfo).date() == today:
            continue
        score = item_importance(item.priority, item.project_importance) * KIND_WEIGHT[kind]
        if item.id not in nudged:
            score *= NEVER_NUDGED_BONUS
        if kind in demoted:
            score *= DEMOTION_FACTOR
        # Highest score; then the nearest deadline; then the oldest item.
        key = (-score, item.soft_deadline or date.max, item.id)
        if best_key is None or key < best_key:
            best_key = key
            best = NudgePick(item, kind, score, nudge_reason(item, kind, today, now))
    return best
