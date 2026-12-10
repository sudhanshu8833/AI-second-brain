"""The memory layer's foundation: typed notes, FTS5 recall, the note and recall intents, and
the notes block in the brief."""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from second_brain.bot.budget import BudgetExhaustedError
from second_brain.bot.context import NOTES_IN_BRIEF, build_snapshot
from second_brain.bot.dispatch import Dispatcher
from second_brain.core.fallback import fallback_parse
from second_brain.core.notes import NOTE_KINDS, NoteKind, fts_query, search_terms
from second_brain.core.parse import (
    NoteSpec,
    ParsedMessage,
    ParseResult,
    WireNote,
    build_system_prompt,
)
from second_brain.core.render import HELP_TEXT, NOT_YET_TEXT
from second_brain.core.voice import NOTE_BRIEF_CHARS, render_snapshot
from second_brain.store.db import MIGRATIONS_DIR, connect, migrate
from second_brain.store.repo import Store
from tests.conftest import NOW, Clock, FakeVoice, _dispatcher
from tests.wire import wire, wire_note

# -- the store ----------------------------------------------------------------------------


def test_migration_004_creates_the_notes_table_and_its_index(store: Store) -> None:
    names = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master")}
    assert {"memory_notes", "memory_notes_fts", "schema_migrations"} <= names
    versions = [r[0] for r in store.conn.execute("SELECT version FROM schema_migrations")]
    assert versions[:5] == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("kind", NOTE_KINDS)
def test_a_note_of_each_kind_is_stored_and_recalled(store: Store, kind: NoteKind) -> None:
    text = {
        "person": "Raj is the broker for the Bhopal plot",
        "place": "The plot is on Kolar road near the petrol pump",
        "idea": "A reel on lock-free queues",
        "fact": "The forex licence costs 15 lakh",
        "decision": "Parking the bar until March",
        "feeling": "Dreading the Mercor interview",
    }[kind]
    note = store.notes.add_note(
        kind,
        text,
        now=NOW,
        project_slug="bhopal-land",
        person="Raj" if kind == "person" else None,
        place="Kolar road" if kind == "place" else None,
        resurface_on=date(2026, 11, 16) if kind == "idea" else None,
    )
    assert (note.kind, note.text, note.project_slug, note.created_at) == (
        kind,
        text,
        "bhopal-land",
        NOW,
    )
    assert note.source == "chat"
    assert store.notes.get(note.id) == note
    word = {"person": "broker", "place": "kolar", "idea": "reel", "fact": "licence"}.get(
        kind, {"decision": "march", "feeling": "mercor"}.get(kind, "")
    )
    assert [n.id for n in store.notes.recall(word)] == [note.id]
    assert [n.id for n in store.notes.recall("x", kinds=[kind])] == [note.id]
    other = next(k for k in NOTE_KINDS if k != kind)
    assert store.notes.recall(word, kinds=[other]) == []


def test_recall_finds_by_text_person_place_and_project(store: Store) -> None:
    raj = store.notes.add_note("person", "Sharp but slow to reply", now=NOW, person="Raj Malhotra")
    plot = store.notes.add_note(
        "place", "Near the petrol pump", now=NOW, place="Kolar road", project_slug="bhopal-land"
    )
    fee = store.notes.add_note(
        "fact", "The licence costs 15 lakh", now=NOW, project_slug="forex-brokerage"
    )
    assert [n.id for n in store.notes.recall("what do I know about Raj?")] == [raj.id]
    assert [n.id for n in store.notes.recall("kolar")] == [plot.id]
    assert [n.id for n in store.notes.recall("anything on bhopal")] == [plot.id]
    assert [n.id for n in store.notes.recall("forex")] == [fee.id]  # by the project's slug
    assert [n.id for n in store.notes.recall("Forex brokerage")] == [fee.id]  # and its title
    assert [n.id for n in store.notes.recall("15 lakh")] == [fee.id]


