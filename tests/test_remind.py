"""Remind me later, end to end: the parse names it, code reads the time, keeps the reminder, and
the reminder tick sends it at its time. Recorded parses, a real SQLite file, no network."""

from __future__ import annotations

import random
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from telegram.ext import Application

from second_brain.bot.claude import FixtureParser
from second_brain.bot.dispatch import Dispatcher
from second_brain.bot.push import Pusher
from second_brain.core.fallback import fallback_parse
from second_brain.core.parse import (
    ParseContext,
    RecentLine,
    build_system_prompt,
    build_user_turn,
)
from second_brain.core.push import PushPolicy, Window
from second_brain.core.remind import Reminder
from second_brain.jobs import register_jobs
from second_brain.store.db import connect, migrate
from second_brain.store.repo import Store
from tests.conftest import IST, NOW, Clock
from tests.test_dispatch import say, tap_data
from tests.test_handlers import FakeTelegram
from tests.test_push import Outbox
from tests.wire import wire

STEPS = "Time for your 10K steps today."


def reminders(store: Store) -> list[Reminder]:
    rows = store.conn.execute("SELECT id FROM reminders ORDER BY id").fetchall()
    found = [store.reminder(int(r[0])) for r in rows]
    return [r for r in found if r is not None]


def db_path(store: Store) -> Path:
    return Path(store.conn.execute("PRAGMA database_list").fetchone()["file"])


async def snooze_steps(bot: Dispatcher, store: Store, clock: Clock) -> Reminder:
    """The bot brought up his steps; he says not now, in 5 hours."""
    store.record_message("out", STEPS, clock.now)
    clock.advance(minutes=2)
    reply = await say(bot, "not now, remind me in 5 hours")
    assert reply.text == "Okay, I'll remind you today at 14:16 (in 5 hours): do 10K steps"
    [reminder] = reminders(store)
    assert tap_data(reply) == [f"rem:{reminder.id}:cancel"]
    return reminder


# -- setting one ----------------------------------------------------------------------------


