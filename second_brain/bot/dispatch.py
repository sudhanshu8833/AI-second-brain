"""ParsedMessage -> database change -> reply. Telegram-free so it is tested end to end.

This is where "never auto-execute" holds: only a captain message or a captain tap reaches a
mutation, and each one changes only what that message or tap asked for.

Code acts first; then the brain, when there is one, puts the result into words. The day's plan
is voiced, talk is answered instead of filed, a correction takes a wrong filing back, and a
low day goes to the easing coach. Without the brain, or whenever the voice cannot speak, every
reply is the plain Phase 1 text.
"""

from __future__ import annotations

import logging
import random
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from second_brain.bot.brain import Brain
from second_brain.bot.budget import BudgetExhaustedError
from second_brain.bot.claude import PARSE_FAILURES
from second_brain.bot.context import items_line, recent_lines
from second_brain.bot.knowing import refresh_profile, week_facts
from second_brain.core.coaches import Coach, coach_for
from second_brain.core.dials import (
    DIALS,
    DialChange,
    DialError,
    apply_overrides,
    change,
    confirm_text,
    describe,
    setting_key,
)
from second_brain.core.dials import SETTING_PREFIX as DIAL_PREFIX
from second_brain.core.fallback import fallback_parse
from second_brain.core.intake import IdeaCapture, parse_idea
from second_brain.core.markers import Markers, extract_markers
from second_brain.core.model import (
    CONFIDENCE_THRESHOLD,
    DEFAULT_ENERGY,
    DEFAULT_ESTIMATE,
    DEFAULT_PRIORITY,
    ENERGIES,
    ENERGY_SYNONYMS,
    ESTIMATE_BUCKETS,
    MOOD_ALLOWS,
    MOOD_TTL_HOURS,
    SLICE_TTL_MINUTES,
    Energy,
    Item,
    Project,
    round_estimate,
)
from second_brain.core.morning import DayPlan, plan_day
from second_brain.core.notes import note_line, search_terms
from second_brain.core.parse import (
    MAX_TASKS,
    EditPair,
    ItemRef,
    NoteSpec,
    ParseContext,
    ParsedMessage,
    Parser,
    RecentLine,
    SliceLine,
    TaskSpec,
    build_system_prompt,
    build_user_turn,
)
from second_brain.core.profile import render_profile
from second_brain.core.push import SNOOZE_DAYS, NudgeResponse, PushPolicy
from second_brain.core.rank import AskFilter, compose_slice
from second_brain.core.remind import (
    ASK_WHEN,
    SNOOZE_CHOICES,
    Reminder,
    ReminderStatus,
    Unclear,
    When,
    clean_subject,
    resolve_when,
    set_text,
    strip_when,
    time_only,
    when_text,
)
from second_brain.core.render import (
    CHITCHAT_TEXT,
    HELP_TEXT,
    NOT_YET_TEXT,
    PLAIN_BUDGET_NOTE,
    TALK_BUDGET_TEXT,
    TALK_DOWN_TEXT,
    Button,
    Filed,
    NumberedSlice,
    Reply,
    filed_buttons,
    filed_many_buttons,
    filed_many_text,
    filed_text,
    fmt_minutes,
    habit_buttons,
    mood_buttons,
    noted_text,
    recall_text,
    render_day,
    render_slice,
    surfaced_ids,
    voiced_reply,
)
from second_brain.core.review import review_text
from second_brain.core.timeutil import iso_week, local_date, long_day, next_monday, to_db
from second_brain.store.repo import Store, idea_marker

log = logging.getLogger(__name__)

_DIGITS = re.compile(r"^\s*#?(\d{1,6})\s*$")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
# "2h", "1.5 hours", "1h30", "1h 30m", "1 hr 30 min", "45 min", or a bare "45" (minutes).
_DURATION = re.compile(
    r"(?P<h>\d+(?:\.\d+)?)\s*(?:hours?|hrs?|h)(?![a-z])"
    r"(?:\s*(?P<hm>\d+)\s*(?:minutes?|mins?|m)?(?![a-z]))?"
    r"|(?P<m>\d+(?:\.\d+)?)\s*(?:minutes?|mins?|m)?(?![a-z])",
    re.I,
)
MAX_PROJECT_BUTTONS = 3
BUDGET_NOTE = "(This month's AI budget is used up, so I read that without AI.)"
# The parser sees the last few messages of the conversation, so it can tell a reply to the
# bot ("what does it mean?") from a new task.
PARSE_RECENT_MINUTES = 30
PARSE_RECENT_LIMIT = 4
# "That's not a task" looks back this far for his latest filing, and takes it back unnamed
# only when it is this recent; an older one goes back by name.
RETRACT_HOURS = 24
RETRACT_MINUTES = 30
# A recall answer lists at most this many of his items whose titles match.
RECALL_ITEMS = 5
# Statuses an item is still on his list in.
OPEN = ("table", "doing")
# Words he points with that are not part of an item's title: "the dentist one", "that thing".
_FILLER_WORDS = frozenset(
    {"the", "one", "ones", "thing", "task", "item", "that", "this", "for", "and", "about"}
    | {"with", "from", "his", "her", "our", "your", "todo", "stuff"}
)
# "Make that P1" with nothing in progress means the item filed this recently.
THAT_MINUTES = 30
# Intents that a low day turns into the easing coach: him talking, not acting on an item.
EASE_INTENTS = frozenset({"talk", "mood", "ask", "help"})
# The op of a message the bot sends unasked: there is no inbound message it answers.
PUSH_OP = 0
# The evening close asks how today was, in a word; each word's plain line back.
EVENING_WORDS: dict[str, str] = {
    "great": "Great day, logged. Enjoy the evening.",
    "good": "Good day, logged. Rest well.",
    "meh": "Meh, logged. Tomorrow is a fresh table.",
    "rough": "Rough one, logged. Thanks for telling me; go easy on yourself tonight.",
}
# Reminders he asked for. A fired one is still his to answer ("done", "again in an hour") for
# this long; one he just set is still the one "make it 7 instead" or "cancel that" means for
# this long; and "when?" waits this long for his answer.
REMINDER_OPEN_HOURS = 12
REMINDER_JUST_SET_MINUTES = 30
REMIND_ASK_MINUTES = 10
# The parser sees the bot's last message from up to this long ago, so a reply to a nudge or a
# reminder hours later still knows what it answers.
LAST_SENT_HOURS = 12
# Said when the coach cannot speak (the month's budget is spent or the API failed).
GENTLE_TEXT = (
    "That sounds like a heavy start. Let's go slowly today: water, some daylight, and the "
    "daily basics. One small thing below if you feel up to it, and nothing else has to happen."
)


@dataclass(frozen=True)
class RemindAsk:
    """The bot asked "when?" about a reminder; his next message may be just the time."""

    subject: str
    parent_id: int | None
    at: datetime


@dataclass
class ChatState:
    """The 30-minute conversational context: the last list shown and the current item."""

    slice_items: list[int] = field(default_factory=list)
    slice_titles: dict[int, str] = field(default_factory=dict)
    slice_at: datetime | None = None
    slice_filter: AskFilter = field(default_factory=AskFilter)
    slice_offset: int = 0
    slice_is_plan: bool = False
    current_item_id: int | None = None
    # The coach keeps the conversation until this time; each of its turns moves it on.
    coach: Coach | None = None
    coach_until: datetime | None = None
    remind_ask: RemindAsk | None = None

    def live_slice(self, now: datetime) -> list[int]:
        if self.slice_at is None or now - self.slice_at > timedelta(minutes=SLICE_TTL_MINUTES):
            return []
        return self.slice_items

    def take_remind_ask(self, now: datetime) -> RemindAsk | None:
        """The open "when?" question, if it is still fresh; asked once, so it is cleared."""
        ask, self.remind_ask = self.remind_ask, None
        if ask is None or now - ask.at > timedelta(minutes=REMIND_ASK_MINUTES):
            return None
        return ask

    def coaching(self, now: datetime) -> Coach | None:
        if self.coach is None or self.coach_until is None or now > self.coach_until:
            return None
        return self.coach


@dataclass(frozen=True)
class Resolved:
    items: list[Item]
    problem: Reply | None = None


@dataclass(frozen=True)
class NothingToTake:
    """A "that's not a task" with nothing to take back: the plain reply, and the voice's cue."""

    plain: Reply
    action: str


@dataclass(frozen=True)
class Placement:
    """Where and how one task is filed, markers applied."""

    project: Project
    sure: bool
    note: str | None
    title: str
    energy: Energy
    estimate: int
    priority: int
    deadline: date | None
    confidence: float


def _item_found(item: Item, tz: ZoneInfo) -> str:
    """'#12 Book dentist · life-admin · open' for a recall answer."""
    if item.status == "done" and item.done_at is not None:
        state = f"done {long_day(item.done_at.astimezone(tz).date())}"
    else:
        state = {"table": "open", "doing": "in progress"}.get(item.status, item.status)
    return f"#{item.id} {item.title} · {item.project_slug} · {state}"


def priority_from_deadline(deadline: date | None, today: date) -> int:
    """P1 if due within 2 days, P2 within the week, else the default P3."""
    if deadline is None:
        return DEFAULT_PRIORITY
    days = (deadline - today).days
    if days <= 2:
        return 1
    if days < 7:
        return 2
    return DEFAULT_PRIORITY


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:40].strip("-") or "dream"


def _energy_word(value: str) -> Energy | None:
    word = value.strip().lower().lstrip("@")
    for tag in ENERGIES:
        if word == tag or word in ENERGY_SYNONYMS[tag]:
            return tag
    return None


def _minutes(value: str) -> int | None:
    match = _DURATION.search(value)
    if match is None:
        return None
    if match.group("h") is not None:
        minutes = round(float(match.group("h")) * 60 + int(match.group("hm") or 0))
    else:
        minutes = round(float(match.group("m")))
    return minutes if minutes > 0 else None


