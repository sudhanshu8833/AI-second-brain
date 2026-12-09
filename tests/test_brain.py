"""The brain end to end: talk is answered and never filed, a wrong filing is taken back,
mornings are voiced over the plain list, a low day goes to the easing coach, and without the
voice (budget spent, API down) every reply is the plain Phase 1 text."""

from __future__ import annotations

from datetime import date

import pytest

from second_brain.bot.brain import Brain
from second_brain.bot.budget import BudgetExhaustedError
from second_brain.bot.dispatch import (
    BUDGET_NOTE,
    GENTLE_TEXT,
    Dispatcher,
    _markers_by_task,
    _minutes,
)
from second_brain.core.model import Energy
from second_brain.core.parse import MAX_TASKS, ParsedMessage, ParseResult, TaskSpec
from second_brain.core.render import (
    PLAIN_BUDGET_NOTE,
    TALK_BUDGET_TEXT,
    TALK_DOWN_TEXT,
    Reply,
)
from second_brain.store.repo import Store
from tests.conftest import NOW, TODAY, VOICED, Clock, FakeVoice


async def say(bot: Dispatcher, text: str) -> Reply:
    """One message in, one reply out, recorded the way the Telegram handler records it."""
    replies = await bot.handle_text(text)
    assert len(replies) == 1, replies
    bot.store.record_message("out", replies[0].text, bot.clock(), None)
    return replies[0]


def taps(reply: Reply) -> list[str]:
    return [b.data for row in reply.buttons for b in row]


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
    store.save_rest_days("2026-11", [date(2026, 11, 20)], NOW)  # not today


# -- talk is answered, never filed ----------------------------------------------------------