def test_recall_stems_and_ranks_the_named_one_first(store: Store) -> None:
    mention = store.notes.add_note("fact", "Raj said the plots go on sale in March", now=NOW)
    about = store.notes.add_note("person", "Broker, slow to reply", now=NOW, person="Raj")
    assert {n.id for n in store.notes.recall("raj plot")} == {mention.id, about.id}
    assert store.notes.recall("raj")[0].id == about.id  # named, not mentioned
    assert [n.id for n in store.notes.recall("plot")] == [mention.id]  # "plots" stems to "plot"


def test_recall_finds_notes_by_their_kind(store: Store) -> None:
    idea = store.notes.add_note(
        "idea", "A reel on lock-free queues", now=NOW, project_slug="content"
    )
    store.notes.add_note("fact", "The reel camera is a Sony", now=NOW)
    assert [n.id for n in store.notes.recall("content ideas")] == [idea.id]
    decided = store.notes.add_note("decision", "Parking the bar until March", now=NOW)
    assert [n.id for n in store.notes.recall("my decisions")] == [decided.id]


def test_recall_misses_cleanly(store: Store) -> None:
    store.notes.add_note("fact", "The forex licence costs 15 lakh", now=NOW)
    assert store.notes.recall("moon landing") == []
    assert store.notes.recall("what do I know about it?") == []  # only stop words: no search
    assert store.notes.recall("") == []


def test_recall_survives_search_syntax_in_the_question(store: Store) -> None:
    note = store.notes.add_note("fact", "Raj owes me 5k", now=NOW)
    for query in ['raj" OR', "raj*", "NEAR(raj", "raj AND", "-raj", "raj:owes", "(raj)"]:
        assert [n.id for n in store.notes.recall(query)] == [note.id], query


def test_recall_narrows_to_a_project(store: Store) -> None:
    store.notes.add_note("fact", "Plot papers are with the lawyer", now=NOW, project_slug="stocks")
    plot = store.notes.add_note(
        "fact", "Plot registry is next month", now=NOW, project_slug="bhopal-land"
    )
    assert [n.id for n in store.notes.recall("plot", project_slug="bhopal-land")] == [plot.id]
    # No words to search: the project alone gives its newest notes.
    assert [n.id for n in store.notes.recall("anything?", project_slug="bhopal-land")] == [plot.id]


def test_a_forgotten_note_is_never_recalled(store: Store) -> None:
    note = store.notes.add_note("fact", "Raj owes me 5k", now=NOW)
    assert store.notes.forget(note.id, NOW)
    assert not store.notes.forget(note.id, NOW)
    assert store.notes.recall("raj") == []
    assert store.notes.get(note.id) is not None  # kept, just out of recall
    assert store.notes.count() == 0


def test_an_unknown_project_keeps_the_note_unfiled(store: Store) -> None:
    note = store.notes.add_note("idea", "  An app\nfor   rent  ", now=NOW, project_slug="nope")
    assert (note.project_slug, note.text) == (None, "An app for rent")


def test_a_note_needs_a_kind_and_words(store: Store) -> None:
    with pytest.raises(ValueError, match="kind"):
        store.notes.add_note("task", "Call Raj", now=NOW)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="text"):
        store.notes.add_note("fact", "   ", now=NOW)
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute(
            "INSERT INTO memory_notes (kind, text, created_at, updated_at)"
            " VALUES ('fact', ' ', 'x', 'x')"
        )


def test_facts_and_source_round_trip(store: Store) -> None:
    note = store.notes.add_note(
        "place",
        "The Bhopal plot",
        now=NOW,
        source="location",
        facts={"lat": 23.18, "lon": 77.41},
    )
    assert (note.source, note.facts) == ("location", {"lat": 23.18, "lon": 77.41})


def test_a_renamed_project_is_found_by_its_new_name(store: Store) -> None:
    note = store.notes.add_note(
        "fact", "Licence is 15 lakh", now=NOW, project_slug="forex-brokerage"
    )
    store.conn.execute("UPDATE projects SET title = 'Coinova FX' WHERE slug = 'forex-brokerage'")
    assert [n.id for n in store.notes.recall("coinova")] == [note.id]


