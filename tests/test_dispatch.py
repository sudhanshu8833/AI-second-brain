"""ParsedMessage dispatch end to end: recorded Claude fixtures, a real SQLite file, no network."""

from __future__ import annotations

import json
from datetime import date

from second_brain.bot.claude import FixtureParser
from second_brain.bot.dispatch import Dispatcher, priority_from_deadline
from second_brain.core.render import Reply
from second_brain.store.repo import Store
from tests.conftest import TODAY, Clock


async def say(bot: Dispatcher, text: str) -> Reply:
    replies = await bot.handle_text(text)
    assert len(replies) == 1
    return replies[0]


def tap_data(reply: Reply) -> list[str]:
    return [b.data for row in reply.buttons for b in row]


def events(store: Store, item_id: int) -> list[str]:
    rows = store.conn.execute(
        "SELECT kind FROM item_events WHERE item_id = ? ORDER BY id", (item_id,)
    )
    return [r[0] for r in rows]


async def test_dump_high_confidence_files_silently(bot: Dispatcher, store: Store) -> None:
    reply = await say(bot, "renew the shankhanadha SSL cert before friday, 20 min job")
    assert reply.text == "Filed #1 in shankhanadha · admin · 30m · P2 · by Fri 13 Nov"
    assert tap_data(reply) == ["edit:1", "undo:1"]
    item = store.get_item(1)
    assert item is not None
    assert (item.status, item.soft_deadline, item.estimate_min) == ("table", date(2026, 11, 13), 30)
    assert events(store, 1) == ["created"]


async def test_dump_low_confidence_files_a_guess_and_asks(bot: Dispatcher, store: Store) -> None:
    reply = await say(bot, "rewrite the landing page hero copy")
    assert reply.text.startswith("Filed #1 in coinova (a guess) · light · 1h · P3")
    assert reply.text.endswith("Which project?")
    project_buttons = [b.label for b in reply.buttons[0]]
    assert project_buttons == ["coinova", "latency-labs", "inbox"]
    # Nothing is lost to a clarification: the item exists already.
    assert store.get_item(1) is not None

    latency = store.project_by_slug("latency-labs")
    assert latency is not None
    [moved] = await bot.handle_tap(f"proj:1:{latency.id}")
    assert moved.text == "#1 → latency-labs. Done."
    item = store.get_item(1)
    assert item is not None and item.project_slug == "latency-labs"
    assert events(store, 1) == ["created", "edited"]


async def test_explicit_markers_win(bot: Dispatcher, store: Store) -> None:
    reply = await say(bot, "write the pooling spec #shankhanadha @deep ~2h !p1")
    assert reply.text == "Filed #1 in shankhanadha · deep · 2h · P1"
    item = store.get_item(1)
    assert item is not None and item.title == "Write the pooling spec"


def test_priority_from_deadline() -> None:
    assert priority_from_deadline(None, TODAY) == 3
    assert priority_from_deadline(date(2026, 11, 12), TODAY) == 1
    assert priority_from_deadline(date(2026, 11, 13), TODAY) == 1
    assert priority_from_deadline(date(2026, 11, 16), TODAY) == 2
    assert priority_from_deadline(date(2026, 11, 30), TODAY) == 3


async def test_deadline_sets_priority_when_the_parser_leaves_it(bot: Dispatcher) -> None:
    reply = await say(bot, "pay electricity bill by thursday")
    assert reply.text == "Filed #1 in life-admin · admin · 15m · P1 · by Thu 12 Nov"


async def test_dream_goes_to_a_bucket(bot: Dispatcher, store: Store) -> None:
    reply = await say(bot, "someday: live 3 months a year in lisbon")
    assert 'Filed as bucket "lisbon-3-months" (dream)' in reply.text
    assert store.buckets() == [("lisbon-3-months", "Live 3 months a year in Lisbon")]
    assert store.open_items() == []
    again = await say(bot, "someday: live 3 months a year in lisbon")
    assert "already a bucket" in again.text


