"""Explicit markers in a dump win over inference (plan section 2.1).

`#project  @energy  ~2h / ~45m  !p1`. Date phrases ("by fri") are resolved by the parser.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import cast

from second_brain.core.model import ENERGIES, Energy, round_estimate

_PROJECT = re.compile(r"(?<!\S)#([a-z0-9][a-z0-9-]*)\b", re.IGNORECASE)
_ENERGY = re.compile(r"(?<!\S)@(deep|light|admin|social)\b", re.IGNORECASE)
_TIME = re.compile(
    r"(?<!\S)~(\d+(?:\.\d+)?)\s*(h|hr|hrs|hours?|m|min|mins|minutes?)?\b", re.IGNORECASE
)
_PRIORITY = re.compile(r"(?<!\S)!p?([1-4])\b", re.IGNORECASE)


@dataclass(frozen=True)
class Markers:
    project_slug: str | None = None
    energy: Energy | None = None
    estimate_min: int | None = None
    priority: int | None = None
    clean_text: str = ""


def extract_markers(text: str) -> Markers:
    """Pull explicit markers out of `text`; `clean_text` is the text without them."""
    project = _PROJECT.search(text)
    energy = _ENERGY.search(text)
    time = _TIME.search(text)
    priority = _PRIORITY.search(text)

    estimate: int | None = None
    if time:
        amount = float(time.group(1))
        unit = (time.group(2) or "m").lower()
        minutes = amount * 60 if unit.startswith("h") else amount
        estimate = round_estimate(max(round(minutes), 1))

    energy_value: Energy | None = None
    if energy:
        word = energy.group(1).lower()
        if word in ENERGIES:
            energy_value = cast(Energy, word)

    clean = text
    for pattern in (_PROJECT, _ENERGY, _TIME, _PRIORITY):
        clean = pattern.sub("", clean, count=1)
    clean = re.sub(r"\s{2,}", " ", clean).strip()

    return Markers(
        project_slug=project.group(1).lower() if project else None,
        energy=energy_value,
        estimate_min=estimate,
        priority=int(priority.group(1)) if priority else None,
        clean_text=clean,
    )
