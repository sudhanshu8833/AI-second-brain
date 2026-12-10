"""The push engine end to end, without Telegram: the Pusher over a real store and dispatcher,
a fake voice, and a recording `send`. Plus its configuration from the environment."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

import pytest
from telegram.ext import Application

from second_brain.bot.brain import Brain
from second_brain.bot.budget import Budget
from second_brain.bot.dispatch import Dispatcher
from second_brain.bot.push import Pusher
from second_brain.config import ConfigError, load_config
from second_brain.core.push import PushPolicy, Window
from second_brain.core.render import Reply
from second_brain.jobs import register_jobs
from second_brain.store.repo import Store
from tests.conftest import IST, Clock, FakeVoice, _dispatcher
from tests.test_claude import voice_for
from tests.test_handlers import FakeTelegram

DAY = date(2026, 12, 10)  # a Thursday; 20 Dec is the month's only rest day below


def at(hh: int, mm: int = 0, day: date = DAY) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=IST)


@dataclass
class Outbox:
    """Stands in for Telegram: keeps what was sent, or fails on demand."""

    sent: list[list[Reply]] = field(default_factory=list)
    fail: bool = False

    async def __call__(self, replies: list[Reply]) -> None:
        if self.fail:
            raise OSError("network down")
        self.sent.append(replies)

    @property
    def last(self) -> Reply:
        return self.sent[-1][0]


def add(
    store: Store, title: str, project: str, *, priority: int = 3, due: date | None = None
) -> int:
    p = store.project_by_slug(project)
    assert p is not None
    return store.create_item(
        title=title,
        project_id=p.id,
        priority=priority,
        estimate_min=30,
        energy="light",
        soft_deadline=due,
        tag_confidence=1.0,
        source_message_id=None,
        now=at(9, day=DAY - timedelta(days=3)),
        op=0,
    )


@pytest.fixture
def bot(store: Store, parser: object, clock: Clock, voice: FakeVoice) -> Dispatcher:
    clock.now = at(7)
    store.save_rest_days("2026-12", [date(2026, 12, 20)], clock.now)
    brain = Brain(store, voice, cap_usd=20.0, name="Sid")
    return _dispatcher(store, parser, clock, brain)  # type: ignore[arg-type]


def make_pusher(bot: Dispatcher, policy: PushPolicy, *, enabled: bool = True) -> Pusher:
    """A pusher whose env defaults are `policy` (the dispatcher holds them, for the dials)."""
    bot.push_policy = policy
    return Pusher(bot, enabled=enabled)


@pytest.fixture
def pusher(bot: Dispatcher) -> Pusher:
    return make_pusher(bot, PushPolicy())


@pytest.fixture
def outbox() -> Outbox:
    return Outbox()


# -- the morning note -----------------------------------------------------------------------


async def test_the_morning_note_arrives_unasked_at_seven_and_only_once(
    pusher: Pusher, outbox: Outbox, voice: FakeVoice, store: Store, clock: Clock
) -> None:
    add(store, "Send the agency proposal", "agency", priority=1)
    clock.now = at(6, 59)
    assert await pusher.tick(outbox) == []
    clock.now = at(7)
    assert await pusher.tick(outbox) == ["morning"]
    reply = outbox.last
    assert reply.text.startswith("Morning! Two things today.")
    assert "Send the agency proposal" in reply.text  # the plain plan, folded underneath
    assert reply.buttons  # the habit buttons
    assert voice.last.purpose == "morning"
    assert "You are writing first" in voice.last.brief
    clock.advance(minutes=1)
    assert await pusher.tick(outbox) == []  # once a day
    assert len(outbox.sent) == 1
    assert store.pushes_sent(DAY) == {"morning"}


async def test_after_the_morning_note_a_reply_number_starts_its_item(
    pusher: Pusher, bot: Dispatcher, outbox: Outbox, store: Store, clock: Clock
) -> None:
    item = add(store, "Send the agency proposal", "agency", priority=1)
    await pusher.tick(outbox)
    clock.advance(minutes=5)
    [reply] = await bot.handle_text("1")  # the plan's numbers are live, no model call
    assert reply.text.startswith(f"#{item} Send the agency proposal → doing")


async def test_after_the_morning_note_his_first_ask_shows_the_full_table(
    pusher: Pusher, bot: Dispatcher, outbox: Outbox, store: Store, clock: Clock, voice: FakeVoice
) -> None:
    add(store, "Send the agency proposal", "agency", priority=1)
    await pusher.tick(outbox)
    clock.advance(hours=1)
    await bot.handle_text("what's on my table")
    assert voice.last.purpose == "talk"  # the table, not a second morning note


async def test_a_missed_morning_is_caught_up_once_before_noon(
    pusher: Pusher, outbox: Outbox, clock: Clock
) -> None:
    clock.now = at(10, 40)  # the Mac slept through 07:00
    assert await pusher.tick(outbox) == ["morning"]
    assert await pusher.tick(outbox) == []


async def test_after_noon_a_missed_morning_is_let_go(
    pusher: Pusher, outbox: Outbox, clock: Clock
) -> None:
    clock.now = at(12, 5)
    assert await pusher.tick(outbox) == []
    assert outbox.sent == []


async def test_no_morning_note_when_he_asked_for_his_day_first(
    pusher: Pusher, bot: Dispatcher, outbox: Outbox, clock: Clock
) -> None:
    clock.now = at(6, 30)
    await bot.command("today", "")
    clock.now = at(7)
    assert await pusher.tick(outbox) == []


async def test_a_rest_day_gets_the_rest_note_and_nothing_else(
    pusher: Pusher, outbox: Outbox, store: Store, clock: Clock, voice: FakeVoice
) -> None:
    add(store, "Send the agency proposal", "agency", priority=1, due=date(2026, 12, 21))
    rest = date(2026, 12, 20)
    clock.now = at(7, day=rest)
    assert await pusher.tick(outbox) == ["morning"]
    assert "rest day" in outbox.last.text
    assert "one of his rest days" in voice.last.brief
    for hh in (13, 15, 21):
        clock.now = at(hh, day=rest)
        assert await pusher.tick(outbox) == []
    assert len(outbox.sent) == 1


# -- the evening close ----------------------------------------------------------------------


async def test_the_evening_close_wraps_the_day_with_habit_and_word_buttons(
    pusher: Pusher, bot: Dispatcher, outbox: Outbox, store: Store, clock: Clock, voice: FakeVoice
) -> None:
    item = add(store, "Two DSA problems", "dsa")
    clock.now = at(18)
    await bot.handle_tap(f"done:{item}")
    workout = store.habits()[0]
    await bot.handle_tap(f"habit:{workout.id}")
    store.record_push(DAY, "morning", at(7))
    clock.now = at(21)
    assert await pusher.tick(outbox) == ["evening"]
    reply = outbox.last
    assert reply.text == "Good day. How was it, in a word?"
    data = [b.data for row in reply.buttons for b in row]
    assert f"habit:{workout.id}" not in data  # done already
    assert [d for d in data if d.startswith("eve:")] == [
        "eve:great",
        "eve:good",
        "eve:meh",
        "eve:rough",
    ]
    assert voice.last.purpose == "evening"
    assert "Hit protein target" in voice.last.brief and "Two DSA problems" in voice.last.brief


async def test_his_word_for_the_day_is_logged_and_answered(
    bot: Dispatcher, store: Store, clock: Clock, voice: FakeVoice
) -> None:
    clock.now = at(21, 5)
    [reply] = await bot.handle_tap("eve:meh")
    assert store.evening_word(DAY) == "meh"
    assert reply.text == "Talk reply."
    assert 'tapped "meh"' in voice.last.brief
    voice.fail = "budget"
    [reply] = await bot.handle_tap("eve:rough")
    assert store.evening_word(DAY) == "rough"  # the latest tap wins
    assert reply.text.startswith("Rough one, logged.")


async def test_the_evening_close_in_plain_words_when_the_voice_cannot_speak(
    pusher: Pusher, outbox: Outbox, clock: Clock, voice: FakeVoice
) -> None:
    voice.fail = "budget"
    clock.now = at(21, 30)
    assert await pusher.tick(outbox) == ["evening"]
    assert outbox.last.text.splitlines() == [
        "Closing the day.",
        "Nothing closed today, and that's allowed.",
        "Habits still open: Workout, Hit protein target, Step count.",
        "How was today, in a word?",
    ]


# -- the nudge ------------------------------------------------------------------------------


async def test_one_nudge_at_the_midday_window_with_its_actions(
    pusher: Pusher, outbox: Outbox, store: Store, clock: Clock, voice: FakeVoice
) -> None:
    item = add(store, "Check the RERA approval", "bhopal-land", priority=2, due=DAY + timedelta(1))
    store.record_push(DAY, "morning", at(7))
    clock.now = at(12, 59)
    assert await pusher.tick(outbox) == []
    clock.now = at(13)
    assert await pusher.tick(outbox) == ["nudge"]
    reply = outbox.last
    assert reply.text == "The RERA check is due tomorrow."
    [nudge] = store.nudge_history(DAY)
    assert (nudge.item_id, nudge.kind, nudge.response) == (item, "deadline_tomorrow", None)
    labels = [b.label for row in reply.buttons for b in row]
    assert labels == ["Start", "Done", "Snooze 3 days", "Drop"]
    assert "due tomorrow" in voice.last.brief and voice.last.purpose == "nudge"
    clock.now = at(16)
    assert await pusher.tick(outbox) == []  # one a day


async def test_no_nudge_when_nothing_qualifies(
    pusher: Pusher, outbox: Outbox, store: Store, clock: Clock
) -> None:
    add(store, "Someday: learn the guitar", "style", priority=4)
    clock.now = at(13)
    store.record_push(DAY, "morning", at(7))
    assert await pusher.tick(outbox) == []
    assert store.nudge_history(DAY) == []


async def test_no_nudge_while_he_is_talking_to_it(
    pusher: Pusher, bot: Dispatcher, outbox: Outbox, store: Store, clock: Clock
) -> None:
    add(store, "Check the RERA approval", "bhopal-land", due=DAY)
    store.record_push(DAY, "morning", at(7))
    clock.now = at(12, 50)
    await bot.handle_tap("keep")  # he is in the chat
    clock.now = at(13, 30)
    assert await pusher.tick(outbox) == []
    clock.now = at(13, 51)
    assert await pusher.tick(outbox) == ["nudge"]


async def test_the_nudge_buttons_act_and_log_his_answer(
    pusher: Pusher, bot: Dispatcher, outbox: Outbox, store: Store, clock: Clock
) -> None:
    item = add(store, "Check the RERA approval", "bhopal-land", due=DAY)
    store.record_push(DAY, "morning", at(7))
    clock.now = at(13)
    await pusher.tick(outbox)
    nudge_start = outbox.last.buttons[0][0].data
    [reply] = await bot.handle_tap(nudge_start)
    assert reply.text.startswith(f"#{item} Check the RERA approval → doing")
    [record] = store.nudge_history(DAY)
    assert record.response == "start"


async def test_snooze_keeps_the_item_quiet_for_three_days(
    pusher: Pusher, bot: Dispatcher, outbox: Outbox, store: Store, clock: Clock
) -> None:
    add(store, "Check the RERA approval", "bhopal-land", due=DAY)
    for day in range(10, 15):
        store.record_push(date(2026, 12, day), "morning", at(7))
    clock.now = at(13)
    await pusher.tick(outbox)
    snooze = outbox.last.buttons[1][0].data
    [reply] = await bot.handle_tap(snooze)
    assert reply.text.endswith("alone until Sun 13 Dec.")
    # Sun 13 Dec is review Sunday, which takes no nudge; Monday it comes.
    for day, expect in ((11, []), (12, []), (13, []), (14, ["nudge"])):
        clock.now = at(14, day=date(2026, 12, day))
        assert await pusher.tick(outbox) == expect


async def test_a_nudge_kind_ignored_twice_is_demoted(
    pusher: Pusher, outbox: Outbox, store: Store, clock: Clock
) -> None:
    """Two deadline-tomorrow nudges go unanswered; on day three a weaker overdue item wins."""
    a = add(store, "Agency proposal", "agency", priority=1, due=date(2026, 12, 11))
    b = add(store, "Company payroll", "company", priority=1, due=date(2026, 12, 12))
    c = add(store, "Forex licence call", "forex-brokerage", priority=1, due=date(2026, 12, 13))
    late = add(store, "Renew passport", "life-admin", priority=4, due=date(2026, 12, 9))
    for day in (10, 11, 12):
        store.record_push(date(2026, 12, day), "morning", at(7))
    picks = []
    for day in (10, 11, 12):
        clock.now = at(13, day=date(2026, 12, day))
        await pusher.tick(outbox)
        picks.append(store.nudge_history(date(2026, 12, day))[-1].item_id)
    assert picks[:2] == [a, b]  # the strongest: P1, due tomorrow
    history = store.nudge_history(DAY)
    assert [r.response for r in history[:2]] == ["ignored", "ignored"]
    assert picks[2] == late  # deadline-tomorrow is demoted, so the overdue follow-up wins
    assert c not in picks


async def test_a_nudge_he_acted_on_by_text_is_not_ignored(
    pusher: Pusher, bot: Dispatcher, outbox: Outbox, store: Store, clock: Clock
) -> None:
    item = add(store, "Check the RERA approval", "bhopal-land", due=DAY)
    store.record_push(DAY, "morning", at(7))
    clock.now = at(13)
    await pusher.tick(outbox)
    clock.now = at(17)
    await bot.handle_tap(f"start:{item}")  # from the table, not the nudge
    clock.now = at(9, day=DAY + timedelta(days=1))
    await pusher.tick(outbox)
    [record] = store.nudge_history(DAY)
    assert record.response == "acted"


# -- the hard limits and the switch ---------------------------------------------------------


async def test_three_unasked_messages_on_a_full_day_and_never_a_fourth(
    pusher: Pusher, outbox: Outbox, store: Store, clock: Clock
) -> None:
    add(store, "Check the RERA approval", "bhopal-land", due=DAY)
    sent = []
    for minute in range(0, 24 * 60, 15):
        clock.now = at(0) + timedelta(minutes=minute)
        sent += await pusher.tick(outbox)
    assert sent == ["morning", "nudge", "evening"]
    assert len(outbox.sent) == 3


async def test_a_lower_daily_cap_is_obeyed(
    bot: Dispatcher, outbox: Outbox, store: Store, clock: Clock
) -> None:
    add(store, "Check the RERA approval", "bhopal-land", due=DAY)
    pusher = make_pusher(bot, PushPolicy(daily_cap=2))
    sent = []
    for hh in range(24):
        clock.now = at(hh)
        sent += await pusher.tick(outbox)
    assert sent == ["morning", "nudge"]


async def test_nothing_goes_out_in_quiet_hours_but_the_fixed_digests(
    bot: Dispatcher, outbox: Outbox, store: Store, clock: Clock
) -> None:
    """Every minute of a day with a nudge always due: only the digests ever land in 22-08."""
    add(store, "Check the RERA approval", "bhopal-land", due=DAY)
    policy = PushPolicy(nudge_at=time(5), evening_at=time(22, 30))
    pusher = make_pusher(bot, policy)
    when: dict[str, time] = {}
    for minute in range(24 * 60):
        clock.now = at(0) + timedelta(minutes=minute)
        for kind in await pusher.tick(outbox):
            when[kind] = clock.now.time()
    assert when == {"morning": time(7), "nudge": time(8), "evening": time(22, 30)}
    assert not policy.quiet.contains(when["nudge"])


async def test_turned_off_it_sends_nothing(
    bot: Dispatcher, outbox: Outbox, store: Store, clock: Clock, voice: FakeVoice
) -> None:
    add(store, "Check the RERA approval", "bhopal-land", due=DAY)
    pusher = make_pusher(bot, PushPolicy(), enabled=False)
    for hh in range(24):
        clock.now = at(hh)
        assert await pusher.tick(outbox) == []
    assert outbox.sent == [] and voice.heard == []


async def test_a_failed_send_is_retried_on_the_next_tick(
    pusher: Pusher, outbox: Outbox, store: Store, clock: Clock
) -> None:
    add(store, "Check the RERA approval", "bhopal-land", due=DAY)
    outbox.fail = True
    clock.now = at(7)
    assert await pusher.tick(outbox) == []
    clock.now = at(13)
    assert await pusher.tick(outbox) == []  # the morning still not out; the nudge failed too
    assert store.nudge_history(DAY) == []  # a nudge that never reached him is not logged
    outbox.fail = False
    clock.now = at(13, 1)
    assert await pusher.tick(outbox) == ["nudge"]  # past noon, the morning is let go
    clock.now = at(7, day=DAY + timedelta(days=1))
    assert await pusher.tick(outbox) == ["morning"]


async def test_unasked_messages_pass_the_budget_gate_and_are_booked(
    store: Store, parser: object, clock: Clock
) -> None:
    clock.now = at(7)
    store.save_rest_days("2026-12", [date(2026, 12, 20)], clock.now)
    budget = Budget(store, 20.0, clock=clock)
    voice, calls = voice_for(budget)
    bot = _dispatcher(store, parser, clock, Brain(store, voice, cap_usd=20.0))  # type: ignore[arg-type]
    add(store, "Check the RERA approval", "bhopal-land", due=DAY)
    outbox = Outbox()
    pusher = make_pusher(bot, PushPolicy())
    for hh in (7, 13, 21):
        clock.now = at(hh)
        await pusher.tick(outbox)
    purposes = [r[0] for r in store.conn.execute("SELECT purpose FROM spend_ledger ORDER BY id")]
    assert purposes == ["morning", "nudge", "evening"]
    assert len(calls.calls) == 3
    assert store.month_spend("2026-12") < 0.01  # a whole day of pushes costs well under a cent


async def test_past_the_budget_the_plain_text_still_goes_out(
    store: Store, parser: object, clock: Clock
) -> None:
    clock.now = at(7)
    store.save_rest_days("2026-12", [date(2026, 12, 20)], clock.now)
    voice, calls = voice_for(Budget(store, 0.0, clock=clock))
    bot = _dispatcher(store, parser, clock, Brain(store, voice, cap_usd=0.0))  # type: ignore[arg-type]
    item = add(store, "Check the RERA approval", "bhopal-land", due=DAY)
    outbox = Outbox()
    pusher = make_pusher(bot, PushPolicy())
    assert await pusher.tick(outbox) == ["morning"]
    assert "Today, Thu 10 Dec · focus" in outbox.last.text
    clock.now = at(13)
    assert await pusher.tick(outbox) == ["nudge"]
    assert outbox.last.text == (
        f"A nudge: #{item} Check the RERA approval is due today. Worth a few minutes today?"
    )
    assert calls.calls == []


# -- configuration --------------------------------------------------------------------------

ENV = {
    "TELEGRAM_BOT_TOKEN": "t",
    "TELEGRAM_ALLOWED_CHAT_ID": "42",
    "ANTHROPIC_API_KEY": "k",
}


def test_the_push_engine_is_on_by_default_with_the_captains_times() -> None:
    config = load_config(ENV)
    assert config.push_enabled is True
    assert config.push == PushPolicy(
        morning_at=time(7),
        evening_at=time(21),
        nudge_at=time(13),
        quiet=Window(time(22), time(8)),
        daily_cap=3,
    )


def test_push_settings_come_from_the_environment() -> None:
    config = load_config(
        {
            **ENV,
            "SB_PUSH_ENABLED": "off",
            "SB_MORNING_AT": "07:30",
            "SB_EVENING_AT": "20:45",
            "SB_NUDGE_AT": "12:15",
            "SB_QUIET_HOURS": "23:00-07:00",
            "SB_PUSH_DAILY_CAP": "2",
        }
    )
    assert config.push_enabled is False
    assert config.push == replace(
        PushPolicy(),
        morning_at=time(7, 30),
        evening_at=time(20, 45),
        nudge_at=time(12, 15),
        quiet=Window(time(23), time(7)),
        daily_cap=2,
    )


@pytest.mark.parametrize(
    ("name", "value", "says"),
    [
        ("SB_PUSH_ENABLED", "maybe", "SB_PUSH_ENABLED"),
        ("SB_MORNING_AT", "7am", "SB_MORNING_AT"),
        ("SB_MORNING_AT", "12:30", "before 12:00"),
        ("SB_NUDGE_AT", "21:30", "before SB_EVENING_AT"),
        ("SB_QUIET_HOURS", "22:00", "SB_QUIET_HOURS"),
        ("SB_PUSH_DAILY_CAP", "-1", "negative"),
        ("SB_PUSH_DAILY_CAP", "three", "whole number"),
    ],
)
def test_bad_push_settings_are_refused(name: str, value: str, says: str) -> None:
    with pytest.raises(ConfigError, match=says):
        load_config({**ENV, name: value})


# -- the job that runs it -------------------------------------------------------------------


async def test_the_push_job_sends_to_his_chat_and_records_what_it_sent(
    pusher: Pusher, bot: Dispatcher, clock: Clock
) -> None:
    app = Application.builder().token("123:TEST").build()
    register_jobs(app, bot, pusher, 1001)
    assert app.job_queue is not None
    [job] = [j for j in app.job_queue.jobs() if j.name == "push"]
    telegram = FakeTelegram()
    clock.now = at(7)
    await job.callback(SimpleNamespace(bot=telegram))  # type: ignore[arg-type]
    [(text, _, _)] = telegram.sent
    assert text.startswith("Morning! Two things today.")
    [out] = bot.store.conn.execute("SELECT text FROM messages WHERE direction = 'out'")
    assert out[0].startswith("Morning! Two things today.\n\nToday, Thu 10 Dec · focus")
    assert bot.store.pushes_sent(DAY) == {"morning"}


def test_turned_off_no_push_job_is_registered(bot: Dispatcher) -> None:
    app = Application.builder().token("123:TEST").build()
    register_jobs(app, bot, make_pusher(bot, PushPolicy(), enabled=False), 1001)
    assert app.job_queue is not None
    assert "push" not in [j.name for j in app.job_queue.jobs()]
