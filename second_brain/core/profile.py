"""The profile: who he is, as code reads it from what he told the brain and what he did. Pure.

Built once a week from his memory notes (the people, places, decisions, ideas and words that
keep coming up), his projects and how much happened on each lately, his habits, his feelings
over the last four weeks, and the lines he gave it himself ("/profile ..."), which come first
and outrank anything inferred. No model writes it: every line is counted or quoted. The voice
reads the rendered text in its system prompt, so replies are grounded in who he is.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta, tzinfo

from second_brain.core.model import Area, Project
from second_brain.core.notes import Note, search_terms

# How far back activity and themes are read.
WINDOW_DAYS = 28
THEME_DAYS = 90
FOCUS_MAX = 5
PEOPLE_MAX = 6
PLACES_MAX = 4
THEMES_MAX = 6
QUOTES_MAX = 3
QUOTE_CHARS = 140
# A word is a theme when it comes up in at least this many of his notes.
THEME_MIN_NOTES = 2
THEME_MIN_CHARS = 4
# The rendered profile is cut to this many characters (the system prompt stays small).
PROFILE_CHARS = 2200
# Words that say nothing about him on their own.
_FLAT_WORDS_TEXT = """
    about actually after again also always another around back because been before better
    bit cost costs day days decided doing done dont every feel feeling felt from going gonna
    good great have idea ideas into just keep kind later like little lot make many maybe
    month much near need needs next nothing only over really right same should since some
    still sure take than that them then there these thing think this those time today told
    tomorrow until very want wants week weeks well what when where which while will with
    would year years