def test_search_terms_keep_names_and_numbers() -> None:
    assert search_terms("What do I know about Raj?") == ["raj"]
    assert search_terms("where was that plot in Bhopal?") == ["plot", "bhopal"]
    assert search_terms("the licence is 15 lakh, 15!") == ["licence", "15", "lakh"]
    assert search_terms("what did I tell you?") == []
    assert fts_query(['ra"j', "plot"]) == '"ra""j" OR "plot"'


# -- migrations arriving out of order ----------------------------------------------------


def _migrations(tmp_path: Path, *names: str) -> Path:
    folder = tmp_path / "migrations"
    folder.mkdir(exist_ok=True)
    for name in names:
        source = MIGRATIONS_DIR / name
        text = source.read_text(encoding="utf-8") if source.exists() else "CREATE TABLE t3 (x);"
        (folder / name).write_text(text, encoding="utf-8")
    return folder


def test_a_lower_migration_that_lands_later_still_runs(tmp_path: Path) -> None:
    conn = connect(tmp_path / "x.sqlite")
    folder = _migrations(tmp_path, "001_initial.sql", "002_alive_spine.sql", "004_memory_notes.sql")
    assert migrate(conn, folder) == 4
    _migrations(tmp_path, "003_parallel_ship.sql")
    assert migrate(conn, folder) == 4
    assert conn.execute("SELECT count(*) FROM t3").fetchone()[0] == 0
    versions = [r[0] for r in conn.execute("SELECT version FROM schema_migrations")]
    assert versions[:4] == [1, 2, 3, 4]


def test_a_database_from_before_tracking_keeps_its_applied_versions(tmp_path: Path) -> None:
    conn = connect(tmp_path / "x.sqlite")
    old = _migrations(tmp_path, "001_initial.sql", "002_alive_spine.sql")
    # As the live bot left it: applied by the old runner, with only PRAGMA user_version.
    for name in ("001_initial.sql", "002_alive_spine.sql"):
        conn.executescript((old / name).read_text(encoding="utf-8"))
    conn.execute("PRAGMA user_version = 2")
    top = max(int(p.name[:3]) for p in MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))
    assert migrate(conn) == top
    versions = [r[0] for r in conn.execute("SELECT version FROM schema_migrations")]
    assert versions[:5] == [1, 2, 3, 4, 5]
    assert conn.execute("PRAGMA user_version").fetchone()[0] == top


# -- the parse contract -------------------------------------------------------------------


def test_wire_note_carries_every_note_field() -> None:
    assert set(WireNote.model_fields) == set(NoteSpec.model_fields)


def test_a_wire_note_becomes_a_spec_with_nones() -> None:
    parsed = wire(intent="note", tasks=[], notes=[wire_note(), wire_note(text="  ")]).to_parsed()
    assert parsed.intent == "note"
    assert parsed.notes == [
        NoteSpec(
            kind="fact", text="the forex licence costs 15 lakh", project_slug="forex-brokerage"
        )
    ]
    idea = wire_note(kind="idea", project_slug="", person=" Raj ", resurface_on="2026-11-16")
    spec = wire(intent="note", tasks=[], notes=[idea]).to_parsed().notes[0]
    assert (spec.project_slug, spec.person, spec.place, spec.resurface_on) == (
        None,
        "Raj",
        None,
        date(2026, 11, 16),
    )


def test_a_note_with_nothing_to_keep_is_talk() -> None:
    assert wire(intent="note", tasks=[], notes=[]).to_parsed().intent == "talk"


def test_notes_belong_to_notes_and_the_query_to_recall() -> None:
    parsed = wire(intent="dump", notes=[wire_note()], query="raj").to_parsed()
    assert (parsed.notes, parsed.query) == ([], None)
    recall = wire(intent="recall", tasks=[], query=" raj ").to_parsed()
    assert (recall.intent, recall.query) == ("recall", "raj")


def test_the_reader_is_told_a_note_from_a_task(store: Store) -> None:
    system = build_system_prompt(store.projects(active_only=True), store.buckets(), store.areas())
    assert "- note: something to know, not to do" in system
    assert "- recall: he asks what he told you before" in system
    assert '"remember to call mom"' in system and "is a\ndump" in system
    assert "search" not in NOT_YET_TEXT