async def seed_table(bot: Dispatcher) -> None:
    for text in [
        "renew the shankhanadha SSL cert before friday, 20 min job",  # 1 admin 30m P2
        "write the pooling spec #shankhanadha @deep ~2h !p1",  # 2 deep 2h P1
        "pay electricity bill by thursday",  # 3 admin 15m P1
        "book dentist",  # 4 admin 15m P3
        "study lock-free queues",  # 5 deep 2h P3
        "call raj about the pooling spec",  # 6 social 15m P3
        "rewrite the landing page hero copy",  # 7 light 1h P3
    ]:
        await bot.handle_text(text)


async def test_ask_ranks_numbers_and_counts_surfacing(bot: Dispatcher, store: Store) -> None:
    await seed_table(bot)
    reply = await say(bot, "what's on my table")
    lines = reply.text.splitlines()
    assert lines[0] == "Table, Wed 11 Nov, 0 doing · 7 open"
    assert lines[2] == "Up next (ranked)"
    assert lines[3] == " 1. #3 Pay electricity bill · life-admin · admin · 15m · P1 · Thu"
    assert lines[4].startswith(" 2. #2 Write the pooling spec")
    assert "Quick win" in reply.text
    assert reply.text.endswith('Reply with a number to start it, or "more".')
    surfaced = store.conn.execute("SELECT COUNT(*) FROM item_events WHERE kind = 'surfaced'")
    assert surfaced.fetchone()[0] == 6  # five ranked plus the quick win
    item = store.get_item(3)
    assert item is not None and item.surfaced_count == 1
    # Being shown is not a touch.
    assert events(store, 3) == ["created", "surfaced"]


async def test_mood_and_time_scoped_ask(bot: Dispatcher, store: Store) -> None:
    await seed_table(bot)
    reply = await say(bot, "I've got 30 min, low energy")
    lines = reply.text.splitlines()
    assert lines[0] == "Light/admin/social, 30 min. 4 fit."
    assert "Stretch (would overrun)" in reply.text
    assert "Write the pooling spec" not in reply.text  # deep, hidden in a light mood
    assert lines[-1] == "Nothing deep shown. Reply with a number to start it."
    mood = store.current_mood(bot.clock())
    assert mood is not None and (mood.energy, mood.minutes_available) == ("light", 30)


async def test_number_picks_without_calling_claude(
    bot: Dispatcher, store: Store, parser: FixtureParser
) -> None:
    await seed_table(bot)
    await say(bot, "what's on my table")
    calls = len(parser.calls)
    reply = await say(bot, "1")
    assert len(parser.calls) == calls
    assert reply.text.startswith("#3 Pay electricity bill → doing.")
    item = store.get_item(3)
    assert item is not None and (item.status, item.surfaced_count) == ("doing", 0)
    assert events(store, 3)[-1] == "picked"
    inbound = store.conn.execute("SELECT parsed_intent FROM messages WHERE text = '1'").fetchone()[
        0
    ]
    assert json.loads(inbound)["intent"] == "start"


async def test_more_shows_the_next_page(bot: Dispatcher) -> None:
    await seed_table(bot)
    await say(bot, "what's on my table")
    reply = await say(bot, "more")
    assert reply.text.startswith("More (6-7 of 7)")
    assert (await say(bot, "more")).text == "That's everything that fits."


async def test_bare_done_closes_the_current_item(bot: Dispatcher, store: Store) -> None:
    await seed_table(bot)
    await say(bot, "what's on my table")
    await say(bot, "1")
    reply = await say(bot, "done")
    assert reply.text == "#3 Pay electricity bill ✓"
    item = store.get_item(3)
    assert item is not None and item.status == "done" and item.done_at is not None
    assert (await say(bot, "done")).text.startswith("Nothing is in progress.")


async def test_done_by_title_fragment(bot: Dispatcher, store: Store) -> None:
    await seed_table(bot)
    assert (await say(bot, "done the dentist thing")).text == "#4 Book dentist ✓"