"""
_FLAT_WORDS = frozenset(_FLAT_WORDS_TEXT.split())


@dataclass(frozen=True)
class Focus:
    slug: str
    title: str
    area: str | None  # area title
    activity: int  # things that happened on it in the window


@dataclass(frozen=True)
class Mention:
    name: str
    notes: int
    last: str  # ISO date of the latest note naming it
    latest: str  # what the latest note says


@dataclass(frozen=True)
class Profile:
    built_on: str  # ISO date
    pins: list[str] = field(default_factory=list)
    focus: list[Focus] = field(default_factory=list)
    people: list[Mention] = field(default_factory=list)
    places: list[Mention] = field(default_factory=list)
    themes: list[str] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    ideas: list[str] = field(default_factory=list)
    habits: list[tuple[str, int]] = field(default_factory=list)  # (habit, days done in window)
    feelings: str = ""  # the summary line, worded for the voice
    feelings_to_him: str = ""  # the same, worded for him
    notes_total: int = 0

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, body: str) -> Profile:
        raw = json.loads(body)
        return cls(
            built_on=raw["built_on"],
            pins=list(raw.get("pins", [])),
            focus=[Focus(**f) for f in raw.get("focus", [])],
            people=[Mention(**m) for m in raw.get("people", [])],
            places=[Mention(**m) for m in raw.get("places", [])],
            themes=list(raw.get("themes", [])),
            decisions=list(raw.get("decisions", [])),
            ideas=list(raw.get("ideas", [])),
            habits=[(str(h), int(d)) for h, d in raw.get("habits", [])],
            feelings=raw.get("feelings", ""),
            feelings_to_him=raw.get("feelings_to_him", ""),
            notes_total=int(raw.get("notes_total", 0)),
        )


def _quote(text: str, limit: int = QUOTE_CHARS) -> str:
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rsplit(" ", 1)[0] + "…"


def _mentions(notes: Sequence[Note], attr: str, limit: int, tz: tzinfo) -> list[Mention]:
    groups: dict[str, list[Note]] = {}
    spellings: dict[str, Counter[str]] = {}
    for n in notes:
        name = getattr(n, attr)
        if not name:
            continue
        key = name.casefold()
        groups.setdefault(key, []).append(n)
        spellings.setdefault(key, Counter())[name] += 1
    # The spelling he uses most; a capitalised one when it is a tie ("Raj" over "raj").
    names = {
        key: max(forms, key=lambda f: (forms[f], f != f.lower(), f))
        for key, forms in spellings.items()
    }
    out: list[Mention] = []
    for key, group in groups.items():
        latest = max(group, key=lambda n: (n.created_at, n.id))
        out.append(
            Mention(
                name=names[key],
                notes=len(group),
                last=latest.created_at.astimezone(tz).date().isoformat(),
                latest=_quote(latest.text),
            )
        )
    out.sort(key=lambda m: (m.notes, m.last), reverse=True)
    return out[:limit]


def _themes(notes: Sequence[Note], skip: set[str]) -> list[str]:
    seen: Counter[str] = Counter()
    for n in notes:
        words = {
            w
            for w in search_terms(n.text, limit=None)
            if len(w) >= THEME_MIN_CHARS and not w.isdigit()
        }
        seen.update(w for w in words if w not in skip and w not in _FLAT_WORDS)
    ranked = sorted(
        (w for w, c in seen.items() if c >= THEME_MIN_NOTES), key=lambda w: (-seen[w], w)
    )
    return ranked[:THEMES_MAX]


def build_profile(
    *,
    today: date,
    tz: tzinfo,
    notes: Sequence[Note],
    activity: Mapping[str, int],
    projects: Sequence[Project],
    areas: Sequence[Area],
    habits: Sequence[tuple[str, int]] = (),
    feelings: str = "",
    feelings_to_him: str = "",
    pins: Sequence[str] = (),
) -> Profile:
    """`notes`: his active notes; `activity`: project slug -> what happened on it lately (item
    events and notes in the last WINDOW_DAYS days); `habits`: (habit, days done in the window);
    `feelings`: the summary line for the window; `pins`: his own lines, oldest first."""
    area_titles = {a.slug: a.title for a in areas}
    work = [p for p in projects if p.status == "active" and not p.is_system]
    busy = [p for p in work if activity.get(p.slug, 0) > 0]
    busy.sort(key=lambda p: (-activity.get(p.slug, 0), -p.importance, p.slug))
    focus = [
        Focus(p.slug, p.title, area_titles.get(p.area_slug or ""), activity.get(p.slug, 0))
        for p in busy[:FOCUS_MAX]
    ]

    people = _mentions(notes, "person", PEOPLE_MAX, tz)
    places = _mentions(notes, "place", PLACES_MAX, tz)

    since = today - timedelta(days=THEME_DAYS)
    recent = [n for n in notes if n.created_at.astimezone(tz).date() >= since]
    skip: set[str] = set()
    for n in notes:
        for name in (n.person, n.place, n.project_slug):
            if name:
                skip.update(search_terms(name.replace("-", " ")))
    for p in projects:
        skip.update(search_terms(p.slug.replace("-", " ")))

    def latest(kind: str) -> list[str]:
        picked = sorted(
            (n for n in notes if n.kind == kind), key=lambda n: (n.created_at, n.id), reverse=True
        )
        return [_quote(n.text) for n in picked[:QUOTES_MAX]]

    return Profile(
        built_on=today.isoformat(),
        pins=[_quote(p, 240) for p in pins],
        focus=focus,
        people=people,
        places=places,
        themes=_themes(recent, skip),
        decisions=latest("decision"),
        ideas=latest("idea"),
        habits=[(h, d) for h, d in habits],
        feelings=feelings,
        feelings_to_him=feelings_to_him,
        notes_total=len(notes),
    )


def render_profile(p: Profile, *, to_him: bool = False) -> str:
    """The compact block the voice reads: facts, one per line, his own lines first. `to_him`:
    worded for the captain himself (/profile), with his own lines numbered for "drop N"."""
    his, he = ("your", "you") if to_him else ("his", "he")
    talks = "talk" if to_him else "talks"
    lines: list[str] = [f"(Built {p.built_on} from {p.notes_total} notes and {his} last 4 weeks.)"]
    if p.pins:
        if to_him:
            lines.append("Your own lines (these outrank anything below):")
            lines.extend(f"  {n}. {pin}" for n, pin in enumerate(p.pins, start=1))
        else:
            lines.append("He told you directly (these outrank anything below):")
            lines.extend(f"  - {pin}" for pin in p.pins)
    if p.focus:
        parts = [
            f"{f.title}{f' ({f.area})' if f.area else ''}, {f.activity} "
            f"thing{'s' if f.activity != 1 else ''}"
            for f in p.focus
        ]
        lines.append(f"Where {his} time went lately, busiest first: " + "; ".join(parts) + ".")
    else:
        lines.append(f"Where {his} time went lately: nothing recorded on {his} projects yet.")
    if p.people:
        lines.append(f"People {he} {talks} about:")
        lines.extend(
            f"  - {m.name} ({m.notes} note{'s' if m.notes != 1 else ''}, last {m.last}): {m.latest}"
            for m in p.people
        )
    if p.places:
        lines.append(f"Places {he} {talks} about:")
        lines.extend(f"  - {m.name} (last {m.last}): {m.latest}" for m in p.places)
    if p.themes:
        lines.append(f"Words that keep coming up in {his} notes: " + ", ".join(p.themes) + ".")
    if p.decisions:
        lines.append(f"{his.capitalize()} latest decisions: " + " | ".join(p.decisions))
    if p.ideas:
        lines.append(f"{his.capitalize()} latest ideas: " + " | ".join(p.ideas))
    if p.habits:
        lines.append(
            "Daily habits in the last 4 weeks: "
            + ", ".join(f"{h} {d} of 28 days" for h, d in p.habits)
            + "."
        )
    feelings = p.feelings_to_him if to_him else p.feelings
    if feelings:
        lines.append(feelings)
    text = "\n".join(lines)
    if len(text) > PROFILE_CHARS:
        text = text[: PROFILE_CHARS - 1].rsplit("\n", 1)[0] + "\n…"
    return text