def test_without_claude_plain_notes_and_recalls_are_still_read() -> None:
    assert fallback_parse("remember that the gate code is 4521") == ParsedMessage(
        intent="note", notes=[NoteSpec(kind="fact", text="the gate code is 4521")]
    )
    assert fallback_parse("Note: Raj is back on Monday").notes[0].text == "Raj is back on Monday"
    assert fallback_parse("what do I know about Raj?") == ParsedMessage(
        intent="recall", query="Raj"
    )
    assert fallback_parse("remember to call mom").intent == "dump"  # a thing to do


# -- the bot ------------------------------------------------------------------------------


async def test_a_note_is_kept_with_an_undo(bot: Dispatcher, store: Store) -> None:
    [reply] = await bot.handle_text("remember that the forex licence costs 15 lakh")
    assert reply.text == "Noted: The forex licence costs 15 lakh (fact · forex-brokerage)"
    [[undo]] = reply.buttons
    assert undo.label == "Undo" and undo.data.startswith("undo:")
    assert store.open_items() == []  # a note is never a task
    [note] = store.notes.recall("licence")
    assert note.source_message_id == int(undo.data.split(":")[1])


async def test_several_notes_from_one_message(bot: Dispatcher, store: Store) -> None:
    [reply] = await bot.handle_text(
        "note: Raj is the broker for the Bhopal plot, sharp but slow to reply. "
        "The plot is on Kolar road near the petrol pump"
    )
    assert reply.text.splitlines() == [
        "Noted 2 things:",
        "- Raj is the broker for the Bhopal plot; sharp but slow to reply (person · bhopal-land)",
        "- The Bhopal plot is on Kolar road, near the petrol pump (place · bhopal-land)",
    ]
    assert len(store.notes.recall("bhopal")) == 2


async def test_undo_forgets_the_last_note(bot: Dispatcher, store: Store, clock: Clock) -> None:
    await bot.handle_text("renew the shankhanadha SSL cert before friday, 20 min job")
    clock.advance(minutes=1)
    await bot.handle_text("decided to park the bar until March")
    clock.advance(minutes=1)
    [reply] = await bot.handle_text("undo")
    assert reply.text == "Forgotten: Parking the bar until March"
    assert store.notes.recall("bar") == []
    assert len(store.open_items()) == 1  # the older filing stays
    [reply] = await bot.handle_text("undo")
    assert reply.text.startswith("Undone: #1")