def _title_words(text: str) -> set[str]:
    return {
        w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in _FILLER_WORDS
    }


def _same_thing(a: str, b: str) -> bool:
    """Two short phrases name the same thing: one holds the other, or every word of one is in
    the other ("the steps" and "do 10K steps"; not "call mom" and "call raj")."""
    x, y = a.lower().strip(), b.lower().strip()
    if not x or not y:
        return False
    if x in y or y in x:
        return True
    wx, wy = _title_words(x), _title_words(y)
    return bool(wx and wy and (wx <= wy or wy <= wx))


# "remind me to call mom" -> "call mom" once the time words are out.
_REMIND_LEAD = re.compile(
    r"^\s*(?:(?:hey|ok(?:ay)?|please|pls|not\s+now|later|no)[\s,]+)*"
    r"(?:remind\s+me|ping\s+me|ask\s+me\s+again|snooze(?:\s+it|\s+that)?)"
    r"(?:\s+again)?(?:\s+(?:to|about|that))?\b",
    re.I,
)


_REMIND_TO = re.compile(r"\bremind\s+me\s+(?:to|about)\s+(.+)$", re.I | re.S)


def _unprompted(text: str) -> str:
    """The subject left in a message once "remind me" and the time words are taken out."""
    return _REMIND_LEAD.sub("", text).strip(" ,.;:-")


def _ask_when_text(subject: str, said: str, reason: str) -> str:
    if said and reason != "no time given":
        return f'I couldn\'t pin down "{said}" ({reason}). {ASK_WHEN}\n(About: {subject})'
    return f"{ASK_WHEN}\n(About: {subject})"


def _reminder_line(reminder: Reminder, now: datetime, tz: ZoneInfo) -> str:
    return f"{when_text(reminder.due_at, now, tz)}: {reminder.subject}"


def _markers_by_task(tasks: Sequence[TaskSpec], lines: Sequence[str]) -> list[Markers]:
    """The markers each task was written with: those on the line its title came from.

    One line holding several tasks ("call raj and email priya #agency !p1") gives them all its
    markers. With several lines, a task takes the markers of the one line its title words
    overlap most; when no line clearly wins it takes none, rather than a neighbour's.
    """
    marked = [extract_markers(line) for line in lines]
    if len(marked) == 1:
        return [marked[0]] * len(tasks)
    out: list[Markers] = []
    for task in tasks:
        words = _title_words(task.title)
        scores = [len(words & _title_words(m.clean_text)) for m in marked]
        best = max(scores, default=0)
        clear = best > 0 and scores.count(best) == 1
        out.append(marked[scores.index(best)] if clear else Markers())
    return out


