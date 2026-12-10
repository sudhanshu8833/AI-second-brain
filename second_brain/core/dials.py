"""The captain's dials: how and when the bot writes first, turned from the chat. Pure functions.

The env (SB_MORNING_AT, SB_EVENING_AT, SB_NUDGE_AT, SB_QUIET_HOURS, SB_PUSH_DAILY_CAP,
SB_REVIEW_AT) sets the defaults; what he says in the chat ("morning note at 7:30", "no more
nudges") is stored as an override in the `settings` table under `push.<dial>`, and the push
engine applies the overrides on every tick. Claude only reads which dial he meant and the value
in his words; code parses, validates and stores it, and says the change back.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import time
from typing import Literal

from second_brain.core.push import PushPolicy, Window, policy_problem

Dial = Literal[
    "morning_at",
    "evening_at",
    "nudge_at",
    "review_at",
    "quiet_hours",
    "nudges",
    "review",
    "daily_cap",
]
DIALS: tuple[Dial, ...] = (
    "morning_at",
    "evening_at",
    "nudge_at",
    "review_at",
    "quiet_hours",
    "nudges",
    "review",
    "daily_cap",
)
# Where an override is kept in the settings table.
SETTING_PREFIX = "push."
# A value that takes the override away: the env default applies again.
DEFAULT = "default"
_DEFAULT_WORDS = frozenset({"default", "reset", "usual", "normal", "back to default"})
# The most unasked messages a day he can allow (a review Sunday needs 3).
MAX_DAILY_CAP = 6
_ON = frozenset({"on", "yes", "true", "1", "enable", "enabled", "resume", "start"})
_OFF = frozenset({"off", "no", "false", "0", "disable", "disabled", "stop", "pause", "none"})
_CLOCK = re.compile(
    r"^(?P<h>\d{1,2})(?:[:.h](?P<m>\d{2}))?\s*(?P<ampm>a\.?m\.?|p\.?m\.?)?$", re.IGNORECASE
)
_RANGE = re.compile(r"\s*(?:-|–|to|till|until)\s*", re.IGNORECASE)
# What each dial is, as he would say it.
LABELS: dict[Dial, str] = {
    "morning_at": "morning note",
    "evening_at": "evening close",
    "nudge_at": "nudge window opens",
    "review_at": "Sunday review",
    "quiet_hours": "quiet hours",
    "nudges": "daily nudge",
    "review": "Sunday review",
    "daily_cap": "most unasked messages a day",
}


class DialError(ValueError):
    """The value cannot be used for that dial; the message says why, in plain words."""


def setting_key(dial: Dial) -> str:
    return SETTING_PREFIX + dial


def parse_clock(raw: str) -> time | None:
    """'7', '7am', '7:30', '07.30', '7.30 pm', '19:00', 'noon', 'midnight' -> a time."""
    text = raw.strip().lower().replace(" ", "")
    if text in ("noon", "midday"):
        return time(12, 0)
    if text == "midnight":
        return time(0, 0)
    match = _CLOCK.match(text)
    if match is None:
        return None
    hour, minute = int(match.group("h")), int(match.group("m") or 0)
    ampm = (match.group("ampm") or "").replace(".", "")
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)


def _clock_text(t: time) -> str:
    return f"{t:%H:%M}"


def normalize(dial: Dial, raw: str) -> str:
    """His value in canonical form ('07:30', '22:00-08:00', 'on', '3'), or DEFAULT.

    Raises DialError with a plain-language reason when it cannot be read.
    """
    text = " ".join(raw.strip().lower().split())
    if text in _DEFAULT_WORDS:
        return DEFAULT
    if dial in ("morning_at", "evening_at", "nudge_at", "review_at"):
        t = parse_clock(text)
        if t is None:
            raise DialError(f'I couldn\'t read "{raw.strip()}" as a time; try "7:30" or "9pm".')
        return _clock_text(t)
    if dial == "quiet_hours":
        if text in _OFF:
            return "off"
        parts = _RANGE.split(text)
        start = parse_clock(parts[0]) if len(parts) == 2 else None
        end = parse_clock(parts[1]) if len(parts) == 2 else None
        if start is None or end is None:
            raise DialError(
                f'I couldn\'t read "{raw.strip()}" as quiet hours; try "22:00-08:00" or '
                '"11pm to 7am".'
            )
        if start == end:
            return "off"
        return f"{_clock_text(start)}-{_clock_text(end)}"
    if dial in ("nudges", "review"):
        if text in _ON:
            return "on"
        if text in _OFF:
            return "off"
        raise DialError(f'"{raw.strip()}" isn\'t on or off.')
    # daily_cap
    try:
        cap = int(text)
    except ValueError:
        raise DialError(f'"{raw.strip()}" isn\'t a number of messages.') from None
    if not 0 <= cap <= MAX_DAILY_CAP:
        raise DialError(f"The daily cap goes from 0 to {MAX_DAILY_CAP} messages.")
    return str(cap)


def value_of(policy: PushPolicy, dial: Dial) -> str:
    """A dial's canonical value in `policy`."""
    if dial == "quiet_hours":
        q = policy.quiet
        return "off" if q.start == q.end else str(q)
    if dial == "nudges":
        return "on" if policy.nudges else "off"
    if dial == "review":
        return "on" if policy.review else "off"
    if dial == "daily_cap":
        return str(policy.daily_cap)
    t: time = getattr(policy, dial)
    return _clock_text(t)