async def test_dump_a_few_tasks_is_an_invitation_not_a_task(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    reply = await say(alive, "Dump a few tasks")
    assert reply.text == VOICED["talk"]
    assert store.open_items() == []
    assert (voice.last_purpose(), voice.last.tier) == ("talk", "cheap")
    assert "<his_message>Dump a few tasks</his_message>" in voice.last.brief


async def test_the_phase1_conversation_is_now_understood(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    """The live Phase 1 chat that filed "Dump something" and canned "What it means?"."""
    for text in ["hi", "what's on my table", "Dump something", "What it means?", "2+2?"]:
        await say(alive, text)
    assert store.open_items() == []
    assert [u.purpose for u in voice.heard] == ["talk", "morning", "talk", "talk", "talk"]
    # The voice sees the conversation so far, so "What it means?" has something to point at.
    brief = voice.heard[3].brief
    assert 'him: "Dump something"' in brief
    assert f'you: "{VOICED["talk"]}"' in brief
    # So does the parser, to tell a reply to the bot from a new task.
    _, _, turn = alive.parser.calls[-1]  # type: ignore[attr-defined]
    assert "recent conversation, oldest first" in turn
    assert 'captain: "What it means?"' in turn


async def test_when_the_voice_fails_talk_says_so_honestly(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    voice.fail = "error"
    assert (await say(alive, "why these?")).text == TALK_DOWN_TEXT
    voice.fail = "budget"
    assert (await say(alive, "why these?")).text == TALK_BUDGET_TEXT
    assert store.open_items() == []


async def test_context_answers_state_and_spend_with_real_numbers(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    seed(store)
    store.record_spend(
        model="claude-haiku-5-5", purpose="parse", month="2026-11", cost_usd=0.0123, now=NOW
    )
    await say(alive, "what's on my table")
    item = store.get_item(1)
    assert item is not None
    store.mutate_item(1, {"status": "done", "done_at": "2026-11-11T03:30:00Z"}, "done", NOW, 0)
    await say(alive, "what have I spent this month?")
    brief = voice.last.brief
    assert "Your own AI running cost in November 2026: $0.01 of his $20.00 monthly cap" in brief
    assert "reading your messages $0.01 (1 calls)" in brief
    assert "Done today: #1 Send the agency proposal." in brief
    assert "Today's plan (focus, shown at 09:14; he can reply with these numbers):" in brief
    assert "Rule: Held back: Investments (at most 2 work areas a day)." in brief
    # Rest days are never revealed ahead of time.
    assert "20 Nov" not in brief and "Fri 20" not in brief


# -- taking a filing back ----------------------------------------------------------------


async def test_this_is_not_a_task_takes_the_filing_back(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    filed = await say(alive, "book dentist")
    assert filed.text.startswith("Filed #1 in life-admin")
    reply = await say(alive, "Bro, this is not a task this was just a message")
    assert reply.text == VOICED["talk"]
    item = store.get_item(1)
    assert item is not None and item.status == "dropped"
    assert 'Code just took #1 "Book dentist" off his list' in voice.last.brief
    assert '"the Undo below" puts it back' in voice.last.brief  # the button is on this reply
    [undo] = taps(reply)
    [back] = await alive.handle_tap(undo)
    assert back.text == "Undone: #1 Book dentist, back to table."
    item = store.get_item(1)
    assert item is not None and item.status == "table"


async def test_a_named_item_is_taken_back(alive: Dispatcher, store: Store) -> None:
    await say(alive, "book dentist")
    await say(alive, "#1 isn't a task")
    item = store.get_item(1)
    assert item is not None and item.status == "dropped"


async def test_an_item_named_with_filler_words_is_found(bot: Dispatcher, store: Store) -> None:
    add(store, "Book dentist", "life-admin")
    add(store, "Renew passport", "life-admin")
    found = bot._match_title("the dentist one")
    assert [i.title for i in found] == ["Book dentist"]
    assert bot._match_title("that thing") == []


async def test_a_dream_he_just_saved_is_not_taken_for_an_older_task(
    alive: Dispatcher, store: Store, voice: FakeVoice, clock: Clock
) -> None:
    await say(alive, "book dentist")
    clock.advance(minutes=5)
    await say(alive, "someday: live 3 months a year in lisbon")
    await say(alive, "Bro, this is not a task this was just a message")
    item = store.get_item(1)
    assert item is not None and item.status == "table"
    assert 'The last thing he sent was saved as a dream (bucket "' in voice.last.brief


async def test_only_the_newest_filing_is_taken_back(
    alive: Dispatcher, store: Store, voice: FakeVoice, clock: Clock
) -> None:
    await say(alive, "book dentist")
    clock.advance(minutes=2)
    await say(alive, "pay electricity bill by thursday")
    store.mutate_item(2, {"status": "done", "done_at": "2026-11-11T03:50:00Z"}, "done", NOW, 0)
    await say(alive, "Bro, this is not a task this was just a message")
    item = store.get_item(1)
    assert item is not None and item.status == "table"  # not the older filing instead
    assert "his last filing, #2" in voice.last.brief
    assert "is already done or off his list" in voice.last.brief


async def test_nothing_to_take_back_is_said_not_done(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    reply = await say(alive, "Bro, this is not a task this was just a message")
    assert reply.text == VOICED["talk"] and taps(reply) == []
    assert "none of his messages in the last day were filed" in voice.last.brief
    assert "never apologize for a filing that did not happen" in voice.last.brief


async def test_a_filing_already_closed_is_not_taken_back(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    await say(alive, "book dentist")
    store.mutate_item(1, {"status": "done", "done_at": "2026-11-11T03:40:00Z"}, "done", NOW, 0)
    await say(alive, "Bro, this is not a task this was just a message")
    assert 'his last filing, #1 "Book dentist", is already done or off' in voice.last.brief
    await say(alive, "#1 isn't a task")
    assert '#1 "Book dentist" was not a task, but it is already done' in voice.last.brief
    item = store.get_item(1)
    assert item is not None and item.status == "done"


async def test_an_older_filing_goes_back_only_by_name(
    alive: Dispatcher, store: Store, voice: FakeVoice, clock: Clock
) -> None:
    await say(alive, "book dentist")
    clock.advance(minutes=31)
    reply = await say(alive, "Bro, this is not a task this was just a message")
    assert reply.text == VOICED["talk"] and taps(reply) == []
    item = store.get_item(1)
    assert item is not None and item.status == "table"
    brief = voice.last.brief
    assert "nothing was filed in the last 30 minutes, so code changed nothing" in brief
    assert 'His latest filing is #1 "Book dentist", from 09:14' in brief
    await say(alive, "#1 isn't a task")
    item = store.get_item(1)
    assert item is not None and item.status == "dropped"


async def test_without_the_brain_an_older_filing_is_named_not_taken(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    await say(bot, "book dentist")
    clock.advance(hours=2)
    reply = await say(bot, "Bro, this is not a task this was just a message")
    assert reply.text == (
        "Nothing was filed in the last half hour, so I changed nothing. "
        'If you mean #1 "Book dentist" from 09:14, say "#1 isn\'t a task".'
    )


async def test_without_the_brain_taking_back_still_works(bot: Dispatcher, store: Store) -> None:
    reply = await say(bot, "Bro, this is not a task this was just a message")
    assert reply.text == "Nothing got filed, so there's nothing to take back."
    await say(bot, "book dentist")
    reply = await say(bot, "Bro, this is not a task this was just a message")
    assert reply.text == 'Took #1 "Book dentist" off your list. Undo if it was a task after all.'
    assert taps(reply) == ["undo:5"]


# -- several tasks in one message ----------------------------------------------------------


async def test_several_lines_file_together_under_one_undo(bot: Dispatcher, store: Store) -> None:
    text = (
        "renew passport before the 20th ~30m\n"
        "call the CA about GST #company @social\n"
        "someday: live 3 months a year in lisbon"
    )
    reply = await say(bot, text)
    assert reply.text.splitlines() == [
        "Filed 2:",
        "#1 Renew passport · life-admin · admin · 30m · P2 · by Fri 20 Nov",
        "#2 Call the CA about GST · company · social · 15m · P3",
        'Saved as a dream: bucket "lisbon-3-months"',
    ]
    assert taps(reply) == ["edit:1", "edit:2", "undo:1"]
    assert store.buckets() == [("lisbon-3-months", "Live 3 months a year in Lisbon")]
    labels = [b.label for row in reply.buttons for b in row]
    assert labels[-1] == "Undo the tasks"  # the dream it saved stays
    [undone] = await bot.handle_tap("undo:1")
    assert undone.text.count("filing removed") == 2
    assert store.open_items() == []


class ScriptedParser:
    """Reads every message as the one parse it was given."""

    def __init__(self, parsed: ParsedMessage) -> None:
        self.parsed = parsed

    async def parse(self, text: str, system: str, user_turn: str) -> ParseResult:
        return ParseResult(parsed=self.parsed, usage=None)


def test_each_task_takes_the_markers_of_its_own_line() -> None:
    tasks = [
        TaskSpec(title="Pay rent"),
        TaskSpec(title="Book flights to Goa"),
        TaskSpec(title="Call the CA about GST"),
    ]
    lines = ["pay rent and book flights to goa", "call the CA about GST #company !p1", "that's all"]
    marked = _markers_by_task(tasks, lines)
    assert [(m.project_slug, m.priority) for m in marked] == [(None, None)] * 2 + [("company", 1)]
    one_line = _markers_by_task(tasks[:2], ["pay rent and book flights to goa #company @admin"])
    assert [(m.project_slug, m.energy) for m in one_line] == [("company", "admin")] * 2


async def test_markers_land_on_the_task_they_were_written_with(store: Store, clock: Clock) -> None:
    tasks = [
        TaskSpec(title="Pay rent"),
        TaskSpec(title="Book flights to Goa"),
        TaskSpec(title="Call the CA about GST"),
    ]
    bot = Dispatcher(store, ScriptedParser(ParsedMessage(intent="dump", tasks=tasks)), clock=clock)
    text = "pay rent and book flights to goa\ncall the CA about GST #company !p1\nthat's all"
    [reply] = await bot.handle_text(text)
    lines = reply.text.splitlines()
    assert lines[2].startswith("#2 Book flights to Goa · inbox ·") and lines[2].endswith("P3")
    assert lines[3].startswith("#3 Call the CA about GST · company ·") and lines[3].endswith("P1")


class EveryLineParser:
    """Reads a message as a dump of its lines, up to the cap, the way the wire caps it."""

    async def parse(self, text: str, system: str, user_turn: str) -> ParseResult:
        tasks = [TaskSpec(title=line) for line in text.splitlines()][:MAX_TASKS]
        return ParseResult(parsed=ParsedMessage(intent="dump", tasks=tasks), usage=None)


async def test_a_message_at_the_task_cap_says_so(store: Store, clock: Clock) -> None:
    bot = Dispatcher(store, EveryLineParser(), clock=clock)
    [reply] = await bot.handle_text("\n".join(f"Errand {n}" for n in range(1, MAX_TASKS + 4)))
    lines = reply.text.splitlines()
    assert lines[0] == f"Filed {MAX_TASKS}:"
    assert lines[-1] == f"{MAX_TASKS} is the most I file from one message: send any others again."
    assert len(store.open_items()) == MAX_TASKS


async def test_comma_joined_tasks_file_with_their_guesses_marked(bot: Dispatcher) -> None:
    reply = await say(
        bot, "need to renew the passport, call the CA about GST and also book a dentist appointment"
    )
    lines = reply.text.splitlines()
    assert lines[0] == "Filed 3:"
    assert lines[2] == "#2 Call the CA about GST · company (a guess) · social · 15m · P3"
    assert lines[-1] == "Tap Edit to fix a guess."
    assert taps(reply)[-1] == "undo:1"


async def test_edit_by_text(bot: Dispatcher, store: Store) -> None:
    await say(bot, "book dentist")
    reply = await say(bot, "make that P1")
    assert reply.text == "#1 Book dentist → P1."
    assert taps(reply) == ["undo:3"]  # the op is the message id; replies count too
    await say(
        bot, "need to renew the passport, call the CA about GST and also book a dentist appointment"
    )
    edited = await say(bot, "the passport one takes 2h and is deep")
    assert edited.text == "#2 Renew passport → 2h, deep."
    item = store.get_item(2)
    assert item is not None and (item.estimate_min, item.energy) == (120, "deep")


# -- the voiced morning --------------------------------------------------------------------


async def test_the_morning_is_voiced_over_the_plain_list(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    seed(store)
    reply = await say(alive, "what's on my table")
    assert reply.html is not None
    assert reply.html.startswith("Morning! Two things today.\n\n<blockquote expandable>Today, ")
    assert reply.html.endswith("</blockquote>")
    assert reply.text.startswith(VOICED["morning"])
    assert " 1. #5 Buy a winter jacket · style · light · 30m · P3" in reply.text
    assert taps(reply) == ["habit:1", "habit:2", "habit:3"]
    assert (voice.last_purpose(), voice.last.tier) == ("morning", "cheap")
    brief = voice.last.brief
    # While the plan's numbers are live the voice sees numbers, not ids, so it can't mix them.
    assert "  1. Buy a winter jacket · Self & lifestyle/style" in brief
    assert "  2. Send the agency proposal · Income engines/agency" in brief
    assert "#5" not in brief.split("Today's plan")[1].split("Done today")[0]
    assert (
        "Daily habits (buttons under the plan; a tap marks one done): Workout, Hit protein "
        "target, Step count." in brief
    )
    # The plan is the spine's: the voice only speaks it, and its numbers pick.
    plan = store.plan_for(TODAY)
    assert plan is not None and [t["item_id"] for t in plan["tasks"]] == [1, 2, 4]
    picked = await say(alive, "2")
    assert picked.text.startswith("#1 Send the agency proposal → doing.")


async def test_a_later_ask_is_led_by_the_voice_over_the_open_list(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    seed(store)
    await say(alive, "what's on my table")
    table = await say(alive, "what's on my table")
    assert table.html is not None
    assert table.html.startswith(f"{VOICED['talk']}\n\n<blockquote>Table, Wed 11 Nov")
    assert "The list shown to him under your words (numbers live):" in voice.last.brief
    assert "(see Table)" in voice.last.brief
    # The plan's numbers are no longer live, so in the plan the voice sees ids instead.
    assert "its numbers have expired, so point at items by name" in voice.last.brief
    assert "  - #5 Buy a winter jacket" in voice.last.brief


async def test_a_mood_asked_with_the_first_ask_shapes_the_day(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    seed(store)
    reply = await say(alive, "I've got 30 min, low energy")  # a time window: a slice
    assert reply.text.startswith(VOICED["talk"])
    assert store.plan_for(TODAY) is None
    store.conn.execute("DELETE FROM mood_log")
    await say(alive, "I'm fried")
    day = await say(alive, "what's on my table")
    assert "Today, Wed 11 Nov · slow start" in day.text


async def test_a_morning_the_voice_cannot_speak_is_the_plain_list(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    seed(store)
    voice.fail = "error"
    reply = await say(alive, "what's on my table")
    assert reply.html is None
    assert reply.text.startswith("Today, Wed 11 Nov · focus")
    voice.fail = "budget"
    [again] = await alive.command("today", "")
    assert again.text.endswith(PLAIN_BUDGET_NOTE)


async def test_a_rest_day_morning_leaves_the_work_queue_out(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    seed(store)
    store.save_rest_days("2026-11", [TODAY], NOW)
    await say(alive, "what's on my table")
    morning = voice.last.brief
    assert voice.last_purpose() == "morning"
    assert "Today is one of his rest days this month: no work today." in morning
    assert "Next in line" not in morning and "Overdue" not in morning
    assert "Open items: 5 (" in morning  # the count stays, the work itself does not
    await say(alive, "what's my state?")
    assert "Next in line beyond today's plan:" in voice.last.brief  # asked, he gets the facts


async def test_an_empty_list_morning_invites_the_first_tasks(
    alive: Dispatcher, voice: FakeVoice
) -> None:
    reply = await say(alive, "what's on my table")
    assert "Your list is empty. Send me what's on your mind, one per line." in reply.text
    assert "shows everything" not in reply.text
    assert "Open items: none. His list is empty." in voice.last.brief


# -- mood, read and said back --------------------------------------------------------------


async def test_a_stated_mood_is_set_by_code_and_said_back(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    reply = await say(alive, "I'm fried")
    assert reply.text == VOICED["talk"]
    mood = store.current_mood(NOW)
    assert mood is not None and (mood.energy, mood.said) == ("light", "I'm fried")
    action = voice.last.brief
    assert "Code set his mood to light until 12:14; his table shows only light, admin" in action
    assert "He has not seen today's plan yet" in action
    voice.fail = "error"
    plain = await say(alive, "feeling sharp today")
    assert plain.text.startswith("Mood: deep until 12:14.")


async def test_a_light_mood_makes_a_light_morning(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    seed(store)
    await say(alive, "I'm fried")
    reply = await say(alive, "what's on my table")
    assert "Today, Wed 11 Nov · slow start" in reply.text
    assert voice.last_purpose() == "morning"  # the companion, not the coach: he isn't struggling


# -- a low day: the easing coach ---------------------------------------------------------


async def test_a_low_day_starts_slowly_with_the_coach(
    alive: Dispatcher, store: Store, voice: FakeVoice, clock: Clock
) -> None:
    seed(store)
    reply = await say(alive, "Bro, I'm feeling a little low, help me")
    assert reply.text == VOICED["coach"] and reply.html is None and reply.buttons == []
    assert (voice.last_purpose(), voice.last.tier) == ("coach", "deep")
    assert "easing coach, in the manner of a good psychologist" in voice.last.system
    assert "He just told you he is feeling low" in voice.last.brief
    assert "made for him but not shown to him as a list" in voice.last.brief
    mood = store.current_mood(NOW)
    assert mood is not None and mood.energy == "light"
    assert mood.said == "Bro, I'm feeling a little low, help me"
    plan = store.plan_for(TODAY)
    assert plan is not None and plan["mode"] == "gentle" and plan["shown"] is False

    # The coach keeps the conversation while he talks.
    clock.advance(minutes=5)
    await say(alive, "yeah, slept badly and too much on my mind")
    assert voice.last_purpose() == "coach"
    assert "Continue the conversation as his coach" in voice.last.brief
    clock.advance(minutes=40)
    await say(alive, "thanks!")
    assert voice.last_purpose() == "coach"

    # Asking for the day brings the gentle plan, voiced, and hands back to the companion.
    table = await say(alive, "what's on my table")
    assert "Today, Wed 11 Nov · slow start" in table.text
    assert voice.last_purpose() == "morning"
    plan = store.plan_for(TODAY)
    assert plan is not None and "shown" not in plan
    await say(alive, "thanks!")
    assert voice.last_purpose() == "talk"


async def test_the_coach_session_ends_after_a_quiet_while(
    alive: Dispatcher, voice: FakeVoice, clock: Clock
) -> None:
    await say(alive, "I'm wasting time")
    assert "he feels stuck and is losing time" in voice.last.brief
    clock.advance(minutes=46)
    await say(alive, "thanks!")
    assert voice.last_purpose() == "talk"


async def test_asking_for_the_table_on_a_low_day_folds_the_gentle_list(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    seed(store)
    reply = await say(alive, "I'm feeling low, what's on my table?")
    assert voice.last_purpose() == "coach"
    assert reply.html is not None and "<blockquote expandable>Today, Wed 11 Nov · slow start" in (
        reply.html
    )
    assert taps(reply) == ["habit:1", "habit:2", "habit:3"]


async def test_when_the_coach_cannot_speak_the_day_is_still_gentle(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    seed(store)
    voice.fail = "budget"
    reply = await say(alive, "Bro, I'm feeling a little low, help me")
    assert reply.text.startswith(GENTLE_TEXT)
    assert "Today, Wed 11 Nov · slow start" in reply.text
    assert reply.text.endswith(PLAIN_BUDGET_NOTE)


async def test_overwhelmed_with_tasks_files_them_then_eases(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    replies = await alive.handle_text("too much on my plate: file the GST return, call the bank")
    assert [r.text.splitlines()[0] for r in replies] == ["Filed 2:", VOICED["coach"]]
    assert len(store.open_items()) == 2
    assert "Code just filed what he sent" in voice.last.brief


# -- no Claude at all: exactly Phase 1 ---------------------------------------------------


class SpentParser:
    """The budget gate refuses the parse: the month's cap is reached."""

    async def parse(self, text: str, system: str, user_turn: str) -> ParseResult:
        raise BudgetExhaustedError("spent $20.00 of $20.00 this month")


async def test_a_spent_budget_is_exactly_phase1_and_never_voiced(
    store: Store, clock: Clock, voice: FakeVoice
) -> None:
    seed(store)
    brain = Brain(store, voice, cap_usd=20.0)
    bot = Dispatcher(store, SpentParser(), clock=clock, brain=brain)
    [plan] = await bot.handle_text("what's on my table")
    assert plan.html is None
    assert plan.text.startswith("Today, Wed 11 Nov · focus")
    assert plan.text.endswith(BUDGET_NOTE)
    [filed] = await bot.handle_text("Dump a few tasks")
    assert filed.text.startswith("Filed #6 in inbox")  # no AI to tell talk from a task
    assert voice.heard == []


# -- the brain itself ----------------------------------------------------------------------


def test_the_brain_calls_him_by_name(store: Store, voice: FakeVoice) -> None:
    learned = Brain(store, voice, cap_usd=20.0)
    learned.learn_name("Sudhanshu ")
    assert learned.name == "Sudhanshu"
    configured = Brain(store, voice, cap_usd=20.0, name="Sid")
    configured.learn_name("Sudhanshu")
    assert configured.name == "Sid"
    assert "His name is Sid." in configured._system()
    assert "You don't know his name" in Brain(store, voice, cap_usd=20.0)._system()


@pytest.mark.parametrize(
    ("telegram_name", "called"),
    [
        ("Sudhanshu", "Sudhanshu"),
        ("Al", "Al"),
        ("सुधांशु", "सुधांशु"),
        ("Sr", ""),
        ("AK", ""),
        ("J.", ""),
        ("", ""),
    ],
)
def test_a_telegram_name_is_used_only_when_it_reads_as_a_name(
    store: Store, voice: FakeVoice, telegram_name: str, called: str
) -> None:
    brain = Brain(store, voice, cap_usd=20.0)
    brain.learn_name(telegram_name)
    assert brain.name == called


# -- the coach and the list he sees ----------------------------------------------------------


async def test_a_slow_start_he_did_not_see_leaves_his_list_alone(
    alive: Dispatcher, store: Store, voice: FakeVoice, clock: Clock
) -> None:
    seed(store)
    await say(alive, "what's on my table")  # the day's plan
    await say(alive, "what's on my table")  # then the table, which he is looking at
    seen = list(alive.state.live_slice(clock.now))
    await say(alive, "I'm wasting time")  # the coach eases him in; the slow start stays hidden
    assert voice.last_purpose() == "coach"
    assert alive.state.live_slice(clock.now) == seen
    assert "not shown to him as a list; point at its items by name" in voice.last.brief
    started = await say(alive, "1")
    assert started.text.startswith(f"#{seen[0]} ")


async def test_asking_for_the_table_mid_session_folds_the_slow_start_under_the_coach(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    seed(store)
    first = await say(alive, "Bro, I'm feeling a little low, help me")
    assert first.html is None  # nothing listed when he didn't ask
    reply = await say(alive, "I'm feeling low, what's on my table?")
    assert voice.last_purpose() == "coach"
    assert "Continue the conversation as his coach" in voice.last.brief
    assert reply.html is not None
    assert "<blockquote expandable>Today, Wed 11 Nov · slow start" in reply.html
    assert taps(reply) == ["habit:1", "habit:2", "habit:3"]


# -- editing by text --------------------------------------------------------------------------


async def test_that_means_whichever_came_up_last(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    dsa = add(store, "Two DSA problems", "dsa")
    store.mutate_item(
        dsa, {"status": "doing", "started_at": "2026-11-11T03:40:00Z"}, "started", NOW, 0
    )
    clock.advance(minutes=2)
    await say(bot, "book dentist")
    that = bot._that(clock.now)
    assert that is not None and that.title == "Book dentist"  # filed after he started the DSA
    store.mutate_item(dsa, {"started_at": "2026-11-11T03:50:00Z"}, "started", clock.now, 0)
    that = bot._that(clock.now)
    assert that is not None and that.title == "Two DSA problems"  # started after the filing


@pytest.mark.parametrize(
    ("text", "minutes"),
    [
        ("2h", 120),
        ("1.5 hours", 90),
        ("1h30", 90),
        ("1h30m", 90),
        ("1h 30m", 90),
        ("1 hr 30 min", 90),
        ("45 min", 45),
        ("45", 45),
        ("takes 2h and is deep", 120),
        ("deep", None),
    ],
)
def test_durations_read_hours_and_minutes_together(text: str, minutes: int | None) -> None:
    assert _minutes(text) == minutes
