"""The day's plan through the dispatcher: first plain ask, /today, habits, rest days, areas."""

from __future__ import annotations

from datetime import date, datetime

from second_brain.bot.dispatch import Dispatcher
from second_brain.core.model import Energy
from second_brain.core.render import Reply
from second_brain.jobs import roll_rest_days
from second_brain.store.repo import Store
from tests.conftest import IST, NOW, TODAY, Clock


def add(store: Store, title: str, project: str, priority: int = 3, energy: Energy = "light") -> int:
    p = store.project_by_slug(project)
    assert p is not None
    return store.create_item(
        title=title,
        project_id=p.id,
        priority=priority,
        estimate_min=30,
        energy=energy,
        soft_deadline=None,
        tag_confidence=1.0,
        source_message_id=None,
        now=NOW,
        op=0,
    )


def seed(store: Store) -> None:
    add(store, "Send the agency proposal", "agency", priority=1)  # 1 income
    add(store, "Two DSA problems", "dsa", priority=2)  # 2 skills
    add(store, "Check the RERA approval", "bhopal-land", priority=2)  # 3 investments
    add(store, "Company payroll review", "company", priority=2)  # 4 income
    add(store, "Buy a winter jacket", "style")  # 5 self


async def ask(bot: Dispatcher, text: str) -> Reply:
    [reply] = await bot.handle_text(text)
    return reply


async def test_a_day_with_only_a_lifestyle_pick_says_no_work_fits(
    day_bot: Dispatcher, store: Store
) -> None:
    add(store, "Buy a winter jacket", "style")
    store.save_rest_days("2026-11", [date(2026, 11, 20)], NOW)  # not today
    lines = (await ask(day_bot, "what's on my table")).text.splitlines()
    assert " 1. #1 Buy a winter jacket · style · light · 30m · P3" in lines
    assert "No work fits today." in lines
    assert not any("Nothing on your list fits" in line for line in lines)


async def test_an_empty_list_reads_as_empty_in_the_plan(day_bot: Dispatcher, store: Store) -> None:
    store.save_rest_days("2026-11", [date(2026, 11, 20)], NOW)  # not today
    lines = (await ask(day_bot, "what's on my table")).text.splitlines()
    assert "Your list is empty. Send me what's on your mind, one per line." in lines
    assert lines[-1] == "Tap a habit when it is done."  # no "shows everything" of nothing


async def test_a_list_where_nothing_fits_today_says_so(day_bot: Dispatcher, store: Store) -> None:
    add(store, "Write the pooling spec", "hft-cpp", energy="deep")
    store.log_mood("admin", None, "admin stuff only today", NOW)  # a deep task doesn't fit
    store.save_rest_days("2026-11", [date(2026, 11, 20)], NOW)
    lines = (await ask(day_bot, "what's on my table")).text.splitlines()
    assert "Nothing on your list fits today. Send me what's on your mind, one per line." in lines
    assert lines[-1].endswith('"what\'s on my table" shows everything.')


async def test_a_task_with_no_area_is_named_in_the_work_heading(
    day_bot: Dispatcher, store: Store
) -> None:
    add(store, "Send the agency proposal", "agency", priority=1)  # 1 income
    add(store, "Renew passport", "life-admin", priority=2)  # 2 no area: takes a work slot
    store.save_rest_days("2026-11", [date(2026, 11, 20)], NOW)  # not today
    lines = (await ask(day_bot, "what's on my table")).text.splitlines()
    heading = lines.index("Work · income, life-admin")
    assert lines[heading + 1].startswith(" 1. #1 Send the agency proposal")
    assert lines[heading + 2].startswith(" 2. #2 Renew passport · life-admin")


async def test_first_plain_ask_of_the_day_is_the_plan(day_bot: Dispatcher, store: Store) -> None:
    seed(store)
    day_bot.rng.seed(1)
    store.save_rest_days("2026-11", [date(2026, 11, 20)], NOW)  # not today
    reply = await ask(day_bot, "what's on my table")
    lines = reply.text.splitlines()
    assert lines[0] == "Today, Wed 11 Nov · focus"
    assert "Daily" in lines and " · Workout" in lines
    assert " 1. #5 Buy a winter jacket · style · light · 30m · P3" in lines
    assert "Work · income, skills" in lines
    assert lines[lines.index("Work · income, skills") + 1].startswith(" 2. #1 Send the agency")
    assert "Held back: Investments" in reply.text
    assert [b.data for row in reply.buttons for b in row] == ["habit:1", "habit:2", "habit:3"]
    plan = store.plan_for(TODAY)
    assert plan is not None and plan["mode"] == "focus"
    assert [t["item_id"] for t in plan["tasks"]] == [1, 2, 4]
    assert plan["held_back"] == ["investments"]
    # Numbers pick from the plan; a second plain ask is the full table.
    picked = await ask(day_bot, "2")
    assert picked.text.startswith("#1 Send the agency proposal → doing.")
    table = await ask(day_bot, "what's on my table")
    assert table.text.startswith("Table, Wed 11 Nov")