def _apply(policy: PushPolicy, dial: Dial, value: str) -> PushPolicy:
    """`policy` with one canonical value set (DEFAULT is handled by the caller)."""
    if dial == "quiet_hours":
        if value == "off":
            return replace(policy, quiet=Window(time(0, 0), time(0, 0)))
        start, end = value.split("-")
        return replace(policy, quiet=Window(time.fromisoformat(start), time.fromisoformat(end)))
    if dial == "nudges":
        return replace(policy, nudges=value == "on")
    if dial == "review":
        return replace(policy, review=value == "on")
    if dial == "daily_cap":
        return replace(policy, daily_cap=int(value))
    t = time.fromisoformat(value)
    if dial == "morning_at":
        return replace(policy, morning_at=t)
    if dial == "evening_at":
        return replace(policy, evening_at=t)
    if dial == "nudge_at":
        return replace(policy, nudge_at=t)
    return replace(policy, review_at=t)


def apply_overrides(base: PushPolicy, overrides: Mapping[str, str]) -> PushPolicy:
    """The policy the push engine runs: `base` (from the env) with his stored overrides.

    `overrides` is the `push.*` settings (key -> value). Unknown keys and values that no longer
    read are skipped; if the result could not run (the env moved under an override), the base
    policy is used as it is, so a stale override never stops the engine.
    """
    policy = base
    for dial in DIALS:
        raw = overrides.get(setting_key(dial))
        if raw is None:
            continue
        try:
            value = normalize(dial, raw)
        except DialError:
            continue
        if value != DEFAULT:
            policy = _apply(policy, dial, value)
    return base if policy_problem(policy) else policy


@dataclass(frozen=True)
class DialChange:
    dial: Dial
    old: str  # canonical value before
    new: str  # canonical value after
    stored: str | None  # what to keep in settings; None removes the override
    policy: PushPolicy  # the policy with this change applied


def change(base: PushPolicy, overrides: Mapping[str, str], dial: Dial, raw: str) -> DialChange:
    """Turn one dial: validated against the whole policy. Raises DialError when it can't."""
    current = apply_overrides(base, overrides)
    value = normalize(dial, raw)
    if value == DEFAULT:
        rest = {k: v for k, v in overrides.items() if k != setting_key(dial)}
        policy = apply_overrides(base, rest)
        stored = None
    else:
        policy = _apply(current, dial, value)
        stored = value
    problem = policy_problem(policy)
    if problem is not None:
        raise DialError(f"I can't set that: {problem}.")
    return DialChange(dial, value_of(current, dial), value_of(policy, dial), stored, policy)


def _say(dial: Dial, value: str) -> str:
    if dial == "morning_at":
        return f"Your morning note comes at {value}"
    if dial == "evening_at":
        return f"The evening close comes at {value}"
    if dial == "nudge_at":
        return f"The nudge window opens at {value}"
    if dial == "review_at":
        return f"The Sunday review comes at {value}"
    if dial == "quiet_hours":
        if value == "off":
            return "Quiet hours are off: a nudge may come any time in its window"
        return f"Quiet hours are {value}: no nudge then"
    if dial == "nudges":
        return "The daily nudge is on" if value == "on" else "No more nudges"
    if dial == "review":
        return "The Sunday review is on" if value == "on" else "No Sunday review"
    n = int(value)
    if n == 0:
        return "Nothing goes out unasked any more (daily cap 0)"
    return f"At most {n} unasked message{'s' if n != 1 else ''} a day"


def confirm_text(c: DialChange) -> str:
    """'Done: your morning note comes at 07:30 now (it was 07:00).'"""
    said = _say(c.dial, c.new)
    if c.old == c.new:
        return f"{said} already; nothing changed."
    back = ", back to the default" if c.stored is None else ""
    if c.dial in ("nudges", "review"):
        return f"Done: {said[0].lower()}{said[1:]}{back}."
    return f"Done: {said[0].lower()}{said[1:]} now{back} (it was {c.old})."


def describe(policy: PushPolicy, overrides: Mapping[str, str], *, enabled: bool = True) -> str:
    """His dials as they stand, for "what are my settings?" and /settings."""
    changed = {d for d in DIALS if setting_key(d) in overrides}

    def mark(dial: Dial) -> str:
        return " (you set this)" if dial in changed else ""

    quiet = value_of(policy, "quiet_hours")
    lines = [
        "How I write first:",
        f"- Morning note: {value_of(policy, 'morning_at')}{mark('morning_at')}",
        f"- Evening close: {value_of(policy, 'evening_at')}{mark('evening_at')}",
        f"- Daily nudge: {value_of(policy, 'nudges')}, from {value_of(policy, 'nudge_at')} "
        f"until the evening close{mark('nudges') or mark('nudge_at')}",
        f"- Sunday review: {value_of(policy, 'review')}, at {value_of(policy, 'review_at')}"
        f"{mark('review') or mark('review_at')}",
        f"- Quiet hours (no nudge): {quiet}{mark('quiet_hours')}",
        f"- At most {policy.daily_cap} unasked messages a day{mark('daily_cap')}",
    ]
    if not enabled:
        lines.append(
            "Writing first is switched off on the machine (SB_PUSH_ENABLED), so none of these "
            "go out until it is switched back on."
        )
    lines.append(
        'Change one by telling me: "morning note at 7:30", "quiet hours 11pm to 7am", '
        '"no more nudges", "at most 2 messages a day", "evening close back to default".'
    )
    return "\n".join(lines)