async def test_ambiguous_fragment_asks_with_buttons(bot: Dispatcher, store: Store) -> None:
    await seed_table(bot)
    reply = await say(bot, "done the pooling spec")
    assert reply.text == "Which one?"
    assert tap_data(reply) == ["done:2", "done:6"]
    item = store.get_item(2)
    assert item is not None and item.status == "table"  # nothing changed yet
    [closed] = await bot.handle_tap("done:6")
    assert closed.text == "#6 Call Raj about the pooling spec ✓"


async def test_drop_p1_asks_first_p3_drops(bot: Dispatcher, store: Store) -> None:
    await seed_table(bot)
    await bot.handle_text("drop the pooling spec")  # ambiguous: two items match
    [confirm] = await bot.handle_tap("drop:2")
    assert confirm.text == "#2 Write the pooling spec is P1. Drop it for good?"
    item = store.get_item(2)
    assert item is not None and item.status == "table"
    [dropped] = await bot.handle_tap("dropok:2")
    assert dropped.text == "#2 Write the pooling spec dropped."
    assert (await say(bot, "drop the lock-free study")).text == "#5 Study lock-free queues dropped."


async def test_defer_moves_the_deadline_and_assigns_the_week(bot: Dispatcher, store: Store) -> None:
    await seed_table(bot)
    reply = await say(bot, "defer the electricity bill to next week")
    assert reply.text == "#3 Pay electricity bill deferred to Mon 16 Nov."
    item = store.get_item(3)
    assert item is not None and item.soft_deadline == date(2026, 11, 16)
    assert store.assigned_ids("2026-W47") == {3}


async def test_park_puts_the_current_item_back(bot: Dispatcher, store: Store) -> None:
    await seed_table(bot)
    await say(bot, "start the hero copy")
    reply = await say(bot, "park")
    assert reply.text == "#7 Rewrite landing page hero copy → back on the table."
    item = store.get_item(7)
    assert item is not None and (item.status, item.started_at) == ("table", None)