async def test_not_now_remind_me_in_5_hours_keeps_what_was_put_off(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    reminder = await snooze_steps(bot, store, clock)
    assert (reminder.subject, reminder.status, reminder.said) == (
        "do 10K steps",
        "pending",
        "in 5 hours",
    )
    assert reminder.due_at == clock.now + timedelta(hours=5)
    assert store.pending_reminders() == [reminder]


async def test_remind_me_at_a_time_to_do_something(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    reply = await say(bot, "remind me at 6 to call mom")
    # 09:14 now: "at 6" is 6 pm, the first 6 still ahead.
    assert reply.text == "Okay, I'll remind you today at 18:00 (in 8 hours 46 min): call mom"
    [reminder] = reminders(store)
    assert reminder.subject == "call mom"


async def test_a_reply_hours_later_still_shows_the_parser_what_it_answers(
    bot: Dispatcher, store: Store, clock: Clock, parser: FixtureParser
) -> None:
    store.record_message("out", STEPS, clock.now)
    clock.advance(hours=2)
    await say(bot, "not now, remind me in 5 hours")
    user_turn = parser.calls[-1][2]
    assert f'your last message to him, at 09:14: "{STEPS}"' in user_turn


def test_the_user_turn_shows_the_last_message_only_when_given() -> None:
    plain = build_user_turn("hi", ParseContext(NOW), "Asia/Kolkata")
    assert "your last message" not in plain
    ctx = ParseContext(NOW, last_sent=RecentLine("you", NOW - timedelta(hours=3), STEPS))
    assert f'your last message to him, at 06:14: "{STEPS}"' in build_user_turn(
        "hi", ctx, "Asia/Kolkata"
    )


def test_the_prompt_teaches_remind_and_unremind() -> None:
    system = build_system_prompt([], [])
    assert "- remind: he wants to be reminded" in system
    assert "- unremind: he cancels a reminder" in system
    assert "Task or reminder" in system


def test_the_wire_keeps_remind_fields_only_for_reminders() -> None:
    parsed = wire(
        intent="remind", tasks=[], remind_what=" do  10K steps ", remind_when="in 5 hours"
    ).to_parsed()
    assert (parsed.remind_what, parsed.remind_when) == ("do 10K steps", "in 5 hours")
    talk = wire(intent="talk", tasks=[], remind_what="x", remind_when="y").to_parsed()
    assert (talk.remind_what, talk.remind_when) == (None, None)
    empty = wire(intent="remind", tasks=[]).to_parsed()
    assert (empty.remind_what, empty.remind_when) == (None, None)


# -- asking instead of guessing -------------------------------------------------------------


async def test_a_vague_time_is_asked_about_and_a_bare_answer_needs_no_model(
    bot: Dispatcher, store: Store, clock: Clock, parser: FixtureParser
) -> None:
    store.record_message("out", STEPS, clock.now)
    reply = await say(bot, "remind me later")
    assert reply.text == (
        'When should I remind you? Say "in 2 hours", "at 6pm" or "tomorrow morning".\n'
        f"(About: {STEPS.rstrip('.')})"
    )
    assert reminders(store) == []
    calls = len(parser.calls)
    reply = await say(bot, "6pm")
    assert len(parser.calls) == calls  # read in code
    assert reply.text.startswith("Okay, I'll remind you today at 18:00")
    [reminder] = reminders(store)
    assert reminder.subject == STEPS.rstrip(".")


async def test_no_time_at_all_is_asked_about(bot: Dispatcher, store: Store, clock: Clock) -> None:
    store.record_message("out", STEPS, clock.now)
    reply = await say(bot, "ugh not now")
    assert reply.text.startswith("When should I remind you?")
    reply = await say(bot, "in 2 hours")
    assert reply.text.startswith("Okay, I'll remind you today at 11:14 (in 2 hours)")


async def test_a_time_already_past_today_is_asked_about(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    reply = await say(bot, "remind me this morning to stretch")
    assert reply.text.startswith(
        'I couldn\'t pin down "this morning" (that time has passed today). When should I'
    )
    assert reply.text.endswith("(About: stretch)")
    assert reminders(store) == []


async def test_the_when_question_expires(bot: Dispatcher, store: Store, clock: Clock) -> None:
    store.record_message("out", STEPS, clock.now)
    await say(bot, "remind me later")
    clock.advance(minutes=11)
    # Not an answer any more: it goes to the reading (no fixture here, so the parser raises).
    with pytest.raises(KeyError):
        await say(bot, "6pm")
    assert reminders(store) == []


# -- firing ---------------------------------------------------------------------------------


async def test_it_fires_at_its_time_through_the_push_path_and_only_once(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    reminder = await snooze_steps(bot, store, clock)
    pusher = Pusher(bot)
    outbox = Outbox()
    clock.now = reminder.due_at - timedelta(minutes=1)
    assert await pusher.remind(outbox) == []
    clock.now = reminder.due_at
    assert await pusher.remind(outbox) == [reminder.id]
    assert outbox.last.text == "⏰ Earlier you asked me to remind you: do 10K steps"
    assert tap_data(outbox.last) == [
        f"rem:{reminder.id}:done",
        f"rem:{reminder.id}:1h",
        f"rem:{reminder.id}:3h",
        f"rem:{reminder.id}:tmrw",
    ]
    clock.advance(minutes=1)
    assert await pusher.remind(outbox) == []
    assert len(outbox.sent) == 1
    fired = store.reminder(reminder.id)
    assert fired is not None and fired.status == "fired"


async def test_it_ignores_quiet_hours_the_cap_and_the_off_switch_and_is_not_counted(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    clock.now = NOW.replace(hour=22, minute=30)
    reply = await say(bot, "remind me at 6 to call mom")  # 22:30: 6 am tomorrow
    assert "tomorrow (Thu 12 Nov) at 06:00" in reply.text
    bot.push_policy = PushPolicy(quiet=Window(time(22), time(8)), daily_cap=0)
    pusher = Pusher(bot, enabled=False)
    outbox = Outbox()
    clock.now = datetime(2026, 11, 12, 6, 0, tzinfo=IST)
    assert len(await pusher.remind(outbox)) == 1
    assert outbox.last.text.endswith("call mom")
    assert store.pushes_sent(clock.now.date()) == set()


async def test_it_survives_a_restart(
    bot: Dispatcher, store: Store, clock: Clock, parser: FixtureParser
) -> None:
    reminder = await snooze_steps(bot, store, clock)
    path = db_path(store)
    store.conn.close()
    conn = connect(path)
    migrate(conn)
    again = Store(conn, IST)
    clock.now = reminder.due_at + timedelta(hours=3)  # the machine slept through it
    fresh = Dispatcher(again, parser, clock=clock, rng=random.Random(7))
    outbox = Outbox()
    assert await Pusher(fresh).remind(outbox) == [reminder.id]
    assert outbox.last.text == (
        "⏰ Earlier you asked me to remind you: do 10K steps\n"
        "(It was due at 14:16; I couldn't send it then.)"
    )
    conn.close()


async def test_a_failed_send_is_tried_again(bot: Dispatcher, store: Store, clock: Clock) -> None:
    reminder = await snooze_steps(bot, store, clock)
    pusher = Pusher(bot)
    outbox = Outbox(fail=True)
    clock.now = reminder.due_at
    assert await pusher.remind(outbox) == []
    outbox.fail = False
    clock.advance(minutes=1)
    assert await pusher.remind(outbox) == [reminder.id]


def test_the_reminder_tick_runs_even_with_writing_first_off(bot: Dispatcher) -> None:
    app = Application.builder().token("123:TEST").build()
    register_jobs(app, bot, Pusher(bot, enabled=False), 1001)
    assert app.job_queue is not None
    names = [j.name for j in app.job_queue.jobs()]
    assert "reminders" in names and "push" not in names


# -- answering a fired one: again later, done, cancel ----------------------------------------


async def fire(bot: Dispatcher, clock: Clock, reminder: Reminder) -> Outbox:
    outbox = Outbox()
    clock.now = reminder.due_at
    await Pusher(bot).remind(outbox)
    bot.store.record_message("out", outbox.last.text, clock.now)
    return outbox


async def test_snoozing_the_re_reminder_chains_and_keeps_the_subject(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    first = await snooze_steps(bot, store, clock)
    await fire(bot, clock, first)
    clock.advance(minutes=3)
    reply = await say(bot, "remind me again in an hour")
    assert reply.text == "Okay, I'll remind you today at 15:19 (in 1 hour): do 10K steps"
    old, new = reminders(store)
    assert old.status == "snoozed"
    assert (new.parent_id, new.subject, new.status) == (old.id, "do 10K steps", "pending")
    outbox = await fire(bot, clock, new)
    assert outbox.last.text == "⏰ Earlier you asked me to remind you: do 10K steps"


async def test_the_buttons_under_a_reminder(bot: Dispatcher, store: Store, clock: Clock) -> None:
    first = await snooze_steps(bot, store, clock)
    await fire(bot, clock, first)
    [reply] = await bot.handle_tap(f"rem:{first.id}:3h")
    assert reply.text == "Okay, I'll remind you today at 17:16 (in 3 hours): do 10K steps"
    second = reminders(store)[-1]
    assert second.parent_id == first.id
    [stale] = await bot.handle_tap(f"rem:{first.id}:1h")
    assert stale.text == "That reminder is settled already: do 10K steps"
    await fire(bot, clock, second)
    [reply] = await bot.handle_tap(f"rem:{second.id}:tmrw")
    assert "tomorrow (Thu 12 Nov) at 09:00" in reply.text
    third = reminders(store)[-1]
    await fire(bot, clock, third)
    [done] = await bot.handle_tap(f"rem:{third.id}:done")
    assert done.text == "✓ Done: do 10K steps"
    assert [r.status for r in reminders(store)] == ["snoozed", "snoozed", "done"]


async def test_done_after_a_reminder_answers_the_reminder_not_an_item(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    first = await snooze_steps(bot, store, clock)
    await fire(bot, clock, first)
    reply = await say(bot, "done")
    assert reply.text == "✓ Done: do 10K steps"
    assert reminders(store)[0].status == "done"
    # With nothing fired, "done" is about items again.
    reply = await say(bot, "done")
    assert reply.text.startswith("Nothing is in progress.")


async def test_cancel_that_calls_off_the_one_just_set(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    await say(bot, "remind me at 6 to call mom")
    reply = await say(bot, "cancel that reminder")
    assert reply.text == "Cancelled. I won't remind you today at 18:00: call mom"
    assert reminders(store)[0].status == "cancelled"
    reply = await say(bot, "cancel that reminder")
    assert reply.text == "No reminders are pending, so nothing changed."


async def test_cancel_by_name_and_which_one(bot: Dispatcher, store: Store, clock: Clock) -> None:
    await say(bot, "remind me at 6 to call mom")
    await say(bot, "remind me tonight at 8 about the steps")
    clock.advance(hours=1)  # neither was just set any more
    reply = await say(bot, "don't remind me")
    assert reply.text == "Which reminder should I cancel?"
    assert tap_data(reply) == ["rem:1:cancel", "rem:2:cancel"]
    reply = await say(bot, "cancel the call mom reminder")
    assert reply.text == "Cancelled. I won't remind you today at 18:00: call mom"
    reply = await say(bot, "don't remind me")  # one left
    assert reply.text == "Cancelled. I won't remind you today at 20:00: the steps"


async def test_reminders_command_lists_what_is_coming(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    [empty] = await bot.command("reminders", "")
    assert empty.text.startswith("No reminders pending.")
    await say(bot, "remind me at 6 to call mom")
    [listing] = await bot.command("reminders", "")
    assert listing.text == "Reminders still to come:\n- today at 18:00: call mom"
    assert tap_data(listing) == ["rem:1:cancel"]


# -- without the model (the month's budget is spent) ----------------------------------------


def test_the_fallback_reads_reminders() -> None:
    assert fallback_parse("remind me to call mom in 2 hours").intent == "remind"
    assert fallback_parse("not now, remind me tonight").intent == "remind"
    assert fallback_parse("snooze 30 min").intent == "remind"
    assert fallback_parse("cancel that reminder").intent == "unremind"
    assert fallback_parse("don't remind me").intent == "unremind"
    assert fallback_parse("remind me to call mom").intent == "remind"


async def test_without_the_model_code_finds_the_time_and_the_subject(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    text = "remind me to call mom in 2 hours"
    [reply] = await bot.dispatch(fallback_parse(text), text, clock.now, 0, voiced=False)
    assert reply.text == "Okay, I'll remind you today at 11:14 (in 2 hours): call mom"


async def test_the_reminder_job_sends_through_telegram_and_records_it(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    reminder = await snooze_steps(bot, store, clock)
    app = Application.builder().token("123:TEST").build()
    register_jobs(app, bot, Pusher(bot, enabled=False), 1001)
    assert app.job_queue is not None
    [job] = [j for j in app.job_queue.jobs() if j.name == "reminders"]
    telegram = FakeTelegram()
    clock.now = reminder.due_at
    await job.callback(SimpleNamespace(bot=telegram))  # type: ignore[arg-type]
    [(text, _, _)] = telegram.sent
    assert text == "⏰ Earlier you asked me to remind you: do 10K steps"
    last = store.last_outbound(clock.now - timedelta(minutes=1))
    assert last is not None and last.text == text


async def test_done_with_an_item_in_progress_goes_to_the_item_once_the_reminder_is_old(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    first = await snooze_steps(bot, store, clock)
    item_id = store.create_item(
        title="Write the pooling spec",
        project_id=1,
        priority=2,
        estimate_min=60,
        energy="deep",
        soft_deadline=None,
        tag_confidence=1.0,
        source_message_id=None,
        now=clock.now,
        op=0,
    )
    [started] = await bot.handle_tap(f"start:{item_id}")
    assert "→ doing" in started.text
    await fire(bot, clock, first)
    clock.advance(hours=1)
    reply = await say(bot, "done")
    assert reply.text == f"#{item_id} Write the pooling spec ✓"
    assert reminders(store)[0].status == "fired"
