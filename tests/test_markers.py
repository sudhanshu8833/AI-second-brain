from __future__ import annotations

import pytest

from second_brain.core.markers import extract_markers
from second_brain.core.model import round_estimate


def test_all_markers() -> None:
    m = extract_markers("write the pooling spec #shankhanadha @deep ~2h !p1")
    assert (m.project_slug, m.energy) == ("shankhanadha", "deep")
    assert (m.estimate_min, m.priority) == (120, 1)
    assert m.clean_text == "write the pooling spec"


def test_no_markers() -> None:
    m = extract_markers("book dentist")
    assert (m.project_slug, m.energy, m.estimate_min, m.priority) == (None, None, None, None)
    assert m.clean_text == "book dentist"


@pytest.mark.parametrize(
    ("text", "minutes"),
    [("x ~20m", 30), ("x ~45", 60), ("x ~1.5h", 120), ("x ~15 min", 15), ("x ~9h", 240)],
)
def test_time_marker_rounds_up_to_a_bucket(text: str, minutes: int) -> None:
    assert extract_markers(text).estimate_min == minutes


def test_markers_need_a_word_boundary() -> None:
    m = extract_markers("email bob@deep.com about issue#4 and C#")
    assert m.energy is None
    assert m.project_slug is None


def test_priority_short_form() -> None:
    assert extract_markers("ship it !2").priority == 2


def test_round_estimate() -> None:
    assert [round_estimate(m) for m in (1, 15, 16, 31, 61, 121, 500)] == [
        15,
        15,
        30,
        60,
        120,
        240,
        240,
    ]
