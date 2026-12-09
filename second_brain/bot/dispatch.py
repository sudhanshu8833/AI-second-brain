"""ParsedMessage -> database change -> reply. Telegram-free so it is tested end to end.

This is where "never auto-execute" holds: only a captain message or a captain tap reaches a
mutation, and each one changes only what that message or tap asked for.
"""

from __future__ import annotations

import logging
import random
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from second_brain.bot.budget import BudgetExhaustedError
from second_brain.bot.claude import PARSE_FAILURES
from second_brain.core.fallback import fallback_parse
from second_brain.core.markers import extract_markers
from second_brain.core.model import (
    CONFIDENCE_THRESHOLD,
    DEFAULT_ENERGY,
    DEFAULT_ESTIMATE,
    DEFAULT_PRIORITY,
    ENERGIES,
    ESTIMATE_BUCKETS,
    MOOD_TTL_HOURS,
    SLICE_TTL_MINUTES,
    Energy,
    Item,
)
from second_brain.core.morning import plan_day
from second_brain.core.parse import (
    ItemRef,
    ParseContext,
    ParsedMessage,
    Parser,
    SliceLine,
    build_system_prompt,
    build_user_turn,
)
from second_brain.core.rank import AskFilter, compose_slice
from second_brain.core.render import (
    CHITCHAT_TEXT,
    HELP_TEXT,
    NOT_YET_TEXT,
    Button,
    Reply,
    filed_buttons,
    filed_text,
    fmt_minutes,
    habit_buttons,
    mood_buttons,
    render_day,
    render_slice,
    surfaced_ids,
)
from second_brain.core.timeutil import iso_week, local_date, long_day, next_monday, to_db
from second_brain.store.repo import Store

log = logging.getLogger(__name__)

_DIGITS = re.compile(r"^\s*#?(\d{1,6})\s*$")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
MAX_PROJECT_BUTTONS = 3
BUDGET_NOTE = "(This month's AI budget is used up, so I read that without AI.)"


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

    def live_slice(self, now: datetime) -> list[int]:
        if self.slice_at is None or now - self.slice_at > timedelta(minutes=SLICE_TTL_MINUTES):
            return []
        return self.slice_items


@dataclass(frozen=True)
class Resolved:
    items: list[Item]
    problem: Reply | None = None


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