async def test_the_undo_button_forgets_that_notes_message(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    [noted] = await bot.handle_text("idea: a reel on lock-free queues, look at it next week")
    [[undo, _to_task]] = noted.buttons
    clock.advance(minutes=1)
    await bot.handle_text("renew the shankhanadha SSL cert before friday, 20 min job")
    [reply] = await bot.handle_tap(undo.data)
    assert reply.text == "Forgotten: A reel on lock-free queues"
    assert len(store.open_items()) == 1
    [again] = await bot.handle_tap(undo.data)
    assert again.text.startswith("Too late to undo that one")


async def test_recall_without_the_brain_lists_what_code_found(bot: Dispatcher) -> None:
    await bot.handle_text(
        "note: Raj is the broker for the Bhopal plot, sharp but slow to reply. "
        "The plot is on Kolar road near the petrol pump"
    )
    [reply] = await bot.handle_text("what do I know about Raj?")
    assert reply.text.splitlines() == [
        'Your notes on "raj", best match first:',
        "- today: Raj is the broker for the Bhopal plot; sharp but slow to reply "
        "(person · bhopal-land)",
    ]


async def test_recall_also_finds_his_items(bot: Dispatcher, store: Store) -> None:
    await bot.handle_text("book dentist")
    [reply] = await bot.handle_text("what did I say about the dentist?")
    assert reply.text.splitlines() == [
        "On your list:",
        "- #1 Book dentist · life-admin · open",
    ]


async def test_a_recall_miss_says_so(bot: Dispatcher) -> None:
    await bot.handle_text("remember that the forex licence costs 15 lakh")
    [reply] = await bot.handle_text("anything on the moon landing?")
    assert reply.text == (
        'I have nothing on "moon landing" yet. Tell me "remember that ..." and I\'ll keep it.'
    )


async def test_recall_is_answered_by_the_voice_from_code_hits(
    alive: Dispatcher, voice: FakeVoice
) -> None:
    await alive.handle_text("where was that plot?")  # nothing yet
    assert "found nothing, in his notes or on his list" in voice.last.brief
    assert "His notes that match" not in voice.last.brief
    await alive.handle_text(
        "note: Raj is the broker for the Bhopal plot, sharp but slow to reply. "
        "The plot is on Kolar road near the petrol pump"
    )
    heard = len(voice.heard)
    [reply] = await alive.handle_text("where was that plot?")
    assert len(voice.heard) == heard + 1  # one voice call; the search itself is code
    brief = voice.last.brief
    assert voice.last.purpose == "talk"
    assert 'Code searched his notes for "plot" and found 2, best match first' in brief
    assert "  - today: The Bhopal plot is on Kolar road, near the petrol pump" in brief
    assert reply.html is not None
    assert reply.html.startswith("Talk reply.")
    assert "Kolar road" in reply.html  # what was found, folded under the voice
    assert "Recall (he asks what he told you before)" in voice.last.system


async def test_a_spent_budget_still_recalls(store: Store, clock: Clock) -> None:
    class SpentParser:
        async def parse(self, text: str, system: str, user_turn: str) -> ParseResult:
            raise BudgetExhaustedError("spent $20.00 of $20.00 this month")

    bot = _dispatcher(store, SpentParser(), clock)  # type: ignore[arg-type]
    store.save_plan(NOW.date(), "focus", {"tasks": []}, NOW)
    [kept] = await bot.handle_text("remember that the gate code is 4521")
    assert kept.text.startswith("Noted: the gate code is 4521 (fact)")
    [found] = await bot.handle_text("what do I know about the gate code?")
    assert "- today: the gate code is 4521 (fact)" in found.text


async def test_a_feeling_note_on_a_low_day_is_kept_then_eased(
    alive: Dispatcher, store: Store, voice: FakeVoice
) -> None:
    replies = await alive.handle_text(
        "I'm dreading the Mercor interview and can't focus, remember that"
    )
    assert replies[0].text.startswith("Noted: Dreading the Mercor interview")
    assert voice.last.purpose == "coach"
    assert "Code just kept what he said as a note" in voice.last.brief
    assert len(store.notes.recall("mercor")) == 1


# -- the notes block in the brief ---------------------------------------------------------


async def test_talk_sees_the_notes_that_match_his_message(
    alive: Dispatcher, voice: FakeVoice
) -> None:
    await alive.handle_text(
        "note: Raj is the broker for the Bhopal plot, sharp but slow to reply. "
        "The plot is on Kolar road near the petrol pump"
    )
    await alive.handle_text("remember that the forex licence costs 15 lakh")
    await alive.handle_text("should I call Raj today?")
    brief = voice.last.brief
    block = brief[brief.index("His notes that match") : brief.index("Recent conversation")]
    assert "Raj is the broker for the Bhopal plot" in block
    assert "forex" not in block  # only the notes that match the message


async def test_no_notes_block_when_nothing_matches(alive: Dispatcher, voice: FakeVoice) -> None:
    await alive.handle_text("remember that the forex licence costs 15 lakh")
    await alive.handle_text("should I call Raj today?")
    assert "His notes that match" not in voice.last.brief


def test_the_notes_block_stays_small(store: Store) -> None:
    for n in range(NOTES_IN_BRIEF + 4):
        store.notes.add_note("fact", f"Raj detail {n}: " + "long words " * 80, now=NOW)
    snapshot = build_snapshot(store, NOW, cap_usd=20.0, message="tell me about raj")
    assert len(snapshot.notes) == NOTES_IN_BRIEF
    lines = [ln for ln in render_snapshot(snapshot).splitlines() if ln.startswith("  - ")]
    assert len(lines) == NOTES_IN_BRIEF
    assert all(len(ln) <= NOTE_BRIEF_CHARS + 4 for ln in lines)


def test_help_says_how_to_remember_and_recall() -> None:
    assert '"remember that' in HELP_TEXT and '"what do I know about Raj?"' in HELP_TEXT