async def test_more_after_the_plan_shows_the_whole_table(day_bot: Dispatcher, store: Store) -> None:
    seed(store)
    await ask(day_bot, "what's on my table")
    more = await ask(day_bot, "more")
    assert more.text.startswith("Table, Wed 11 Nov, 0 doing · 5 open")


async def test_habit_taps_log_once_and_leave_the_plan(day_bot: Dispatcher, store: Store) -> None:
    [done] = await day_bot.handle_tap("habit:1")
    assert done.text == "✓ Workout, done for today."
    [again] = await day_bot.handle_tap("habit:1")
    assert again.text == "Workout is already done today."
    [plan] = await day_bot.command("today", "")
    assert " · Workout" not in plan.text and " · Step count" in plan.text


async def test_rest_day_is_revealed_that_morning(
    day_bot: Dispatcher, store: Store, clock: Clock
) -> None:
    seed(store)
    store.save_rest_days("2026-11", [TODAY], NOW)
    reply = await ask(day_bot, "what's on my table")
    assert reply.text.startswith("Today, Wed 11 Nov · rest day")
    assert "one of your 3 rest days this month" in reply.text
    assert "Send the agency proposal" not in reply.text
    clock.advance(days=1)
    [tomorrow] = await day_bot.command("today", "")
    assert "· focus" in tomorrow.text.splitlines()[0]


async def test_the_month_is_rolled_on_the_first_plan(day_bot: Dispatcher, store: Store) -> None:
    await ask(day_bot, "what's on my table")
    days = store.rest_days("2026-11")
    assert len(days) == 3 and all(d >= TODAY for d in days)


async def test_a_light_mood_gets_the_slow_start(day_bot: Dispatcher, store: Store) -> None:
    seed(store)
    store.log_mood("light", None, "I'm fried", NOW)
    reply = await ask(day_bot, "what's on my table")
    assert reply.text.startswith("Today, Wed 11 Nov · slow start")
    assert "One tiny win" in reply.text


async def test_ask_scoped_to_an_area(bot: Dispatcher, store: Store) -> None:
    seed(store)
    reply = await ask(bot, "what's on in skills")
    assert reply.text.startswith("Table, Wed 11 Nov · skills, 0 doing · 1 open")
    assert "Two DSA problems" in reply.text and "agency" not in reply.text
    by_word = await ask(bot, "what's on for income")
    assert by_word.text.startswith("Table, Wed 11 Nov · income, 0 doing · 2 open")


async def test_projects_command_takes_an_area_and_lists_by_area(
    bot: Dispatcher, store: Store
) -> None:
    [reply] = await bot.command(
        "projects", "chess | Chess | 2 | openings | skills\nx | X | 2 | | moon"
    )
    assert reply.text.startswith("Added chess.")
    assert "x: area must be one of income, investments, self, skills" in reply.text
    chess = store.project_by_slug("chess")
    assert chess is not None and chess.area_slug == "skills"
    assert "Skills (skills)\n- ai · 4" in reply.text
    assert "Self & lifestyle (self), daily" in reply.text
    assert "No area\n" in reply.text


async def test_system_prompt_groups_projects_by_area(bot: Dispatcher, parser: object) -> None:
    await bot.handle_text("book dentist")
    _, system, _ = bot.parser.calls[0]  # type: ignore[attr-defined]
    assert "Area skills (Skills):\n- ai: AI" in system
    assert "No area:\n" in system and "- inbox: Inbox" in system


def test_the_nightly_job_rolls_the_month_once(day_bot: Dispatcher, store: Store) -> None:
    roll_rest_days(day_bot, datetime(2026, 12, 1, 0, 1, tzinfo=IST))
    december = store.rest_days("2026-12")
    assert len(december) == 3
    roll_rest_days(day_bot, datetime(2026, 12, 2, 0, 1, tzinfo=IST))
    assert store.rest_days("2026-12") == december
