"""Knowing him, end to end without Telegram: the weekly profile, his feelings over time, the
Sunday review on the review model, and the dials he turns from the chat."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time, timedelta

import pytest

from second_brain.bot.brain import Brain
from second_brain.bot.budget import Budget
from second_brain.bot.claude import ClaudeVoice
from second_brain.bot.context import build_snapshot
from second_brain.bot.dispatch import Dispatcher
from second_brain.bot.knowing import feeling_summary, profile_text, refresh_profile, week_facts
from second_brain.bot.push import Pusher
from second_brain.core.dials import DEFAULT, Dial, DialError, apply_overrides, change, normalize
from second_brain.core.feelings import EVENING_SCORES, Feeling, summarize, summary_line
from second_brain.core.parse import ParsedMessage, ParseResult, SettingSpec, WireSetting
from second_brain.core.profile import Profile, render_profile
from second_brain.core.push import PushPolicy, Window
from second_brain.core.review import review_week
from second_brain.core.voice import render_snapshot
from second_brain.store.repo import Store
from tests.conftest import IST, Clock, FakeVoice, _dispatcher
from tests.test_claude import FakeBeta, FakeBetaMessages, FakeVoiceClient
from tests.test_push import Outbox, add
from tests.wire import wire

THU = date(2026, 12, 10)
SUN = date(2026, 12, 13)
MON = date(2026, 12, 14)
WEEK = date(2026, 12, 7)  # the Monday of the week Sunday 13 Dec reviews
REVIEW_MODEL = "claude-sonnet-5-5"


def at(hh: int, mm: int = 0, day: date = THU) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=IST)


class ScriptedParser:
    """Reads every message as the next parse it was given."""

    def __init__(self, *parsed: ParsedMessage) -> None:
        self.queue = list(parsed)

    async def parse(self, text: str, system: str, user_turn: str) -> ParseResult:
        return ParseResult(parsed=self.queue.pop(0), usage=None)


@pytest.fixture
def bot(store: Store, clock: Clock, voice: FakeVoice) -> Dispatcher:
    clock.now = at(9)
    store.save_rest_days("2026-12", [date(2026, 12, 20)], clock.now)
    brain = Brain(store, voice, cap_usd=20.0, name="Sid", review_model=REVIEW_MODEL)
    return _dispatcher(store, ScriptedParser(), clock, brain)  # type: ignore[arg-type]


@pytest.fixture
def outbox() -> Outbox:
    return Outbox()


def says(bot: Dispatcher, *parsed: ParsedMessage) -> None:
    bot.parser = ScriptedParser(*parsed)


def dial(name: Dial, value: str) -> ParsedMessage:
    return ParsedMessage(intent="settings", settings=[SettingSpec(dial=name, value=value)])


def mark_sent(store: Store, day: date, *kinds: str) -> None:
    for kind in kinds:
        store.record_push(day, kind, at(7, day=day))  # type: ignore[arg-type]


# -- the dials ------------------------------------------------------------------------------


def test_the_wire_carries_settings_only_for_the_settings_intent() -> None:
    turned = [
        WireSetting(dial="morning_at", value=" 7:30am "),
        WireSetting(dial="nudges", value=""),
    ]
    parsed = wire(intent="settings", tasks=[], settings=turned).to_parsed()
    assert parsed.settings == [SettingSpec(dial="morning_at", value="7:30am")]
    assert wire(intent="talk", tasks=[], settings=turned).to_parsed().settings == []


@pytest.mark.parametrize(
    ("name", "said", "stored", "field", "expect"),
    [
        ("morning_at", "7:30am", "07:30", "morning_at", time(7, 30)),
        ("evening_at", "9:30 pm", "21:30", "evening_at", time(21, 30)),
        ("nudge_at", "2pm", "14:00", "nudge_at", time(14, 0)),
        ("review_at", "19:00", "19:00", "review_at", time(19, 0)),
        ("quiet_hours", "11pm to 7am", "23:00-07:00", "quiet", Window(time(23), time(7))),
        ("nudges", "off", "off", "nudges", False),
        ("review", "off", "off", "review", False),
        ("daily_cap", "2", "2", "daily_cap", 2),
    ],
)
async def test_each_dial_is_parsed_validated_stored_and_read_by_the_scheduler(
    bot: Dispatcher,
    store: Store,
    name: Dial,
    said: str,
    stored: str,
    field: str,
    expect: object,
) -> None:
    says(bot, dial(name, said))
    [reply] = await bot.handle_text(f"set {name} to {said}")
    assert reply.text.startswith("Done: ")
    assert store.settings("push.") == {f"push.{name}": stored}
    # The push engine reads the dial on its next tick, with no restart.
    assert getattr(Pusher(bot).policy, field) == expect
    assert [b.label for b in reply.buttons[0]] == ["Put it back"]


async def test_a_dial_says_the_change_back_in_plain_words(bot: Dispatcher) -> None:
    says(bot, dial("morning_at", "7:30"), dial("nudges", "off"), dial("daily_cap", "2"))
    [morning] = await bot.handle_text("morning note at 7:30")
    assert morning.text == "Done: your morning note comes at 07:30 now (it was 07:00)."
    [nudges] = await bot.handle_text("no more nudges")
    assert nudges.text == "Done: no more nudges."
    [cap] = await bot.handle_text("at most 2 a day")
    assert cap.text == "Done: at most 2 unasked messages a day now (it was 3)."


async def test_a_morning_dial_moves_the_morning_note(
    bot: Dispatcher, store: Store, clock: Clock, outbox: Outbox
) -> None:
    says(bot, dial("morning_at", "7:30"))
    await bot.handle_text("morning note at 7:30 please")
    pusher = Pusher(bot)
    clock.now = at(7, day=date(2026, 12, 11))
    assert await pusher.tick(outbox) == []
    clock.now = at(7, 30, day=date(2026, 12, 11))
    assert await pusher.tick(outbox) == ["morning"]


async def test_nudges_off_means_no_nudge(
    bot: Dispatcher, store: Store, clock: Clock, outbox: Outbox
) -> None:
    add(store, "Check the RERA approval", "bhopal-land", due=THU)
    mark_sent(store, THU, "morning")
    says(bot, dial("nudges", "off"), dial("nudges", "on"))
    await bot.handle_text("stop the nudges")
    pusher = Pusher(bot)
    clock.now = at(14)
    assert await pusher.tick(outbox) == []
    await bot.handle_text("nudges back on")
    clock.now = at(14, 1)
    assert await pusher.tick(outbox) == []  # he was active in the chat a minute ago
    clock.now = at(15, 30)
    assert await pusher.tick(outbox) == ["nudge"]


@pytest.mark.parametrize(
    ("name", "said", "why"),
    [
        ("morning_at", "1pm", "before 12:00"),
        ("nudge_at", "22:00", "before the evening close"),
        ("evening_at", "noon", "before the evening close"),
        ("morning_at", "soonish", "couldn't read"),
        ("quiet_hours", "late", "couldn't read"),
        ("daily_cap", "9", "0 to 6"),
        ("nudges", "maybe", "isn't on or off"),
    ],
)
async def test_a_dial_that_cannot_run_is_refused_and_nothing_is_stored(
    bot: Dispatcher, store: Store, name: Dial, said: str, why: str
) -> None:
    says(bot, dial(name, said))
    [reply] = await bot.handle_text(f"{name} {said}")
    assert why in reply.text
    assert not reply.buttons
    assert store.settings("push.") == {}
    assert Pusher(bot).policy == PushPolicy()


async def test_put_it_back_and_default_undo_a_dial(bot: Dispatcher, store: Store) -> None:
    says(bot, dial("quiet_hours", "23:00-07:00"), dial("evening_at", "21:30"))
    [reply] = await bot.handle_text("quiet hours 11pm to 7am")
    [back] = await bot.handle_tap(reply.buttons[0][0].data)
    assert back.text == "Done: quiet hours are 22:00-08:00: no nudge then now (it was 23:00-07:00)."
    assert store.settings("push.") == {"push.quiet_hours": "22:00-08:00"}
    await bot.handle_text("evening at 9:30")
    says(bot, dial("evening_at", "default"))
    [reset] = await bot.handle_text("evening close back to normal")
    assert reset.text == (
        "Done: the evening close comes at 21:00 now, back to the default (it was 21:30)."
    )
    assert "push.evening_at" not in store.settings("push.")


async def test_settings_with_nothing_to_change_shows_the_dials(
    bot: Dispatcher, store: Store
) -> None:
    store.set_setting("push.morning_at", "07:30", at(9))
    says(bot, ParsedMessage(intent="settings"))
    [reply] = await bot.handle_text("what are my settings?")
    assert "- Morning note: 07:30 (you set this)" in reply.text
    assert "- Evening close: 21:00\n" in reply.text
    assert "- Sunday review: on, at 18:00" in reply.text
    [command] = await bot.command("settings", "")
    assert command.text == reply.text


def test_a_stale_override_never_stops_the_engine() -> None:
    base = PushPolicy(nudge_at=time(13), evening_at=time(21))
    # Stored when the evening was later; with a nudge at 22:00 the policy cannot run.
    assert apply_overrides(base, {"push.nudge_at": "22:00"}) == base
    assert apply_overrides(base, {"push.morning_at": "gibberish"}) == base
    assert apply_overrides(base, {"push.morning_at": "07:30"}).morning_at == time(7, 30)
    assert normalize("quiet_hours", "off") == "off"
    assert normalize("quiet_hours", "10pm-10pm") == "off"
    assert normalize("morning_at", "reset") == DEFAULT
    with pytest.raises(DialError):
        change(base, {}, "morning_at", "25:00")


async def test_quiet_hours_off_lets_a_nudge_through_late(
    bot: Dispatcher, store: Store, clock: Clock, outbox: Outbox
) -> None:
    add(store, "Check the RERA approval", "bhopal-land", due=THU)
    mark_sent(store, THU, "morning")
    says(bot, dial("nudge_at", "7:00"), dial("quiet_hours", "off"))
    await bot.handle_text("nudge from 7")
    await bot.handle_text("no quiet hours")
    clock.now = at(7, 30, day=date(2026, 12, 11))
    mark_sent(store, date(2026, 12, 11), "morning")
    assert await Pusher(bot).tick(outbox) == ["nudge"]


# -- feelings over time ---------------------------------------------------------------------


async def test_struggles_evening_words_and_feeling_notes_make_one_series(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    says(bot, ParsedMessage(intent="talk", struggle="stuck"))
    await bot.handle_text("I keep wasting the afternoon, can't start")
    clock.now = at(21, 5)
    await bot.handle_tap("eve:rough")
    note = store.notes.add_note("feeling", "Dreading the Mercor interview", now=at(21, 10))
    series = store.feelings_since(THU)
    assert [(f.source, f.label, f.score) for f in series] == [
        ("struggle", "stuck", -1),
        ("evening", "rough", -2),
        ("note", "note", None),
    ]
    assert series[0].said == "I keep wasting the afternoon, can't start"
    assert series[2].said == "Dreading the Mercor interview"
    store.notes.forget(note.id, at(21, 11))  # an undone note leaves the series
    assert [f.source for f in store.feelings_since(THU)] == ["struggle", "evening"]


def _f(day: date, word: str) -> Feeling:
    return Feeling(day, at(21, day=day), "evening", word, EVENING_SCORES[word])


def test_the_summary_counts_and_reads_a_trend() -> None:
    before = [_f(date(2026, 12, d), w) for d, w in ((1, "great"), (2, "good"), (3, "great"))]
    now = [_f(date(2026, 12, d), w) for d, w in ((8, "meh"), (9, "rough"), (10, "rough"))]
    note = Feeling(THU, at(22), "note", "note", None, "Dreading the Mercor interview")
    s = summarize([*before, *now, note], THU, 7)
    assert s.trend == "heavier"
    assert s.words == Counter({"rough": 2, "meh": 1})
    assert summary_line(s, "Last 7 days") == (
        "Last 7 days: evening words meh 1, rough 2; heavier than the stretch before; "
        'feelings he asked you to keep: "Dreading the Mercor interview".'
    )
    assert summarize([*now, *before], date(2026, 12, 3), 7).trend == "unknown"  # no week before
    light = summarize(
        [*now, _f(date(2026, 12, 15), "great"), _f(date(2026, 12, 16), "good")],
        date(2026, 12, 17),
        7,
    )
    assert light.trend == "lighter"
    assert summary_line(summarize([], THU), "Last 7 days") == (
        "Last 7 days: nothing recorded about how he felt."
    )


async def test_the_voice_sees_how_he_has_felt(bot: Dispatcher, store: Store) -> None:
    store.log_evening_word(date(2026, 12, 9), "good", at(21, day=date(2026, 12, 9)))
    store.log_struggle("low", "feeling low", at(8), None)
    snap = build_snapshot(store, at(9), cap_usd=20.0)
    rendered = render_snapshot(snap)
    assert "How he felt, last 7 days: evening words good 1; said he was low once." in rendered
    assert feeling_summary(store, THU, 7).struggles == Counter({"low": 1})


# -- the weekly profile ---------------------------------------------------------------------


def _seed_life(store: Store, bot: Dispatcher) -> None:
    day = at(10, day=date(2026, 12, 8))
    store.notes.add_note("person", "Raj is the broker for the Bhopal plot", now=day, person="Raj")
    store.notes.add_note(
        "fact", "Raj wants the token money by Friday", now=day + timedelta(hours=1), person="raj"
    )
    store.notes.add_note("place", "The plot is near the petrol pump", now=day, place="Kolar road")
    store.notes.add_note("decision", "Parking the bar until March", now=day)
    store.notes.add_note("idea", "A reel on lock-free queues", now=day)
    store.notes.add_note("fact", "The forex licence costs 15 lakh", now=day)
    store.notes.add_note("fact", "Forex licence renewal needs the CA's audit", now=day)
    for n in range(3):
        add(store, f"Shankhanadha task {n}", "shankhanadha")


def test_the_profile_is_built_by_code_from_his_notes_and_days(
    bot: Dispatcher, store: Store
) -> None:
    _seed_life(store, bot)
    profile = refresh_profile(store, at(9))
    text = render_profile(profile)
    assert "Raj (2 notes, last 2026-12-08): Raj wants the token money by Friday" in text
    assert "Kolar road (last 2026-12-08): The plot is near the petrol pump" in text
    assert "His latest decisions: Parking the bar until March" in text
    assert "His latest ideas: A reel on lock-free queues" in text
    assert "licence" in text.split("Words that keep coming up in his notes: ")[1]
    assert "Where his time went lately, busiest first: Shankhanadha platform" in text
    assert "How he felt, last 4 weeks:" in text
    assert profile_text(store) == text  # what the voice reads
    assert Profile.from_json(profile.to_json()) == profile
    assert store.conn.execute("SELECT COUNT(*) FROM spend_ledger").fetchone()[0] == 0


def test_the_profile_is_rebuilt_once_a_week(bot: Dispatcher, store: Store) -> None:
    first = refresh_profile(store, at(9))
    store.notes.add_note("person", "Priya is the CA", now=at(10), person="Priya")
    assert refresh_profile(store, at(11)) == first  # same ISO week: kept
    later = refresh_profile(store, at(9, day=MON))  # a new week: rebuilt
    assert [m.name for m in later.people] == ["Priya"]
    assert [r[0] for r in store.conn.execute("SELECT week FROM profiles ORDER BY week")] == [
        "2026-W50",
        "2026-W51",
    ]


async def test_he_reads_and_corrects_his_profile(bot: Dispatcher, store: Store) -> None:
    _seed_life(store, bot)
    [shown] = await bot.command("profile", "")
    assert "What I know about you" in shown.text and "Raj" in shown.text
    [added] = await bot.command("profile", "I've stopped the bar for good")
    assert added.text.startswith('Added, in your words: "I\'ve stopped the bar for good".')
    assert (
        "Your own lines (these outrank anything below):\n  1. I've stopped the bar for good"
        in added.text
    )
    assert "People you talk about:\n  - Raj (2 notes" in added.text  # to him, not about him
    assert " he " not in added.text and "his " not in added.text.lower()
    voiced = profile_text(store)
    assert voiced is not None
    assert "He told you directly (these outrank anything below):" in voiced
    [dropped] = await bot.command("profile", "drop 1")
    assert dropped.text.startswith('Dropped: "I\'ve stopped the bar for good".')
    assert "Your own lines" not in dropped.text
    [missing] = await bot.command("profile", "drop 4")
    assert missing.text == "There's no line 4 of yours in the profile."


async def test_the_voice_is_grounded_in_his_profile(
    bot: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    _seed_life(store, bot)
    refresh_profile(store, at(9))
    says(bot, ParsedMessage(intent="talk"))
    await bot.handle_text("what do you make of my week?")
    system = voice.last.system
    assert "Who he is: the profile code keeps" in system
    assert "Raj (2 notes" in system
    assert voice.last.tier == "cheap"  # everyday replies stay on the cheap model


# -- the Sunday review ----------------------------------------------------------------------


def _seed_week(store: Store, bot: Dispatcher) -> tuple[int, int]:
    done = add(store, "Send the agency proposal", "agency")
    carried = add(store, "Check the RERA approval", "bhopal-land")
    store.save_plan(
        date(2026, 12, 9),
        "focus",
        {"tasks": [{"item_id": done, "reasons": []}, {"item_id": carried, "reasons": []}]},
        at(8, day=date(2026, 12, 9)),
    )
    item = store.get_item(done)
    assert item is not None
    bot._close(item, at(16, day=date(2026, 12, 9)), 0)
    store.log_evening_word(date(2026, 12, 9), "good", at(21, day=date(2026, 12, 9)))
    store.notes.add_note("decision", "Parking the bar until March", now=at(11))
    add(store, "Renew the passport", "life-admin", due=date(2026, 12, 16))
    return done, carried


def test_the_review_covers_monday_to_sunday() -> None:
    assert review_week(SUN) == WEEK
    assert review_week(MON) == WEEK  # a Monday catch-up covers the week that just ended
    assert review_week(THU) == date(2026, 11, 30)


def test_code_assembles_the_weeks_facts(bot: Dispatcher, store: Store) -> None:
    _seed_week(store, bot)
    facts = week_facts(store, WEEK, at(18, day=SUN))
    assert [i.title for i in facts.done] == ["Send the agency proposal"]
    assert [i.title for i in facts.carried] == ["Check the RERA approval"]
    assert facts.planned_days == 1
    assert facts.feelings is not None and facts.feelings.words == Counter({"good": 1})
    assert facts.notes_by_kind == Counter({"decision": 1})
    assert [i.title for i in facts.coming] == ["Renew the passport"]


async def test_the_sunday_review_goes_out_once_on_the_review_model(
    bot: Dispatcher, store: Store, clock: Clock, outbox: Outbox, voice: FakeVoice
) -> None:
    _seed_week(store, bot)
    mark_sent(store, SUN, "morning")
    pusher = Pusher(bot)
    clock.now = at(17, 59, day=SUN)
    assert await pusher.tick(outbox) == []  # not yet, and no nudge on review Sunday
    clock.now = at(18, day=SUN)
    assert await pusher.tick(outbox) == ["review"]
    said = voice.last
    assert (said.purpose, said.tier, said.model) == ("review", "deep", REVIEW_MODEL)
    assert "Done this week: 1" in said.brief and "Send the agency proposal" in said.brief
    assert "Check the RERA approval" in said.brief  # carried
    assert "How he felt this week: evening words good 1" in said.brief
    assert "Due next week:" in said.brief and "Renew the passport" in said.brief
    assert "Who he is: the profile code keeps" in said.system
    assert outbox.last.text == "What a week. Three things closed."
    row = store.conn.execute("SELECT week, text, model FROM weekly_reviews").fetchone()
    assert (row["week"], row["model"]) == ("2026-12-07", "fake-model")
    clock.now = at(19, day=SUN)
    assert await pusher.tick(outbox) == []
    clock.now = at(9, day=MON)
    mark_sent(store, MON, "morning")
    assert await pusher.tick(outbox) == []  # no second review on Monday


async def test_a_rest_day_sunday_review_is_caught_up_monday_morning(
    bot: Dispatcher, store: Store, clock: Clock, outbox: Outbox
) -> None:
    store.save_rest_days("2026-12", [SUN], at(9))
    mark_sent(store, SUN, "morning")
    mark_sent(store, MON, "morning")
    pusher = Pusher(bot)
    clock.now = at(18, day=SUN)
    assert await pusher.tick(outbox) == []  # a rest day: only the morning note
    clock.now = at(7, 30, day=MON)
    assert await pusher.tick(outbox) == []  # quiet hours hold the catch-up
    clock.now = at(8, day=MON)
    assert await pusher.tick(outbox) == ["review"]
    clock.now = at(12, day=date(2026, 12, 21))  # a week later, nothing left to catch up
    assert await pusher.tick(outbox) in ([], ["nudge"])


async def test_the_review_switch_turns_it_off_and_lets_the_nudge_back(
    bot: Dispatcher, store: Store, clock: Clock, outbox: Outbox
) -> None:
    add(store, "Check the RERA approval", "bhopal-land", due=SUN)
    mark_sent(store, SUN, "morning")
    says(bot, dial("review", "off"))
    await bot.handle_text("skip the sunday review")
    clock.now = at(14, day=SUN)
    assert await Pusher(bot).tick(outbox) == ["nudge"]
    clock.now = at(18, day=SUN)
    assert await Pusher(bot).tick(outbox) == []


def _real_brain(store: Store, clock: Clock) -> tuple[Brain, FakeBetaMessages]:
    messages = FakeBetaMessages(reply="A good week, mostly.")
    client = FakeVoiceClient(FakeBeta(messages))
    budget = Budget(store, 20.0, clock=clock)
    models = {"cheap": "claude-haiku-5-5", "deep": "claude-opus-5-5"}
    voice = ClaudeVoice(client, models, budget)  # type: ignore[arg-type]
    return Brain(store, voice, cap_usd=20.0, review_model=REVIEW_MODEL), messages


async def test_the_review_calls_sonnet_through_the_budget_gate_and_ledger(
    store: Store, clock: Clock
) -> None:
    brain, messages = _real_brain(store, clock)
    said = await brain.review(at(18, day=SUN), ["The week: Mon 7 Dec to Sun 13 Dec."])
    assert said.text == "A good week, mostly."
    [call] = messages.calls
    assert call["model"] == REVIEW_MODEL
    row = store.conn.execute("SELECT model, purpose, cost_usd FROM spend_ledger").fetchone()
    assert (row["model"], row["purpose"]) == (REVIEW_MODEL, "review")
    assert row["cost_usd"] > 0


async def test_past_the_deep_share_the_review_falls_back_to_the_cheap_model(
    store: Store, clock: Clock
) -> None:
    brain, messages = _real_brain(store, clock)
    store.record_spend(
        model="claude-opus-5-5", purpose="coach", month="2026-11", cost_usd=15.99, now=clock.now
    )
    await brain.review(at(18, day=SUN), ["The week."])
    assert messages.calls[0]["model"] == "claude-haiku-5-5"


async def test_with_the_budget_spent_the_plain_review_goes_out(
    store: Store, clock: Clock, outbox: Outbox
) -> None:
    brain, messages = _real_brain(store, clock)
    bot = _dispatcher(store, ScriptedParser(), clock, brain)  # type: ignore[arg-type]
    store.save_rest_days("2026-12", [date(2026, 12, 20)], clock.now)
    _seed_week(store, bot)
    store.record_spend(
        model="claude-haiku-5-5", purpose="talk", month="2026-12", cost_usd=19.999, now=clock.now
    )
    mark_sent(store, SUN, "morning")
    clock.now = at(18, day=SUN)
    assert await Pusher(bot).tick(outbox) == ["review"]
    assert messages.calls == []
    assert outbox.last.text.startswith("Your week, Mon 7 Dec to Sun 13 Dec.")
    assert "Done: 1 (Send the agency proposal)." in outbox.last.text
    row = store.conn.execute("SELECT model FROM weekly_reviews").fetchone()
    assert row["model"] is None


async def test_how_was_my_week_answers_from_code(bot: Dispatcher, store: Store) -> None:
    _seed_week(store, bot)
    says(bot, ParsedMessage(intent="weekly"))
    [reply] = await bot.handle_text("how was my week?")
    assert reply.text.startswith("Your week, Mon 7 Dec to Sun 13 Dec.")
    assert "Carried over: Check the RERA approval." in reply.text