class Dispatcher:
    def __init__(
        self,
        store: Store,
        parser: Parser,
        clock: Callable[[], datetime] | None = None,
        rng: random.Random | None = None,
        brain: Brain | None = None,
        push_policy: PushPolicy | None = None,
        push_enabled: bool = True,
    ) -> None:
        self.store = store
        self.parser = parser
        self.clock = clock or (lambda: datetime.now(store.tz))
        self.rng = rng or random.SystemRandom()
        self.brain = brain
        # The push engine's defaults (from the env), which his dials override.
        self.push_policy = push_policy or PushPolicy()
        self.push_enabled = push_enabled
        self.state = ChatState()

    # -- entry points -------------------------------------------------------------------

    async def handle_text(self, text: str, telegram_message_id: int | None = None) -> list[Reply]:
        now = self.clock()
        if text.strip().lower() == "more" and self.state.live_slice(now):
            op = self.store.record_message(
                "in", text, now, telegram_message_id, parsed_intent={"intent": "more"}
            )
            if self.state.slice_is_plan:
                return self._slice(AskFilter(), now, op, 0)
            return self._slice(self.state.slice_filter, now, op, self.state.slice_offset + 5)
        idea = parse_idea(text, local_date(now, self.store.tz))
        if idea is not None:
            op = self.store.record_message(
                "in", text, now, telegram_message_id, parsed_intent={"intent": "idea"}
            )
            return [self._idea(idea, now, op)]
        ask = self.state.take_remind_ask(now)
        if ask is not None:
            answer = self._when_answer(ask, text, now, telegram_message_id)
            if answer is not None:
                return answer
            self.state.remind_ask = ask  # not just a time: the parse below may still use it
        shortcut = self._shortcut(text, now)
        if shortcut is not None:
            op = self.store.record_message(
                "in", text, now, telegram_message_id, parsed_intent=shortcut.model_dump(mode="json")
            )
            return await self.dispatch(shortcut, text, now, op)

        ctx = self._parse_context(now)
        system = build_system_prompt(
            self.store.projects(active_only=True), self.store.buckets(), self.store.areas()
        )
        user_turn = build_user_turn(text, ctx, self.store.tz.key)
        try:
            result = await self.parser.parse(text, system, user_turn)
        except BudgetExhaustedError:
            parsed = fallback_parse(text)
            op = self.store.record_message(
                "in",
                text,
                now,
                telegram_message_id,
                parsed_intent={**parsed.model_dump(mode="json"), "fallback": "budget"},
            )
            # No Claude at all from here: the Phase 1 reply, exactly, plus the note.
            replies = await self.dispatch(parsed, text, now, op, voiced=False)
            first = replies[0]
            return [Reply(f"{first.text}\n{BUDGET_NOTE}", first.buttons), *replies[1:]]
        except PARSE_FAILURES as exc:
            log.warning("parse failed: %s", exc)
            self.store.record_message("in", text, now, telegram_message_id)
            return [
                Reply("I couldn't read that just now, so nothing changed. Try again in a minute.")
            ]
        op = self.store.record_message(
            "in",
            text,
            now,
            telegram_message_id,
            parsed_intent=result.parsed.model_dump(mode="json"),
            model_usage=result.usage,
        )
        return await self.dispatch(result.parsed, text, now, op)

    async def handle_tap(self, data: str, telegram_message_id: int | None = None) -> list[Reply]:
        now = self.clock()
        op = self.store.record_message("in", f"tap:{data}", now, telegram_message_id)
        parts = data.split(":")
        verb, args = parts[0], parts[1:]
        try:
            if verb == "eve":
                return await self._evening_word(args[0], now, op)
            return self._tap(verb, args, now, op)
        except (ValueError, IndexError):
            log.warning("bad callback data %r", data)
            return [Reply("That button is out of date.")]

    async def command(
        self, name: str, args_text: str, telegram_message_id: int | None = None
    ) -> list[Reply]:
        """Slash commands: /help (and /start), /mood, /projects, /today, /settings, /profile,
        /reminders."""
        now = self.clock()
        op = self.store.record_message(
            "in", f"/{name} {args_text}".strip(), now, telegram_message_id
        )
        if name == "mood":
            return self.mood_menu()
        if name == "today":
            self._end_coaching()
            return await self.today(now, op, self.brain)
        if name == "projects":
            return self.projects_command(args_text)
        if name == "settings":
            return [self._dials_reply()]
        if name == "profile":
            return self.profile_command(args_text, now)
        if name == "reminders":
            return [self._reminders_list(now)]
        return self.help()

    def help(self) -> list[Reply]:
        return [Reply(HELP_TEXT)]

    def mood_menu(self) -> list[Reply]:
        now = self.clock()
        mood = self.store.current_mood(now)
        if mood is None:
            text = "No mood set, so everything is shown. Pick one:"
        else:
            until = (mood.at + timedelta(hours=MOOD_TTL_HOURS)).astimezone(self.store.tz)
            text = f"Mood: {mood.energy} until {until:%H:%M}. Change it:"
        return [Reply(text, mood_buttons())]

    def projects_command(self, args_text: str) -> list[Reply]:
        """`/projects` lists; `/projects` + lines of `slug | Title | importance | kw, kw` seeds."""
        now = self.clock()
        lines = [ln.strip() for ln in args_text.splitlines() if ln.strip()]
        if not lines:
            return [Reply(self._project_list())]
        created: list[str] = []
        updated: list[str] = []
        errors: list[str] = []
        for line in lines:
            parts = [p.strip() for p in line.split("|")]
            slug = parts[0].lower().lstrip("#")
            if not _SLUG.match(slug):
                errors.append(f"'{parts[0]}': slug must be lowercase letters, digits, dashes")
                continue
            title = parts[1] if len(parts) > 1 and parts[1] else slug
            try:
                importance = int(parts[2]) if len(parts) > 2 and parts[2] else 3
            except ValueError:
                errors.append(f"{slug}: importance must be 1-5")
                continue
            if not 1 <= importance <= 5:
                errors.append(f"{slug}: importance must be 1-5")
                continue
            keywords = (
                [k.strip().lower() for k in parts[3].split(",") if k.strip()]
                if len(parts) > 3
                else []
            )
            area = parts[4].lower() if len(parts) > 4 and parts[4] else None
            if area is not None and self.store.area_by_slug(area) is None:
                areas = ", ".join(a.slug for a in self.store.areas())
                errors.append(f"{slug}: area must be one of {areas}")
                continue
            if self.store.upsert_project(slug, title, importance, keywords, now, area):
                created.append(slug)
            else:
                updated.append(slug)
        out: list[str] = []
        if created:
            out.append(f"Added {', '.join(created)}.")
        if updated:
            out.append(f"Updated {', '.join(updated)}.")
        out.extend(errors)
        out.append("")
        out.append(self._project_list())
        return [Reply("\n".join(out))]

    # -- dispatch -----------------------------------------------------------------------

    async def dispatch(
        self, parsed: ParsedMessage, text: str, now: datetime, op: int, *, voiced: bool = True
    ) -> list[Reply]:
        """Act on one parsed message. `voiced=False` keeps Claude out entirely (budget spent)."""
        brain = self.brain if voiced else None
        intent = parsed.intent
        ask = self.state.take_remind_ask(now)
        if parsed.struggle is not None:
            # One point of his feelings series: he said he was low, stuck or overwhelmed.
            self.store.log_struggle(parsed.struggle, text[:280], now, op)
        if brain is not None and parsed.struggle is not None and intent in EASE_INTENTS:
            return await self._ease(parsed, text, now, op, brain)
        if intent == "dump":
            replies = self._dump(parsed, text, now, op)
            if brain is not None and parsed.struggle is not None:
                filed = "Code just filed what he sent; the receipt is above your reply."
                replies += await self._ease(parsed, text, now, op, brain, action=filed)
            return replies
        if intent == "note":
            replies = self._note(parsed, text, now, op)
            if brain is not None and parsed.struggle is not None:
                kept = "Code just kept what he said as a note; the receipt is above your reply."
                replies += await self._ease(parsed, text, now, op, brain, action=kept)
            return replies
        if intent == "recall":
            return await self._recall(parsed, text, now, op, brain)
        if intent == "ask":
            return await self._ask(parsed, text, now, op, brain)
        if intent == "start":
            self._end_coaching()
            return self._with_items(parsed.item_refs, "start", now, op, self._start)
        if intent == "close":
            self._end_coaching()
            answered = self._reminder_done(parsed, now)
            if answered is not None:
                return [answered]
            return self._with_items(parsed.item_refs, "done", now, op, self._close)
        if intent == "park":
            return self._with_items(parsed.item_refs, "park", now, op, self._park)
        if intent == "drop":
            return self._with_items(parsed.item_refs, "drop", now, op, self._drop)
        if intent == "defer":
            return self._with_items(
                parsed.item_refs,
                "defer",
                now,
                op,
                lambda item, now, op: self._defer(item, parsed.defer_to, now, op),
            )
        if intent == "mood":
            return await self._mood(parsed, text, now, op, brain)
        if intent == "undo":
            return self._undo(now, op)
        if intent == "retract":
            return await self._retract(parsed, text, now, op, brain)
        if intent == "edit":
            return self._edit(parsed.item_refs, parsed.edits, now, op)
        if intent == "help":
            return self.help()
        if intent == "settings":
            return self._settings(parsed, now, op)
        if intent == "remind":
            return [self._remind(parsed, text, now, op, ask)]
        if intent == "unremind":
            return [self._unremind(parsed, now)]
        if intent == "weekly":
            return [self._weekly(now)]
        if intent in NOT_YET_TEXT:
            return [Reply(NOT_YET_TEXT[intent])]
        return await self._talk(text, now, op, brain)

    def _shortcut(self, text: str, now: datetime) -> ParsedMessage | None:
        """A bare number right after a list picks from it, with no model call."""
        live = self.state.live_slice(now)
        match = _DIGITS.match(text)
        if match and not text.strip().startswith("#") and 1 <= int(match.group(1)) <= len(live):
            return ParsedMessage(
                intent="start", item_refs=[ItemRef(kind="list_number", value=match.group(1))]
            )
        return None

    def _parse_context(self, now: datetime) -> ParseContext:
        live = self.state.live_slice(now)
        lines = [
            SliceLine(n, iid, self.state.slice_titles.get(iid, ""))
            for n, iid in enumerate(live, start=1)
        ]
        current = None
        cur_item = self._current_item()
        if cur_item is not None:
            current = SliceLine(0, cur_item.id, cur_item.title)
        recent = recent_lines(
            self.store, now - timedelta(minutes=PARSE_RECENT_MINUTES), PARSE_RECENT_LIMIT
        )
        last_sent = None
        if not any(r.who == "you" for r in recent):
            sent = self.store.last_outbound(now - timedelta(hours=LAST_SENT_HOURS))
            if sent is not None:
                last_sent = RecentLine("you", sent.at, sent.text)
        return ParseContext(
            now=now,
            mood=self.store.current_mood(now),
            last_slice=lines,
            current_item=current,
            recent=recent,
            last_sent=last_sent,
        )

    # -- notes and recall ---------------------------------------------------------------

    def _note(self, parsed: ParsedMessage, text: str, now: datetime, op: int) -> list[Reply]:
        """Keep each thing he asked to remember as its own note, all under one Undo."""
        specs = parsed.notes or [NoteSpec(kind="fact", text=text)]
        with self.store.tx():
            notes = [
                self.store.notes.add_note(
                    spec.kind,
                    spec.text,
                    now=now,
                    project_slug=spec.project_slug,
                    person=spec.person,
                    place=spec.place,
                    resurface_on=spec.resurface_on,
                    source_message_id=op,
                )
                for spec in specs
            ]
        return [Reply(noted_text(notes), [[Button("Undo", f"undo:{op}")]])]

    def _idea(self, idea: IdeaCapture, now: datetime, op: int) -> Reply:
        """'idea: ...' is kept as an idea note by code, with no model call. One tap makes it a
        task on the table."""
        note = self.store.notes.add_note(
            "idea", idea.text, now=now, resurface_on=idea.resurface_on, source_message_id=op
        )
        again = f", see again {long_day(note.resurface_on)}" if note.resurface_on else ""
        return Reply(
            f"Idea kept: {note.text} (idea{again})",
            [[Button("Undo", f"undo:{op}"), Button("Make it a task", f"ideatask:{note.id}")]],
        )

    def _idea_to_task(self, note_id: int, now: datetime, op: int) -> Reply:
        """File a kept idea as a someday task (P4) in the inbox; the idea note stays."""
        note = self.store.notes.get(note_id)
        if note is None or note.kind != "idea" or not self.store.notes.is_active(note_id):
            return Reply("That idea is no longer kept.")
        existing = self.store.item_from_idea(note_id)
        if existing is not None:
            return Reply(f"Already on the table: #{existing.id} {existing.title}")
        inbox = self.store.project_by_slug("inbox")
        assert inbox is not None, "the inbox system project is seeded by migration 001"
        item_id = self.store.create_item(
            title=note.text,
            project_id=inbox.id,
            priority=4,
            estimate_min=DEFAULT_ESTIMATE,
            energy="light",
            soft_deadline=None,
            tag_confidence=0.5,
            source_message_id=op,
            now=now,
            op=op,
            notes=idea_marker(note_id),
        )
        item = self.store.get_item(item_id)
        assert item is not None
        return Reply(filed_text(item, low_confidence=False), filed_buttons(item.id, op, []))

    async def _recall(
        self, parsed: ParsedMessage, text: str, now: datetime, op: int, brain: Brain | None
    ) -> list[Reply]:
        """Search his notes (and his items' titles) in code; the voice answers from the hits."""
        query = parsed.query or text
        terms = search_terms(query)
        notes = self.store.notes.recall(query, project_slug=parsed.project_filter)
        items = self.store.find_items(terms, RECALL_ITEMS)
        tz = self.store.tz
        today = local_date(now, tz)
        label = " ".join(terms)
        plain = recall_text(
            label,
            [note_line(n, today, tz) for n in notes],
            [_item_found(i, tz) for i in items],
        )
        if brain is None:
            return [Reply(plain)]
        said = await brain.recall(now, op, self.state.live_slice(now), text, label, notes, items)
        if said.text is None:
            note = f"\n{PLAIN_BUDGET_NOTE}" if said.budget else ""
            return [Reply(plain + note)]
        return [voiced_reply(said.text, plain if notes or items else None)]

    # -- reminders he asks for -------------------------------------------------------------
    #
    # The parse names the intent, what to remind him of and his time words; from there code
    # owns it: the time is read in code (core.remind), the reminder is kept in the store, the
    # push tick sends it when due, and snoozes, cancels and "done" are code too. No model call
    # past the one parse, and none at all for a bare time answering "when?".

    def _remind(
        self, parsed: ParsedMessage, text: str, now: datetime, op: int, ask: RemindAsk | None
    ) -> Reply:
        """Set a reminder, or put one off again. A time code cannot pin down is asked about."""
        tz = self.store.tz
        said = parsed.remind_when or ""
        subject = clean_subject(parsed.remind_what or "")
        when: When | Unclear = Unclear("no time given")
        if said:
            when = resolve_when(said, now, tz)
        else:
            # No time words from the reading (or no reading: the budget is spent): code reads
            # the whole message, and what is left once "remind me" and the time are out is
            # the subject ("remind me to call mom at 6" -> "call mom").
            when = resolve_when(text, now, tz)
            if isinstance(when, When) and not subject:
                subject = clean_subject(_unprompted(strip_when(text, when)))
            elif not subject:
                named = _REMIND_TO.search(text)
                subject = clean_subject(named.group(1)) if named else ""
        parent_id: int | None = None
        live = self._live_reminder(now)
        if live is not None and (not subject or _same_thing(subject, live.subject)):
            subject, parent_id = live.subject, live.id
        if not subject and ask is not None:
            subject, parent_id = ask.subject, ask.parent_id
        if not subject:
            subject = self._last_sent_subject(now)
        if not subject:
            return Reply(
                'What should I remind you about? Say it with the time, like "remind me at 6pm '
                'to call mom".'
            )
        if isinstance(when, Unclear):
            self.state.remind_ask = RemindAsk(subject, parent_id, now)
            return Reply(_ask_when_text(subject, said, when.reason))
        return self._schedule(subject, when, said or text, now, op, parent_id)

    def _schedule(
        self,
        subject: str,
        when: When,
        said: str,
        now: datetime,
        op: int | None,
        parent_id: int | None,
    ) -> Reply:
        reminder = self.store.add_reminder(
            subject,
            when.at,
            now,
            said=said[:120],
            source_message_id=op or None,
            parent_id=parent_id,
        )
        return Reply(
            set_text(subject, reminder.due_at, now, self.store.tz),
            [[Button("Cancel", f"rem:{reminder.id}:cancel")]],
        )

    def _when_answer(
        self, ask: RemindAsk, text: str, now: datetime, telegram_message_id: int | None
    ) -> list[Reply] | None:
        """His answer to "when?" that is only a time ("6pm", "in 2 hours"): set it, no model."""
        when = resolve_when(text, now, self.store.tz)
        if not isinstance(when, When) or not time_only(text, when):
            return None
        op = self.store.record_message(
            "in",
            text,
            now,
            telegram_message_id,
            parsed_intent={"intent": "remind", "remind_what": ask.subject, "remind_when": text},
        )
        return [self._schedule(ask.subject, when, text, now, op, ask.parent_id)]

    def _live_reminder(self, now: datetime) -> Reminder | None:
        """The reminder he is most likely talking about: one that fired and is unanswered, or
        one he set a moment ago; the more recent of the two."""
        fired = self.store.fired_reminders(now - timedelta(hours=REMINDER_OPEN_HOURS))
        just_set = [
            r
            for r in self.store.pending_reminders()
            if now - r.created_at <= timedelta(minutes=REMINDER_JUST_SET_MINUTES)
        ]
        candidates: list[tuple[datetime, int, Reminder]] = [
            (r.fired_at or r.due_at, r.id, r) for r in fired[:1]
        ]
        candidates += [(r.created_at, r.id, r) for r in just_set]
        if not candidates:
            return None
        return max(candidates, key=lambda c: (c[0], c[1]))[2]

    def _last_sent_subject(self, now: datetime) -> str:
        """What he is putting off when neither he nor the reading named it: the first line of
        the bot's last message."""
        sent = self.store.last_outbound(now - timedelta(hours=LAST_SENT_HOURS))
        if sent is None:
            return ""
        first = next((ln for ln in sent.text.splitlines() if ln.strip()), "")
        return clean_subject(first)

    def _unremind(self, parsed: ParsedMessage, now: datetime) -> Reply:
        """Call off a reminder: the one he names, else the one he is talking about, else the
        only one; with several and nothing to tell them apart, ask which."""
        what = clean_subject(parsed.remind_what or "")
        pending = self.store.pending_reminders()
        fired = self.store.fired_reminders(now - timedelta(hours=REMINDER_OPEN_HOURS))
        target: Reminder | None = None
        if what:
            named = [r for r in [*pending, *fired] if _same_thing(what, r.subject)]
            if len(named) == 1:
                target = named[0]
            elif len(named) > 1:
                return self._which_reminder(named, now)
        if target is None:
            target = self._live_reminder(now)
        if target is None and len(pending) == 1:
            target = pending[0]
        if target is None and pending:
            return self._which_reminder(pending, now)
        if target is None:
            return Reply("No reminders are pending, so nothing changed.")
        return self._end_reminder(target, "cancel", now)

    def _which_reminder(self, reminders: list[Reminder], now: datetime) -> Reply:
        rows = [
            [Button(f"{_reminder_line(r, now, self.store.tz)}"[:60], f"rem:{r.id}:cancel")]
            for r in reminders[:6]
        ]
        return Reply("Which reminder should I cancel?", rows)

    def _end_reminder(self, reminder: Reminder, action: str, now: datetime) -> Reply:
        """Done (he did it) or cancelled (he called it off)."""
        if action == "done":
            if not self.store.close_reminder(reminder.id, "done", now):
                return Reply(f"That reminder is settled already: {reminder.subject}")
            return Reply(f"✓ Done: {reminder.subject}")
        status: ReminderStatus = "done" if reminder.status == "fired" else "cancelled"
        if not self.store.close_reminder(reminder.id, status, now):
            return Reply(f"That reminder is settled already: {reminder.subject}")
        if reminder.status == "fired":
            return Reply(f"Okay, letting it go: {reminder.subject}")
        due = when_text(reminder.due_at, now, self.store.tz)
        return Reply(f"Cancelled. I won't remind you {due}: {reminder.subject}")

    def _reminder_done(self, parsed: ParsedMessage, now: datetime) -> Reply | None:
        """ "done" with no item named, after a reminder fired, answers the reminder. With an
        item in progress, only right after the reminder and only if the item is older."""
        if parsed.item_refs:
            return None
        fired = self.store.fired_reminders(now - timedelta(hours=REMINDER_OPEN_HOURS))
        if not fired:
            return None
        latest = fired[0]
        current = self._current_item()
        if current is not None:
            # An item is in progress too: the reminder wins only when it just went out and he
            # did not start the item after it.
            fired_at = latest.fired_at or latest.due_at
            started = current.started_at
            if now - fired_at > timedelta(minutes=REMINDER_JUST_SET_MINUTES) or (
                started is not None and started > fired_at
            ):
                return None
        return self._end_reminder(latest, "done", now)

    def _reminder_tap(self, reminder_id: int, action: str, now: datetime) -> Reply:
        """Done, Cancel or "Again in ..." under a reminder."""
        reminder = self.store.reminder(reminder_id)
        if reminder is None:
            return Reply("That reminder no longer exists.")
        if action in ("done", "cancel"):
            return self._end_reminder(reminder, action, now)
        said = dict(SNOOZE_CHOICES).get(action)
        if said is None:
            raise ValueError(action)
        if reminder.status not in ("pending", "fired"):
            return Reply(f"That reminder is settled already: {reminder.subject}")
        when = resolve_when(said, now, self.store.tz)
        assert isinstance(when, When), said
        return self._schedule(reminder.subject, when, said, now, None, reminder.id)

    def _reminders_list(self, now: datetime) -> Reply:
        """/reminders: what is still to come, each with a Cancel."""
        pending = self.store.pending_reminders()
        if not pending:
            return Reply(
                'No reminders pending. Ask any time: "remind me in 2 hours to stretch", or '
                '"not now, remind me tonight" after I bring something up.'
            )
        tz = self.store.tz
        lines = ["Reminders still to come:"]
        lines.extend(f"- {_reminder_line(r, now, tz)}" for r in pending)
        rows = [[Button(f"Cancel: {r.subject}"[:60], f"rem:{r.id}:cancel")] for r in pending[:6]]
        return Reply("\n".join(lines), rows)

    # -- the dials, the profile and the week ----------------------------------------------

    def push_overrides(self) -> dict[str, str]:
        return self.store.settings(DIAL_PREFIX)

    def current_push_policy(self) -> PushPolicy:
        """The policy the push engine runs now: the env defaults with his dials applied."""
        return apply_overrides(self.push_policy, self.push_overrides())

    def _dials_reply(self) -> Reply:
        overrides = self.push_overrides()
        policy = apply_overrides(self.push_policy, overrides)
        return Reply(describe(policy, overrides, enabled=self.push_enabled))

    def _settings(self, parsed: ParsedMessage, now: datetime, op: int) -> list[Reply]:
        """Turn the dials he named, each validated by code; say each change back plainly."""
        if not parsed.settings:
            return [self._dials_reply()]
        changes: list[DialChange] = []
        lines: list[str] = []
        overrides = self.push_overrides()
        with self.store.tx():
            for spec in parsed.settings:
                try:
                    c = change(self.push_policy, overrides, spec.dial, spec.value)
                except DialError as exc:
                    lines.append(str(exc))
                    continue
                key = setting_key(c.dial)
                self.store.set_setting(key, c.stored, now)
                if c.stored is None:
                    overrides.pop(key, None)
                else:
                    overrides[key] = c.stored
                changes.append(c)
                lines.append(confirm_text(c))
        if changes and not self.push_enabled:
            lines.append(
                "(Writing first is switched off on the machine, so this takes effect once it "
                "is back on.)"
            )
        buttons: list[list[Button]] = []
        real = [c for c in changes if c.old != c.new]
        if len(real) == 1:
            c = real[0]
            buttons = [[Button("Put it back", f"dial:{c.dial}:{c.old}")]]
        return [Reply("\n".join(lines), buttons)]

    def _dial_tap(self, args: list[str], now: datetime) -> Reply:
        """ "Put it back" under a dial change: set the old value again."""
        typed = next((d for d in DIALS if d == args[0]), None)
        if typed is None:
            raise ValueError(args[0])
        value = ":".join(args[1:])
        overrides = self.push_overrides()
        try:
            c = change(self.push_policy, overrides, typed, value)
        except DialError as exc:
            return Reply(str(exc))
        self.store.set_setting(setting_key(typed), c.stored, now)
        return Reply(confirm_text(c))

    def profile_command(self, args_text: str, now: datetime) -> list[Reply]:
        """`/profile` shows it; `/profile <line>` adds his own line; `/profile drop N` removes
        line N of his own."""
        text = " ".join(args_text.split())
        pins = self.store.profile_pins()
        drop = re.fullmatch(r"(?:drop|remove|forget|delete)\s+#?(\d{1,3})", text, re.I)
        note = ""
        if drop:
            n = int(drop.group(1))
            if not 1 <= n <= len(pins) or not self.store.drop_profile_pin(pins[n - 1][0], now):
                return [Reply(f"There's no line {n} of yours in the profile.")]
            note = f'Dropped: "{pins[n - 1][1]}".\n\n'
        elif text:
            self.store.add_profile_pin(text[:240], now)
            note = f'Added, in your words: "{text[:240]}".\n\n'
        profile = refresh_profile(self.store, now, force=bool(note))
        lines = [note + "What I know about you (rebuilt every week from your notes and days):"]
        lines.append(render_profile(profile, to_him=True))
        lines.append(
            "\nCorrect it: /profile followed by a line in your words adds it (it outranks what "
            "I worked out); /profile drop 2 removes your line 2."
        )
        return [Reply("\n".join(lines))]

    def _weekly(self, now: datetime) -> Reply:
        """ "How was my week?": this week so far, in code's plain words (no model call)."""
        today = local_date(now, self.store.tz)
        monday = today - timedelta(days=today.weekday())
        return Reply(review_text(week_facts(self.store, monday, now)))

    # -- dump ---------------------------------------------------------------------------

    def _dump(self, parsed: ParsedMessage, text: str, now: datetime, op: int) -> list[Reply]:
        """One task files exactly as in Phase 1; several file together under one Undo."""
        tasks = parsed.tasks or [TaskSpec(title=text.strip())]
        if len(tasks) == 1:
            return [self._file_one(tasks[0], text, now, op)]
        return [self._file_many(tasks, text, now, op)]

    def _file_one(self, task: TaskSpec, text: str, now: datetime, op: int) -> Reply:
        markers = extract_markers(text)
        today = local_date(now, self.store.tz)

        if task.bucket_slug and not task.project_slug and not markers.project_slug:
            slug = _slugify(task.bucket_slug)
            kind = task.bucket_kind or "dream"
            if self.store.bucket_exists(slug):
                return Reply(f'"{slug}" is already a bucket. Nothing new filed.')
            self.store.create_bucket(slug, task.title or markers.clean_text, kind, now)
            return Reply(
                f'That reads like a {kind}, not a task. Filed as bucket "{slug}" ({kind}). '
                "Send me a first step whenever you like."
            )

        place = self._place(task, markers, text, today)
        item = self._create(place, now, op)
        choices: list[tuple[int, str]] = []
        if not place.sure:
            for slug in [place.project.slug, *task.alternative_project_slugs, "inbox"]:
                candidate = self.store.project_by_slug(slug)
                if (
                    candidate is not None
                    and candidate.status == "active"
                    and (candidate.id, candidate.slug) not in choices
                ):
                    choices.append((candidate.id, candidate.slug))
            choices = choices[:MAX_PROJECT_BUTTONS]
            if len(choices) < 2:
                choices = []
        return Reply(
            filed_text(item, low_confidence=bool(choices), note=place.note),
            filed_buttons(item.id, op, choices),
        )

    def _file_many(self, tasks: list[TaskSpec], text: str, now: datetime, op: int) -> Reply:
        """Several tasks from one message, each with the markers of the line it came from."""
        today = local_date(now, self.store.tz)
        lines = [ln for ln in text.splitlines() if ln.strip()]
        filed: list[Filed] = []
        for task, markers in zip(tasks, _markers_by_task(tasks, lines), strict=True):
            if task.bucket_slug and not task.project_slug and not markers.project_slug:
                slug = _slugify(task.bucket_slug)
                if self.store.bucket_exists(slug):
                    filed.append(Filed(bucket=slug, note="(already a bucket, nothing new)"))
                else:
                    kind = task.bucket_kind or "dream"
                    self.store.create_bucket(slug, task.title, kind, now)
                    filed.append(Filed(bucket=slug))
                continue
            place = self._place(task, markers, task.title, today)
            item = self._create(place, now, op)
            filed.append(Filed(item=item, guessed=not place.sure, note=place.note))
        receipt = filed_many_text(filed)
        if len(tasks) >= MAX_TASKS:
            receipt += f"\n{MAX_TASKS} is the most I file from one message: send any others again."
        return Reply(receipt, filed_many_buttons(filed, op))

    def _place(self, task: TaskSpec, markers: Markers, text: str, today: date) -> Placement:
        """Where a task goes and its fields: explicit markers win, then the parse, then defaults."""
        note: str | None = None
        project: Project | None = None
        sure = task.confidence >= CONFIDENCE_THRESHOLD
        if markers.project_slug:
            marked = self.store.project_by_slug(markers.project_slug)
            if marked is None or marked.status != "active":
                note = f"No active project #{markers.project_slug}; /projects adds one."
            else:
                project, sure = marked, True
        if project is None and task.project_slug:
            candidate = self.store.project_by_slug(task.project_slug)
            if candidate is not None and candidate.status == "active":
                project = candidate
        if project is None:
            project = self.store.project_by_slug("inbox")
            assert project is not None, "the inbox system project is seeded by migration 001"
        deadline = task.soft_deadline
        return Placement(
            project=project,
            sure=sure,
            note=note,
            title=(task.title or markers.clean_text or text).strip(),
            energy=markers.energy or task.energy or DEFAULT_ENERGY,
            estimate=markers.estimate_min or task.estimate_min or DEFAULT_ESTIMATE,
            priority=markers.priority or task.priority or priority_from_deadline(deadline, today),
            deadline=deadline,
            confidence=max(0.0, min(1.0, task.confidence)),
        )

    def _create(self, place: Placement, now: datetime, op: int) -> Item:
        item_id = self.store.create_item(
            title=place.title,
            project_id=place.project.id,
            priority=place.priority,
            estimate_min=place.estimate,
            energy=place.energy,
            soft_deadline=place.deadline,
            tag_confidence=place.confidence,
            source_message_id=op,
            now=now,
            op=op,
        )
        item = self.store.get_item(item_id)
        assert item is not None
        return item

    # -- ask and the day's plan ---------------------------------------------------------

    async def _ask(
        self, parsed: ParsedMessage, text: str, now: datetime, op: int, brain: Brain | None
    ) -> list[Reply]:
        self._end_coaching()
        mood = self.store.current_mood(now)
        energy = parsed.mood_energy
        minutes = parsed.minutes_available
        if energy is not None:
            self.store.log_mood(energy, minutes, text, now)
        elif mood is not None:
            energy = mood.energy
            if minutes is None:
                minutes = mood.minutes_available
        project_slug = parsed.project_filter.lower() if parsed.project_filter else None
        area_slug = parsed.area_filter.lower() if parsed.area_filter else None
        if project_slug is not None and self.store.area_by_slug(project_slug) is not None:
            area_slug, project_slug = project_slug, None  # "what's on for skills"
        if project_slug is not None and self.store.project_by_slug(project_slug) is None:
            return [Reply(f'No project "{project_slug}". /projects lists them.')]
        if area_slug is not None and self.store.area_by_slug(area_slug) is None:
            areas = ", ".join(a.slug for a in self.store.areas())
            return [Reply(f'No area "{area_slug}". The areas are {areas}.')]
        # The first ask of the day is the day's plan. A stated or implied mood shapes it
        # (plan_day reads the mood); a time window or a project or area asks for a slice.
        whole_day = parsed.minutes_available is None and project_slug is None and area_slug is None
        if whole_day and not self._plan_shown(now):
            return await self.today(now, op, brain, message=text)
        flt = AskFilter(
            mood_energy=energy,
            minutes_available=minutes,
            project_slug=project_slug,
            area_slug=area_slug,
        )
        [listing] = self._slice(flt, now, op, 0)
        if brain is None:
            return [listing]
        said = await brain.table(now, op, self.state.live_slice(now), text, listing.text)
        if said.text is None:
            return [listing]
        return [voiced_reply(said.text, listing.text, listing.buttons, fold=False)]

    def _plan_shown(self, now: datetime) -> bool:
        """Today's plan was shown as a list (a slow start makes one without showing it). A plan
        made for the morning push counts only once the push went out."""
        today = local_date(now, self.store.tz)
        stored = self.store.plan_for(today)
        if stored is None or stored.get("shown", True) is False:
            return False
        return not stored.get("pushed") or "morning" in self.store.pushes_sent(today)

    def plan_seen(self, now: datetime) -> bool:
        """He asked for today's plan himself and saw it, so a morning note would repeat it."""
        stored = self.store.plan_for(local_date(now, self.store.tz))
        return (
            stored is not None
            and stored.get("shown", True) is not False
            and not stored.get("pushed")
        )

    def _plan(self, now: datetime) -> DayPlan:
        """plan_day on today's store: the spine alone decides the day."""
        today = local_date(now, self.store.tz)
        self.store.ensure_rest_days(today, self.rng, now)
        return plan_day(
            items=self.store.open_items(),
            habits=self.store.habits(),
            habits_done=self.store.habits_done(today),
            areas=self.store.areas(),
            mood=self.store.current_mood(now),
            rest_day=self.store.is_rest_day(today),
            now=now,
            today=today,
            assigned_this_week=self.store.assigned_ids(self.store.week_of(now)),
        )

    def _show_plan(
        self, plan: DayPlan, now: datetime, op: int, *, shown: bool, pushed: bool = False
    ) -> NumberedSlice:
        """Store and render the plan. Shown, its numbers become the live list and what it lists
        counts as surfaced. Made but not shown (the slow start the coach eases him into), it
        leaves the list he last saw alone, so its numbers keep meaning what he saw."""
        today = local_date(now, self.store.tz)
        payload = plan.to_payload()
        if not shown:
            payload["shown"] = False
        if pushed:
            payload["pushed"] = True
        self.store.save_plan(today, plan.mode, payload, now)
        open_n = sum(1 for i in self.store.open_items() if i.project_active)
        rendered = render_day(plan, now, today, open_n)
        if not shown:
            return rendered
        self.store.record_surfaced(
            [i.id for i in rendered.numbered if i.status == "table"], now, op
        )
        self.state.slice_items = [i.id for i in rendered.numbered]
        self.state.slice_titles = {i.id: i.title for i in rendered.numbered}
        self.state.slice_at = now
        self.state.slice_filter = AskFilter()
        self.state.slice_offset = 0
        self.state.slice_is_plan = True
        return rendered

    async def today(
        self,
        now: datetime,
        op: int,
        brain: Brain | None = None,
        message: str | None = None,
        *,
        pushed: bool = False,
    ) -> list[Reply]:
        """The day's plan (plan_day), stored with its reasons, numbered for picking.

        With the brain, the plan is spoken as a short morning note and the plain list is
        folded underneath; without it, or when the voice cannot speak, the plain list alone.
        `pushed`: the morning push is sending it unasked (op is then PUSH_OP).
        """
        plan = self._plan(now)
        rendered = self._show_plan(plan, now, op, shown=True, pushed=pushed)
        buttons = habit_buttons(plan.habits)
        if brain is None:
            return [Reply(rendered.text, buttons)]
        said = await brain.morning(now, op, self.state.live_slice(now), message, pushed=pushed)
        if said.text is not None:
            return [voiced_reply(said.text, rendered.text, buttons)]
        plain = f"{rendered.text}\n{PLAIN_BUDGET_NOTE}" if said.budget else rendered.text
        return [Reply(plain, buttons)]

    # -- the brain: talk, the easing coach, taking a filing back --------------------------

    async def _talk(
        self,
        text: str,
        now: datetime,
        op: int,
        brain: Brain | None,
        action: str | None = None,
        plain: Reply | None = None,
    ) -> list[Reply]:
        """Answer him. The coach keeps the conversation while its session lasts.

        `plain` is the reply when the voice cannot speak; without it, an honest line saying so.
        """
        if brain is None:
            return [plain or Reply(CHITCHAT_TEXT)]
        live = self.state.live_slice(now)
        coach = self.state.coaching(now)
        if coach is not None:
            said = await brain.coach(
                coach, now, op, live, text, struggle=None, first_turn=False, action=action
            )
            if said.text is not None:
                self.state.coach_until = now + timedelta(minutes=coach.session_minutes)
        else:
            said = await brain.talk(now, op, live, text, action)
        if said.text is not None:
            return [Reply(said.text)]
        if plain is not None:
            return [plain]
        return [Reply(TALK_BUDGET_TEXT if said.budget else TALK_DOWN_TEXT)]

    async def _ease(
        self,
        parsed: ParsedMessage,
        text: str,
        now: datetime,
        op: int,
        brain: Brain,
        action: str | None = None,
    ) -> list[Reply]:
        """A low, stuck or overwhelmed moment: a slow start, voiced by the easing coach.

        Code makes the day gentle (a light mood, so plan_day gives the daily habits and one
        small win); the coach eases him in and keeps the conversation for a while. The list is
        shown only when he asked for it.
        """
        session = self.state.coaching(now)
        asked = parsed.intent == "ask"
        if session is not None and not asked:  # already easing him in: keep talking
            return await self._talk(text, now, op, brain, action)
        coach = session or coach_for(parsed.struggle)
        self.store.log_mood("light", parsed.minutes_available, text, now)
        plan = self._plan(now)
        rendered = self._show_plan(plan, now, op, shown=asked)
        said = await brain.coach(
            coach,
            now,
            op,
            self.state.live_slice(now),
            text,
            struggle=parsed.struggle,
            first_turn=session is None,
            action=action,
        )
        if said.text is not None:
            self.state.coach = coach
            self.state.coach_until = now + timedelta(minutes=coach.session_minutes)
            if asked:
                return [voiced_reply(said.text, rendered.text, habit_buttons(plan.habits))]
            return [Reply(said.text)]
        # The coach could not speak: the gentle plan, plainly and kindly.
        if not asked:
            rendered = self._show_plan(plan, now, op, shown=True)
        note = f"\n{PLAIN_BUDGET_NOTE}" if said.budget else ""
        return [Reply(f"{GENTLE_TEXT}\n\n{rendered.text}{note}", habit_buttons(plan.habits))]

    def _end_coaching(self) -> None:
        """He is back in the day (asked for the table, started or closed something)."""
        self.state.coach = None
        self.state.coach_until = None

    async def _retract(
        self, parsed: ParsedMessage, text: str, now: datetime, op: int, brain: Brain | None
    ) -> list[Reply]:
        """ "That's not a task": take the filing back off his list, with an Undo for the undo.

        Unnamed, it means the filing he just made, one from the last half hour. An older filing
        goes back only by name, so a stray "this isn't a task" in the evening never empties the
        morning's filing; the voice asks instead.
        """
        named = [r for r in parsed.item_refs if r.kind != "that"]
        target: list[Item] | NothingToTake
        if named:
            resolved = self._resolve(named, "drop", now)
            if resolved.problem is not None:
                return [resolved.problem]
            target = [i for i in resolved.items if i.status in OPEN]
            if not target:
                names = items_line(resolved.items)
                target = NothingToTake(
                    Reply(f"Nothing to take back: {names} is already done or off your list."),
                    f"He says {names} was not a task, but it is already done or off his list, "
                    "so code changed nothing and there is nothing to take back.",
                )
        else:
            target = self._last_filing(now)
        if isinstance(target, NothingToTake):
            return await self._talk(text, now, op, brain, target.action, target.plain)
        items = target
        for item in items:
            self.store.mutate_item(
                item.id, {"status": "dropped"}, "dropped", now, op, extra={"action": "retract"}
            )
            if self.state.current_item_id == item.id:
                self.state.current_item_id = None
        names = items_line(items)
        undo = [[Button("Undo", f"undo:{op}")]]
        plain = Reply(f"Took {names} off your list. Undo if it was a task after all.", undo)
        action = (
            f"Code just took {names} off his list: he says it was not a task, so the filing "
            "was a mistake. The message you are writing carries an Undo button right under your "
            'words ("the Undo below" puts it back).'
        )
        [reply] = await self._talk(text, now, op, brain, action, plain)
        return [Reply(reply.text, undo)]

    def _last_filing(self, now: datetime) -> list[Item] | NothingToTake:
        """What an unnamed "that's not a task" takes back: his newest filing, if he made it in
        the last half hour and it is still on his list. Otherwise what to say instead."""
        since = now - timedelta(hours=RETRACT_HOURS)
        window = timedelta(minutes=RETRACT_MINUTES)
        newest = self.store.recent_filings(since, 1)
        filing = newest[0][1] if newest else []
        filed_at = max((i.created_at for i in filing), default=None)
        dream = self.store.newest_bucket(since)
        if (
            dream is not None
            and now - dream.created_at <= window
            and (filed_at is None or dream.created_at >= filed_at)
        ):
            return NothingToTake(
                Reply(
                    f'Right, that went in as a dream (bucket "{dream.slug}"), not a task, so '
                    "nothing is on your list for it."
                ),
                f"He says something was not a task. The last thing he sent was saved as a dream "
                f'(bucket "{dream.slug}": {dream.title}), not filed as a task, so nothing went on '
                "his list and code changed nothing.",
            )
        if filed_at is None:
            return NothingToTake(
                Reply("Nothing got filed, so there's nothing to take back."),
                "He says something was not a task, but none of his messages in the last day were "
                "filed: nothing was filed, so code changed nothing. Tell him that plainly; never "
                "apologize for a filing that did not happen, and don't offer to take anything "
                "else back.",
            )
        still_open = [i for i in filing if i.status in OPEN]
        if not still_open:
            names = items_line(filing)
            return NothingToTake(
                Reply(f"Nothing to take back: {names} is already done or off your list."),
                f"He says something was not a task, but his last filing, {names}, is already "
                "done or off his list, so code changed nothing.",
            )
        if now - filed_at <= window:
            return still_open
        names = items_line(still_open)
        at = f"{filed_at.astimezone(self.store.tz):%H:%M}"
        say = f'"#{still_open[0].id} isn\'t a task"'
        return NothingToTake(
            Reply(
                "Nothing was filed in the last half hour, so I changed nothing. "
                f"If you mean {names} from {at}, say {say}."
            ),
            f"He says something was not a task, but nothing was filed in the last "
            f"{RETRACT_MINUTES} minutes, so code changed nothing. His latest filing is {names}, "
            f"from {at}: ask whether he means that; {say} takes it back.",
        )

    def _slice(self, flt: AskFilter, now: datetime, op: int, offset: int) -> list[Reply]:
        """Compose, render and remember one page of the table; "more" asks for the next."""
        today = local_date(now, self.store.tz)
        items = self.store.open_items()
        week = self.store.week_of(now)
        sl = compose_slice(items, now, today, flt, self.store.assigned_ids(week), offset)
        if offset and not sl.shown:
            return [Reply("That's everything that fits.")]
        in_scope = [i for i in items if i.project_active and flt.scopes(i)]
        doing_n = sum(1 for i in in_scope if i.status == "doing")
        open_n = len(in_scope)
        rendered = render_slice(sl, flt, now, today, doing_n, open_n, offset)
        self.store.record_surfaced(surfaced_ids(sl), now, op)

        self.state.slice_items = [i.id for i in rendered.numbered]
        self.state.slice_titles = {i.id: i.title for i in rendered.numbered}
        self.state.slice_at = now
        self.state.slice_filter = flt
        self.state.slice_offset = offset
        self.state.slice_is_plan = False
        return [Reply(rendered.text)]

    # -- item references ----------------------------------------------------------------

    def _current_item(self) -> Item | None:
        if self.state.current_item_id is not None:
            item = self.store.get_item(self.state.current_item_id)
            if item is not None and item.status == "doing":
                return item
        doing = [i for i in self.store.open_items() if i.status == "doing"]
        return doing[0] if len(doing) == 1 else None

    def _resolve(self, refs: list[ItemRef], verb: str, now: datetime) -> Resolved:
        if not refs:
            current = self._current_item()
            if current is not None:
                return Resolved([current])
            doing = [i for i in self.store.open_items() if i.status == "doing"]
            if doing:
                return Resolved([], self._which(doing, verb))
            return Resolved([], Reply(f'Nothing is in progress. Which one? e.g. "{verb} 41".'))

        found: list[Item] = []
        for ref in refs:
            item: Item | None = None
            value = ref.value.strip().lstrip("#")
            if ref.kind == "that":
                item = self._current_item()
                if item is None:
                    return Resolved([], Reply("Which one? Nothing is in progress."))
            elif ref.kind == "list_number":
                live = self.state.live_slice(now)
                if not value.isdigit():
                    return Resolved([], Reply(f'Which one is "{ref.value}"?'))
                n = int(value)
                if 1 <= n <= len(live):
                    item = self.store.get_item(live[n - 1])
                elif not live:
                    return Resolved([], Reply("That list has expired. Use the #id, or ask again."))
                else:
                    item = self.store.get_item(n)
            elif ref.kind == "id":
                if not value.isdigit():
                    return Resolved([], Reply(f'Which one is "{ref.value}"?'))
                item = self.store.get_item(int(value))
                if item is None:
                    return Resolved([], Reply(f"There is no #{value}."))
            else:
                matches = self._match_title(value)
                if not matches:
                    return Resolved([], Reply(f'No open item matches "{ref.value}".'))
                if len(matches) > 1:
                    return Resolved([], self._which(matches, verb))
                item = matches[0]
            if item is None:
                return Resolved([], Reply(f"There is no #{value}."))
            if item.id not in {i.id for i in found}:
                found.append(item)
        return Resolved(found)

    def _match_title(self, fragment: str) -> list[Item]:
        """Open items whose title holds the fragment, or all its words ("the dentist one" finds
        "Book a dentist appointment": filler words don't have to be in the title)."""
        words = [
            w
            for w in re.findall(r"[a-z0-9]+", fragment.lower())
            if len(w) > 2 and w not in _FILLER_WORDS
        ]
        frag = fragment.lower().strip()
        out: list[Item] = []
        for item in self.store.open_items():
            title = item.title.lower()
            if (frag and frag in title) or (words and all(w in title for w in words)):
                out.append(item)
        return out

    def _which(self, items: list[Item], verb: str) -> Reply:
        rows = [[Button(f"#{i.id} {i.title}"[:60], f"{verb}:{i.id}")] for i in items[:6]]
        return Reply("Which one?", rows)

    def _with_items(
        self,
        refs: list[ItemRef],
        verb: str,
        now: datetime,
        op: int,
        action: Callable[[Item, datetime, int], Reply],
    ) -> list[Reply]:
        resolved = self._resolve(refs, verb, now)
        if resolved.problem is not None:
            return [resolved.problem]
        replies = [action(item, now, op) for item in resolved.items]
        return [
            Reply("\n".join(r.text for r in replies), [row for r in replies for row in r.buttons])
        ]

    # -- start / close / park / drop / defer --------------------------------------------

    def _start(self, item: Item, now: datetime, op: int) -> Reply:
        if item.status == "doing":
            self.state.current_item_id = item.id
            return Reply(f"#{item.id} {item.title} is already in progress.")
        if item.status in ("done", "dropped"):
            return Reply(f"#{item.id} {item.title} is {item.status} already.")
        picked = item.id in self.state.slice_items
        self.store.mutate_item(
            item.id,
            {"status": "doing", "started_at": to_db(now), "surfaced_count": 0},
            "picked" if picked else "started",
            now,
            op,
        )
        self.state.current_item_id = item.id
        return Reply(
            f'#{item.id} {item.title} → doing. Say "done" when it is, or "park" to put it back.'
        )

    def _close(self, item: Item, now: datetime, op: int) -> Reply:
        if item.status == "done":
            return Reply(f"#{item.id} {item.title} is done already.")
        if item.status == "dropped":
            return Reply(f"#{item.id} {item.title} was dropped. Nothing changed.")
        self.store.mutate_item(item.id, {"status": "done", "done_at": to_db(now)}, "done", now, op)
        if self.state.current_item_id == item.id:
            self.state.current_item_id = None
        return Reply(f"#{item.id} {item.title} ✓")

    def _park(self, item: Item, now: datetime, op: int) -> Reply:
        if item.status != "doing":
            return Reply(f"#{item.id} {item.title} isn't in progress. Nothing changed.")
        self.store.mutate_item(
            item.id,
            {"status": "table", "started_at": None},
            "touched",
            now,
            op,
            extra={"action": "park"},
        )
        if self.state.current_item_id == item.id:
            self.state.current_item_id = None
        return Reply(f"#{item.id} {item.title} → back on the table.")

    def _drop(self, item: Item, now: datetime, op: int, confirmed: bool = False) -> Reply:
        if item.status in ("done", "dropped"):
            return Reply(f"#{item.id} {item.title} is {item.status} already.")
        if item.priority <= 2 and not confirmed:
            return Reply(
                f"#{item.id} {item.title} is P{item.priority}. Drop it for good?",
                [[Button("Drop it", f"dropok:{item.id}"), Button("Keep", "keep")]],
            )
        self.store.mutate_item(item.id, {"status": "dropped"}, "dropped", now, op)
        if self.state.current_item_id == item.id:
            self.state.current_item_id = None
        return Reply(f"#{item.id} {item.title} dropped.")

    def _defer(self, item: Item, defer_to: date | None, now: datetime, op: int) -> Reply:
        if item.status in ("done", "dropped"):
            return Reply(f"#{item.id} {item.title} is {item.status} already.")
        today = local_date(now, self.store.tz)
        target = defer_to or next_monday(today)
        if target <= today:
            return Reply(f'Defer #{item.id} to when? "{long_day(target)}" isn\'t later than today.')
        changes: dict[str, Any] = {"soft_deadline": target.isoformat()}
        if item.status == "doing":
            changes.update(status="table", started_at=None)
        current_week = self.store.week_of(now)
        target_week = iso_week(target)
        self.store.mutate_item(
            item.id,
            changes,
            "deferred",
            now,
            op,
            assign_week=target_week if target_week > current_week else None,
        )
        if self.state.current_item_id == item.id:
            self.state.current_item_id = None
        return Reply(f"#{item.id} {item.title} deferred to {long_day(target)}.")

    # -- mood, edit and undo ------------------------------------------------------------

    async def _mood(
        self, parsed: ParsedMessage, text: str, now: datetime, op: int, brain: Brain | None
    ) -> list[Reply]:
        """Code sets the mood (and so what the table shows); the brain says it back to him."""
        if parsed.mood_energy is None:
            return self.mood_menu()
        energy, minutes = parsed.mood_energy, parsed.minutes_available
        plain = self._set_mood(energy, minutes, text, now)
        if brain is None:
            return [plain]
        return await self._talk(
            text, now, op, brain, self._mood_action(energy, minutes, now), plain
        )

    def _mood_action(self, energy: Energy, minutes: int | None, now: datetime) -> str:
        until = (now + timedelta(hours=MOOD_TTL_HOURS)).astimezone(self.store.tz)
        window = f" with {minutes} min free" if minutes else ""
        if energy == "deep":
            shows = "everything"
        else:
            allowed = [e for e in ENERGIES if e in MOOD_ALLOWS[energy]]
            shows = f"only {', '.join(allowed)} work"
        line = (
            f"Code set his mood to {energy}{window} until {until:%H:%M}; his table shows {shows}."
        )
        if energy == "light":
            line += " A plan made in a light mood is a slow start: daily habits and one small win."
        if not self._plan_shown(now):
            line += " He has not seen today's plan yet; \"what's on my table\" brings it."
        return line

    def _set_mood(self, energy: Energy, minutes: int | None, raw: str, now: datetime) -> Reply:
        self.store.log_mood(energy, minutes, raw, now)
        until = (now + timedelta(hours=MOOD_TTL_HOURS)).astimezone(self.store.tz)
        window = f", {fmt_minutes(minutes)}" if minutes else ""
        return Reply(
            f'Mood: {energy}{window} until {until:%H:%M}. Ask "what\'s on my table" '
            "to see what fits."
        )

    def _edit(
        self, refs: list[ItemRef], edits: list[EditPair], now: datetime, op: int
    ) -> list[Reply]:
        """ "41 is deep not admin", "make that P1": change fields by text, under one Undo."""
        if not edits:
            return [Reply('What should change? e.g. "41 is deep", "make it P1", "#12 is coinova".')]
        named = [r for r in refs if r.kind != "that"]
        if named:
            resolved = self._resolve(named, "edit", now)
            if resolved.problem is not None:
                return [resolved.problem]
            items = resolved.items
        else:
            that = self._that(now)
            if that is None:
                return [Reply('Which one? e.g. "41 is deep" or "#41 P1".')]
            items = [that]
        lines: list[str] = []
        changed = False
        for item in items:
            if item.status in ("done", "dropped"):
                lines.append(f"#{item.id} {item.title} is {item.status}. Nothing changed.")
                continue
            changes, shown, problems = self._edit_changes(edits)
            if changes:
                self.store.mutate_item(item.id, changes, "edited", now, op)
                changed = True
                title = changes.get("title", item.title)
                lines.append(f"#{item.id} {title} → {', '.join(shown)}.")
            lines.extend(problems)
        buttons = [[Button("Undo", f"undo:{op}")]] if changed else []
        return [Reply("\n".join(lines) or "Nothing changed.", buttons)]

    def _edit_changes(self, edits: list[EditPair]) -> tuple[dict[str, Any], list[str], list[str]]:
        changes: dict[str, Any] = {}
        shown: list[str] = []
        problems: list[str] = []
        for edit in edits:
            value = edit.value.strip()
            if edit.field == "title" and value:
                changes["title"] = value
                shown.append(f'"{value}"')
            elif edit.field == "project":
                project = self.store.project_by_slug(value.lower().lstrip("#"))
                if project is None or project.status != "active":
                    problems.append(f'No active project "{value}". /projects lists them.')
                else:
                    changes["project_id"] = project.id
                    shown.append(project.slug)
            elif edit.field == "energy":
                energy = _energy_word(value)
                if energy is None:
                    problems.append(f'"{value}" isn\'t an energy: deep, light, admin or social.')
                else:
                    changes["energy"] = energy
                    shown.append(energy)
            elif edit.field == "estimate":
                minutes = _minutes(value)
                if minutes is None:
                    problems.append(f'How long is "{value}"? e.g. 30m or 2h.')
                else:
                    changes["estimate_min"] = round_estimate(minutes)
                    shown.append(fmt_minutes(changes["estimate_min"]))
            elif edit.field == "priority":
                match = re.search(r"[1-4]", value)
                if match is None:
                    problems.append(f'"{value}" isn\'t a priority: P1 to P4.')
                else:
                    changes["priority"] = int(match.group())
                    shown.append(f"P{match.group()}")
            elif edit.field == "deadline":
                if value.lower() in ("", "none", "no deadline", "null"):
                    changes["soft_deadline"] = None
                    shown.append("no deadline")
                    continue
                try:
                    day = date.fromisoformat(value)
                except ValueError:
                    problems.append(f'Which day is "{value}"?')
                    continue
                changes["soft_deadline"] = day.isoformat()
                shown.append(f"by {long_day(day)}")
        return changes, shown, problems

    def _that(self, now: datetime) -> Item | None:
        """ "That": whichever came up last, the item in progress or the one item he filed in the
        last half hour ("book dentist", then "make that P1", edits the dentist)."""
        current = self._current_item()
        filed: Item | None = None
        for _, filing in self.store.recent_filings(now - timedelta(minutes=THAT_MINUTES), 1):
            open_ = [i for i in filing if i.status in OPEN]
            if len(open_) == 1:
                filed = open_[0]
        if current is None or filed is None:
            return current or filed
        started = current.started_at or current.last_touched_at
        return filed if filed.created_at > started else current

    def _undo(self, now: datetime, op: int, target: int | None = None) -> list[Reply]:
        """Undo one change from the last 10 minutes: items refiled or reverted, notes forgotten.

        With no `target`, the newest change, whether it filed or changed items or kept notes.
        """
        if target is None:
            newest = [*self.store.undoable_ops(now)[:1], *self.store.notes.undoable_ops(now)[:1]]
            target = max(newest, default=None)
        forgotten = self.store.notes.undo(target, now) if target is not None else []
        changes = self.store.undo(now, op, target) if target is not None else []
        if not changes and not forgotten and target is not None:
            return [Reply("Too late to undo that one (10 minutes), or it is undone already.")]
        if not changes and not forgotten:
            return [Reply("Nothing to undo from the last 10 minutes.")]
        lines = []
        for ch in changes:
            item = self.store.get_item(ch.item_id)
            status = item.status if item else "?"
            what = "filing removed" if ch.kind == "created" else f"back to {status}"
            lines.append(f"Undone: #{ch.item_id} {ch.title}, {what}.")
            if self.state.current_item_id == ch.item_id and status != "doing":
                self.state.current_item_id = None
        lines.extend(f"Forgotten: {n.text}" for n in forgotten)
        return [Reply("\n".join(lines))]

    # -- taps ---------------------------------------------------------------------------

    def _tap(self, verb: str, args: list[str], now: datetime, op: int) -> list[Reply]:
        if verb in ("start", "done"):
            self._end_coaching()
        if verb == "undo":
            return self._undo(now, op, int(args[0]) if args else None)
        if verb == "keep":
            return [Reply("Kept. Nothing changed.")]
        if verb == "mood":
            energy = args[0]
            if energy not in ENERGIES:
                raise ValueError(energy)
            return [self._set_mood(energy, None, f"tap:{energy}", now)]
        if verb == "habit":
            return [self._habit_done(int(args[0]), now)]
        if verb == "nudge":
            return [self._nudge_tap(int(args[0]), args[1], now, op)]
        if verb == "ideatask":
            return [self._idea_to_task(int(args[0]), now, op)]
        if verb == "dial":
            return [self._dial_tap(args, now)]
        if verb == "rem":
            return [self._reminder_tap(int(args[0]), args[1], now)]

        item = self.store.get_item(int(args[0]))
        if item is None:
            return [Reply("That item no longer exists.")]
        if verb == "proj":
            return [self._set_field(item, "project", args[1], now, op)]
        if verb == "edit":
            return [
                Reply(
                    f"Edit #{item.id} {item.title}:",
                    [
                        [
                            Button("Project", f"ef:{item.id}:project"),
                            Button("Energy", f"ef:{item.id}:energy"),
                            Button("Time", f"ef:{item.id}:estimate"),
                            Button("Priority", f"ef:{item.id}:priority"),
                        ]
                    ],
                )
            ]
        if verb == "ef":
            return [self._field_menu(item, args[1])]
        if verb == "ev":
            return [self._set_field(item, args[1], args[2], now, op)]
        if verb == "start":
            return [self._start(item, now, op)]
        if verb == "done":
            return [self._close(item, now, op)]
        if verb == "park":
            return [self._park(item, now, op)]
        if verb == "drop":
            return [self._drop(item, now, op)]
        if verb == "dropok":
            return [self._drop(item, now, op, confirmed=True)]
        if verb == "defer":
            return [self._defer(item, None, now, op)]
        raise ValueError(verb)

    def _nudge_tap(self, nudge_id: int, action: str, now: datetime, op: int) -> Reply:
        """Start, Done, Snooze or Drop under a nudge: the change, and his answer logged."""
        found = self.store.nudge(nudge_id)
        if found is None:
            return Reply("That nudge is out of date.")
        item_id, _ = found
        item = self.store.get_item(item_id)
        if item is None:
            return Reply("That item no longer exists.")
        if action == "snooze":
            until = local_date(now, self.store.tz) + timedelta(days=SNOOZE_DAYS)
            self.store.respond_to_nudge(nudge_id, "snooze", now, snooze_until=until)
            return Reply(
                f"Snoozed. I'll leave #{item.id} {item.title} alone until {long_day(until)}."
            )
        response: NudgeResponse
        if action == "start":
            self._end_coaching()
            reply, response = self._start(item, now, op), "start"
        elif action == "done":
            self._end_coaching()
            reply, response = self._close(item, now, op), "done"
        elif action == "drop":
            reply, response = self._drop(item, now, op), "drop"
        else:
            raise ValueError(action)
        self.store.respond_to_nudge(nudge_id, response, now)
        return reply

    async def _evening_word(self, word: str, now: datetime, op: int) -> list[Reply]:
        """His one word for the day, from the evening close: logged, and one line back."""
        if word not in EVENING_WORDS:
            raise ValueError(word)
        self.store.log_evening_word(local_date(now, self.store.tz), word, now)
        plain = Reply(EVENING_WORDS[word])
        if self.brain is None:
            return [plain]
        action = (
            f'He tapped "{word}" as his one word for today, answering your evening close; code '
            "logged it. Say one warm line back to that word, and stop: no next step, no plan, no "
            "question."
        )
        return await self._talk(f"(tapped: {word})", now, op, self.brain, action, plain)

    def _habit_done(self, habit_id: int, now: datetime) -> Reply:
        habit = self.store.habit_by_id(habit_id)
        if habit is None:
            return Reply("That habit is no longer tracked.")
        if self.store.log_habit(habit_id, local_date(now, self.store.tz), now):
            return Reply(f"✓ {habit.title}, done for today.")
        return Reply(f"{habit.title} is already done today.")

    def _field_menu(self, item: Item, fld: str) -> Reply:
        if fld == "project":
            projects = self.store.projects(active_only=True)
            buttons = [Button(p.slug, f"proj:{item.id}:{p.id}") for p in projects]
        elif fld == "energy":
            buttons = [Button(e, f"ev:{item.id}:energy:{e}") for e in ENERGIES]
        elif fld == "estimate":
            buttons = [
                Button(fmt_minutes(m), f"ev:{item.id}:estimate:{m}") for m in ESTIMATE_BUCKETS
            ]
        elif fld == "priority":
            buttons = [Button(f"P{p}", f"ev:{item.id}:priority:{p}") for p in (1, 2, 3, 4)]
        else:
            raise ValueError(fld)
        rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
        return Reply(f"#{item.id} {fld}:", rows)

    def _set_field(self, item: Item, fld: str, value: str, now: datetime, op: int) -> Reply:
        if item.status in ("done", "dropped"):
            return Reply(f"#{item.id} {item.title} is {item.status}. Nothing changed.")
        if fld == "project":
            project = self.store.project_by_id(int(value))
            if project is None or project.status != "active":
                return Reply("That project is not active.")
            changes: dict[str, Any] = {"project_id": project.id}
            shown = project.slug
        elif fld == "energy":
            if value not in ENERGIES:
                raise ValueError(value)
            changes, shown = {"energy": value}, value
        elif fld == "estimate":
            minutes = int(value)
            if minutes not in ESTIMATE_BUCKETS:
                raise ValueError(value)
            changes, shown = {"estimate_min": minutes}, fmt_minutes(minutes)
        elif fld == "priority":
            priority = int(value)
            if priority not in (1, 2, 3, 4):
                raise ValueError(value)
            changes, shown = {"priority": priority}, f"P{priority}"
        else:
            raise ValueError(fld)
        self.store.mutate_item(item.id, changes, "edited", now, op)
        return Reply(f"#{item.id} → {shown}. Done.")

    def _project_list(self) -> str:
        lines = ["Projects by area (slug · importance):"]
        projects = self.store.projects()
        groups: list[tuple[str | None, str]] = [
            (a.slug, f"{a.title} ({a.slug})" + (", daily" if a.kind == "daily" else ""))
            for a in self.store.areas()
        ]
        groups.append((None, "No area"))
        for area_slug, heading in groups:
            members = [p for p in projects if p.area_slug == area_slug]
            if not members:
                continue
            lines.append("")
            lines.append(heading)
            for p in members:
                tag = " · system" if p.is_system else ""
                status = "" if p.status == "active" else f" · {p.status}"
                kw = f" · {', '.join(p.keywords)}" if p.keywords else ""
                lines.append(f"- {p.slug} · {p.importance}{tag}{status}{kw}")
        return "\n".join(lines)