class Dispatcher:
    def __init__(
        self,
        store: Store,
        parser: Parser,
        clock: Callable[[], datetime] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.store = store
        self.parser = parser
        self.clock = clock or (lambda: datetime.now(store.tz))
        self.rng = rng or random.SystemRandom()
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
        shortcut = self._shortcut(text, now)
        if shortcut is not None:
            op = self.store.record_message(
                "in", text, now, telegram_message_id, parsed_intent=shortcut.model_dump(mode="json")
            )
            return self.dispatch(shortcut, text, now, op)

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
            replies = self.dispatch(parsed, text, now, op)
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
        return self.dispatch(result.parsed, text, now, op)

    def handle_tap(self, data: str, telegram_message_id: int | None = None) -> list[Reply]:
        now = self.clock()
        op = self.store.record_message("in", f"tap:{data}", now, telegram_message_id)
        parts = data.split(":")
        verb, args = parts[0], parts[1:]
        try:
            return self._tap(verb, args, now, op)
        except (ValueError, IndexError):
            log.warning("bad callback data %r", data)
            return [Reply("That button is out of date.")]

    def command(
        self, name: str, args_text: str, telegram_message_id: int | None = None
    ) -> list[Reply]:
        """Slash commands: /help (and /start), /mood, /projects, /today."""
        now = self.clock()
        op = self.store.record_message(
            "in", f"/{name} {args_text}".strip(), now, telegram_message_id
        )
        if name == "mood":
            return self.mood_menu()
        if name == "today":
            return self.today(now, op)
        if name == "projects":
            return self.projects_command(args_text)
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

    def dispatch(self, parsed: ParsedMessage, text: str, now: datetime, op: int) -> list[Reply]:
        intent = parsed.intent
        if intent == "dump":
            return self._dump(parsed, text, now, op)
        if intent == "ask":
            return self._ask(parsed, text, now, op)
        if intent == "start":
            return self._with_items(parsed.item_refs, "start", now, op, self._start)
        if intent == "close":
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
            return self._mood(parsed, text, now)
        if intent == "undo":
            return self._undo(now, op)
        if intent == "help":
            return self.help()
        if intent in NOT_YET_TEXT:
            return [Reply(NOT_YET_TEXT[intent])]
        return [Reply(CHITCHAT_TEXT)]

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
        return ParseContext(
            now=now, mood=self.store.current_mood(now), last_slice=lines, current_item=current
        )

    # -- dump ---------------------------------------------------------------------------

    def _dump(self, parsed: ParsedMessage, text: str, now: datetime, op: int) -> list[Reply]:
        markers = extract_markers(text)
        today = local_date(now, self.store.tz)

        if parsed.bucket_slug and not parsed.project_slug and not markers.project_slug:
            slug = _slugify(parsed.bucket_slug)
            kind = parsed.bucket_kind or "dream"
            title = parsed.title or markers.clean_text
            if self.store.bucket_exists(slug):
                return [Reply(f'"{slug}" is already a bucket. Nothing new filed.')]
            self.store.create_bucket(slug, title, kind, now)
            return [
                Reply(
                    f'That reads like a {kind}, not a task. Filed as bucket "{slug}" '
                    f"({kind}). Dump a first step whenever you like."
                )
            ]

        note: str | None = None
        project = None
        sure = parsed.confidence >= CONFIDENCE_THRESHOLD
        if markers.project_slug:
            project = self.store.project_by_slug(markers.project_slug)
            if project is None or project.status != "active":
                note = f"No active project #{markers.project_slug}; /projects adds one."
            else:
                sure = True
        if project is None and parsed.project_slug:
            candidate = self.store.project_by_slug(parsed.project_slug)
            if candidate is not None and candidate.status == "active":
                project = candidate
        if project is None:
            project = self.store.project_by_slug("inbox")
            assert project is not None, "the inbox system project is seeded by migration 001"

        energy: Energy = markers.energy or parsed.energy or DEFAULT_ENERGY
        estimate = markers.estimate_min or parsed.estimate_min or DEFAULT_ESTIMATE
        deadline = parsed.soft_deadline
        priority = markers.priority or parsed.priority or priority_from_deadline(deadline, today)
        title = (parsed.title or markers.clean_text or text).strip()
        confidence = max(0.0, min(1.0, parsed.confidence))

        item_id = self.store.create_item(
            title=title,
            project_id=project.id,
            priority=priority,
            estimate_min=estimate,
            energy=energy,
            soft_deadline=deadline,
            tag_confidence=confidence,
            source_message_id=op,
            now=now,
            op=op,
        )
        item = self.store.get_item(item_id)
        assert item is not None
        choices: list[tuple[int, str]] = []
        if not sure:
            for slug in [project.slug, *parsed.alternative_project_slugs, "inbox"]:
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
        return [
            Reply(
                filed_text(item, low_confidence=bool(choices), note=note),
                filed_buttons(item_id, op, choices),
            )
        ]

    # -- ask ----------------------------------------------------------------------------

    def _ask(self, parsed: ParsedMessage, text: str, now: datetime, op: int) -> list[Reply]:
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
        plain = (
            parsed.mood_energy is None
            and parsed.minutes_available is None
            and project_slug is None
            and area_slug is None
        )
        if plain and self.store.plan_for(local_date(now, self.store.tz)) is None:
            return self.today(now, op)
        flt = AskFilter(
            mood_energy=energy,
            minutes_available=minutes,
            project_slug=project_slug,
            area_slug=area_slug,
        )
        return self._slice(flt, now, op, 0)

    def today(self, now: datetime, op: int) -> list[Reply]:
        """The day's plan (plan_day), stored with its reasons, numbered for picking."""
        today = local_date(now, self.store.tz)
        self.store.ensure_rest_days(today, self.rng, now)
        habits = self.store.habits()
        plan = plan_day(
            items=self.store.open_items(),
            habits=habits,
            habits_done=self.store.habits_done(today),
            areas=self.store.areas(),
            mood=self.store.current_mood(now),
            rest_day=self.store.is_rest_day(today),
            now=now,
            today=today,
            assigned_this_week=self.store.assigned_ids(self.store.week_of(now)),
        )
        self.store.save_plan(today, plan.mode, plan.to_payload(), now)
        rendered = render_day(plan, now, today)
        self.store.record_surfaced(
            [i.id for i in rendered.numbered if i.status == "table"], now, op
        )
        self.state.slice_items = [i.id for i in rendered.numbered]
        self.state.slice_titles = {i.id: i.title for i in rendered.numbered}
        self.state.slice_at = now
        self.state.slice_filter = AskFilter()
        self.state.slice_offset = 0
        self.state.slice_is_plan = True
        return [Reply(rendered.text, habit_buttons(plan.habits))]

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
        words = [w for w in re.findall(r"[a-z0-9]+", fragment.lower()) if len(w) > 2]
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

    # -- mood and undo ------------------------------------------------------------------

    def _mood(self, parsed: ParsedMessage, text: str, now: datetime) -> list[Reply]:
        if parsed.mood_energy is None:
            return self.mood_menu()
        return [self._set_mood(parsed.mood_energy, parsed.minutes_available, text, now)]

    def _set_mood(self, energy: Energy, minutes: int | None, raw: str, now: datetime) -> Reply:
        self.store.log_mood(energy, minutes, raw, now)
        until = (now + timedelta(hours=MOOD_TTL_HOURS)).astimezone(self.store.tz)
        window = f", {fmt_minutes(minutes)}" if minutes else ""
        return Reply(
            f'Mood: {energy}{window} until {until:%H:%M}. Ask "what\'s on my table" '
            "to see what fits."
        )

    def _undo(self, now: datetime, op: int, target: int | None = None) -> list[Reply]:
        changes = self.store.undo(now, op, target)
        if not changes and target is not None:
            return [Reply("Too late to undo that one (10 minutes), or it is undone already.")]
        if not changes:
            return [Reply("Nothing to undo from the last 10 minutes.")]
        lines = []
        for ch in changes:
            item = self.store.get_item(ch.item_id)
            status = item.status if item else "?"
            what = "filing removed" if ch.kind == "created" else f"back to {status}"
            lines.append(f"Undone: #{ch.item_id} {ch.title}, {what}.")
            if self.state.current_item_id == ch.item_id and status != "doing":
                self.state.current_item_id = None
        return [Reply("\n".join(lines))]

    # -- taps ---------------------------------------------------------------------------

    def _tap(self, verb: str, args: list[str], now: datetime, op: int) -> list[Reply]:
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