async def test_undo_reverts_the_last_change_within_ten_minutes(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    await seed_table(bot)
    await say(bot, "defer the electricity bill to next week")
    reply = await say(bot, "undo")
    assert reply.text == "Undone: #3 Pay electricity bill, back to table."
    item = store.get_item(3)
    assert item is not None and item.soft_deadline == date(2026, 11, 12)
    assert store.assigned_ids("2026-W47") == set()
    # The next undo walks further back: the last dump, which un-files the item.
    assert (await say(bot, "undo")).text.endswith("filing removed.")
    item = store.get_item(7)
    assert item is not None and item.status == "dropped"
    clock.advance(minutes=11)
    assert (await say(bot, "undo")).text == "Nothing to undo from the last 10 minutes."


async def test_mood_lasts_three_hours(bot: Dispatcher, store: Store, clock: Clock) -> None:
    reply = await say(bot, "I'm fried")
    assert reply.text.startswith("Mood: light until 12:14.")
    clock.advance(hours=2, minutes=59)
    assert store.current_mood(clock()) is not None
    clock.advance(minutes=2)
    assert store.current_mood(clock()) is None


async def test_mood_buttons(bot: Dispatcher, store: Store) -> None:
    [menu] = await bot.command("mood", "")
    assert tap_data(menu) == ["mood:deep", "mood:light", "mood:admin", "mood:social"]
    [set_] = await bot.handle_tap("mood:deep")
    assert set_.text.startswith("Mood: deep until")
    mood = store.current_mood(bot.clock())
    assert mood is not None and mood.energy == "deep"


async def test_show_inbox_and_unknown_project(bot: Dispatcher) -> None:
    await seed_table(bot)
    reply = await say(bot, "show inbox")
    assert reply.text.startswith("Table, Wed 11 Nov · inbox, 0 doing · 0 open")
    assert reply.text.endswith("Nothing open in inbox yet.")


async def test_edit_buttons(bot: Dispatcher, store: Store) -> None:
    await say(bot, "book dentist")
    [menu] = await bot.handle_tap("edit:1")
    assert tap_data(menu) == ["ef:1:project", "ef:1:energy", "ef:1:estimate", "ef:1:priority"]
    [values] = await bot.handle_tap("ef:1:priority")
    assert tap_data(values) == [
        "ev:1:priority:1",
        "ev:1:priority:2",
        "ev:1:priority:3",
        "ev:1:priority:4",
    ]
    [done] = await bot.handle_tap("ev:1:priority:2")
    assert done.text == "#1 → P2. Done."
    [bad] = await bot.handle_tap("ev:1:priority:9")
    assert bad.text == "That button is out of date."


async def test_talk_and_help_file_nothing_without_the_brain(bot: Dispatcher, store: Store) -> None:
    assert (await say(bot, "41 is deep not admin")).text == "There is no #41."
    assert "Send me a task" in (await say(bot, "hello there")).text
    assert (await say(bot, "how does this work")).text.startswith("I'm your second brain.")
    assert store.open_items() == []


async def test_every_inbound_message_is_recorded_with_usage(bot: Dispatcher, store: Store) -> None:
    await say(bot, "book dentist")
    row = store.conn.execute(
        "SELECT direction, parsed_intent, model_usage FROM messages WHERE text = 'book dentist'"
    ).fetchone()
    assert row["direction"] == "in"
    assert json.loads(row["parsed_intent"])["intent"] == "dump"
    assert json.loads(row["model_usage"])["cache_read_input_tokens"] == 1890
    item = store.get_item(1)
    src = store.conn.execute("SELECT source_message_id FROM items WHERE id = 1").fetchone()[0]
    assert item is not None and src is not None


async def test_projects_seed_command(bot: Dispatcher, store: Store) -> None:
    [reply] = await bot.command(
        "projects",
        "cross-border | Cross-border settlement | 4 | rbi, settlement\n"
        "coinova | Coinova site and app | 2\n"
        "Bad Slug | x\n"
        "goals | Goals | 9",
    )
    assert reply.text.startswith("Added cross-border.\nUpdated coinova.")
    assert "'Bad Slug': slug must be" in reply.text
    assert "goals: importance must be 1-5" in reply.text
    cb = store.project_by_slug("cross-border")
    assert cb is not None and cb.keywords == ("rbi", "settlement") and cb.importance == 4
    [listing] = await bot.command("projects", "")
    assert "- inbox · 2 · system" in listing.text


async def test_system_prompt_is_stable_and_the_date_goes_in_the_user_turn(
    bot: Dispatcher, parser: FixtureParser, clock: Clock
) -> None:
    await bot.handle_text("book dentist")
    clock.advance(hours=5)
    await bot.handle_text("hello there")
    (_, sys1, user1), (_, sys2, user2) = parser.calls
    assert sys1 == sys2
    assert "2026" not in sys1
    assert user1.startswith("now: 2026-11-11T09:14+05:30 Wednesday")
    assert user2.startswith("now: 2026-11-11T14:14+05:30 Wednesday")
    assert "shankhanadha: Shankhanadha platform (keywords: ssl, otp, pooling)" in sys1


async def test_undo_button_undoes_its_own_filing(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    first = await say(bot, "book dentist")
    await say(bot, "study lock-free queues")
    [undo_button] = [d for d in tap_data(first) if d.startswith("undo:")]
    [reply] = await bot.handle_tap(undo_button)
    assert reply.text == "Undone: #1 Book dentist, filing removed."
    later = store.get_item(2)
    assert later is not None and later.status == "table"  # the newer filing is untouched
    [again] = await bot.handle_tap(undo_button)
    assert again.text.startswith("Too late to undo that one")
    clock.advance(minutes=11)
    second = store.conn.execute(
        "SELECT json_extract(payload, '$.op') FROM item_events WHERE item_id = 2"
    ).fetchone()[0]
    [late] = await bot.handle_tap(f"undo:{second}")
    assert late.text.startswith("Too late to undo that one")


async def test_a_number_outside_the_list_goes_to_the_parser(
    bot: Dispatcher, parser: FixtureParser
) -> None:
    await seed_table(bot)
    await say(bot, "what's on my table")
    calls = len(parser.calls)
    assert (await say(bot, "99")).text == "There is no #99."
    assert len(parser.calls) == calls + 1
