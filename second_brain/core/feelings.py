"""His feelings over time: the recorded series and a plain summary of it. Pure functions.

The series is what he said, nothing inferred: his one word at the evening close, the moments he
said he was low, stuck or overwhelmed, and the feelings he asked the brain to remember. Code
scores the words it knows (the evening words, the struggles) on a small scale so a trend can be
read; a feeling note keeps its words and no score. No diagnosis, ever: the summary counts and
compares, and the voice is told to do no more.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal

FeelingSource = Literal["evening", "struggle", "note"]
Trend = Literal["lighter", "steady", "heavier", "unknown"]

# The evening close's words, from heavy to bright.
EVENING_SCORES: dict[str, int] = {"great": 2, "good": 1, "meh": 0, "rough": -2}
# A moment he said he was struggling.
STRUGGLE_SCORES: dict[str, int] = {"low": -1, "stuck": -1, "overwhelmed": -1}
# A window's average day must move this much against the window before it to be a trend.
TREND_DELTA = 0.5
# A window needs this many scored days to compare at all.
TREND_MIN_DAYS = 2
NOTE_SNIPPETS = 3
SNIPPET_CHARS = 120
_STRUGGLE_WORDS = {"low": "low", "stuck": "stuck", "overwhelmed": "overwhelmed"}


@dataclass(frozen=True)
class Feeling:
    """One point of the series."""

    day: date  # local day it was said
    at: datetime
    source: FeelingSource
    label: str  # the evening word, the struggle, or "note"
    score: int | None  # -2 .. 2, None for a note
    said: str | None = None  # his words, for a note or a struggle


@dataclass(frozen=True)
class FeelingSummary:
    start: date
    end: date  # inclusive
    words: Counter[str] = field(default_factory=Counter)  # evening words in the window
    struggles: Counter[str] = field(default_factory=Counter)
    notes: list[str] = field(default_factory=list)  # his latest feeling notes, newest first
    average: float | None = None  # mean daily score in the window
    previous: float | None = None  # the same, for the window before it
    trend: Trend = "unknown"
    scored_days: int = 0

    @property
    def empty(self) -> bool:
        return not (self.words or self.struggles or self.notes)


def score_of(source: FeelingSource, label: str) -> int | None:
    if source == "evening":
        return EVENING_SCORES.get(label)
    if source == "struggle":
        return STRUGGLE_SCORES.get(label)
    return None


def _daily(series: Sequence[Feeling], start: date, end: date) -> dict[date, float]:
    by_day: dict[date, list[int]] = {}
    for f in series:
        if f.score is not None and start <= f.day <= end:
            by_day.setdefault(f.day, []).append(f.score)
    return {d: sum(s) / len(s) for d, s in by_day.items()}


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if len(values) >= TREND_MIN_DAYS else None


def summarize(series: Sequence[Feeling], today: date, days: int = 7) -> FeelingSummary:
    """The last `days` days up to `today`, against the `days` before them."""
    start = today - timedelta(days=days - 1)
    before_start, before_end = start - timedelta(days=days), start - timedelta(days=1)
    inside = [f for f in series if start <= f.day <= today]
    now_days = _daily(series, start, today)
    average = _mean(list(now_days.values()))
    previous = _mean(list(_daily(series, before_start, before_end).values()))
    trend: Trend = "unknown"
    if average is not None and previous is not None:
        delta = average - previous
        trend = (
            "lighter" if delta >= TREND_DELTA else "heavier" if delta <= -TREND_DELTA else "steady"
        )
    notes = [
        f.said
        for f in sorted(inside, key=lambda f: f.at, reverse=True)
        if f.source == "note" and f.said
    ][:NOTE_SNIPPETS]
    return FeelingSummary(
        start=start,
        end=today,
        words=Counter(f.label for f in inside if f.source == "evening"),
        struggles=Counter(f.label for f in inside if f.source == "struggle"),
        notes=notes,
        average=average,
        previous=previous,
        trend=trend,
        scored_days=len(now_days),
    )


def _times(n: int) -> str:
    return "once" if n == 1 else "twice" if n == 2 else f"{n} times"


def summary_line(s: FeelingSummary, label: str, *, to_him: bool = False) -> str:
    """'Last 7 days: evening words good 3, rough 1; said he was stuck twice; lighter than the
    stretch before.' Facts only; `label` names the window. `to_him`: worded for the captain
    himself ("you") rather than for the voice ("he")."""
    he, was, felt = ("you", "you were", "you felt") if to_him else ("he", "he was", "he felt")
    if s.empty:
        return f"{label}: nothing recorded about how {felt}."
    parts: list[str] = []
    if s.words:
        order = [w for w in EVENING_SCORES if w in s.words]
        parts.append("evening words " + ", ".join(f"{w} {s.words[w]}" for w in order))
    if s.struggles:
        said = ", ".join(
            f"{_STRUGGLE_WORDS.get(k, k)} {_times(n)}" for k, n in s.struggles.most_common()
        )
        parts.append(f"said {was} {said}")
    if s.trend == "lighter":
        parts.append("lighter than the stretch before")
    elif s.trend == "heavier":
        parts.append("heavier than the stretch before")
    elif s.trend == "steady":
        parts.append("about the same as the stretch before")
    line = f"{label}: " + "; ".join(parts) if parts else label + ":"
    if s.notes:
        quoted = "; ".join(f'"{_clip(n)}"' for n in s.notes)
        keep = "you asked me to keep" if to_him else f"{he} asked you to keep"
        line += f"{';' if parts else ''} feelings {keep}: {quoted}"
    return line + "."


def _clip(text: str) -> str:
    flat = " ".join(text.split())
    if len(flat) <= SNIPPET_CHARS:
        return flat
    return flat[: SNIPPET_CHARS - 1].rsplit(" ", 1)[0] + "…"
