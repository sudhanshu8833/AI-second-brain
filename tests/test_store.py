from __future__ import annotations

import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest

from second_brain.config import ConfigError, load_config
from second_brain.store.db import MIGRATIONS_DIR, connect, migrate
from second_brain.store.repo import Store
from tests.conftest import IST, NOW

# The highest numbered migration: what a fresh database is migrated to.
TOP_MIGRATION = max(int(p.name[:3]) for p in MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))

TABLES = {
    "buckets",
    "projects",
    "items",
    "item_weeks",
    "item_events",
    "mood_log",
    "messages",
    "settings",
    "areas",
    "habits",
    "habit_log",
    "rest_days",
    "daily_plans",
    "spend_ledger",
    "push_log",
    "nudge_log",
    "evening_words",
    "intake_log",
    "feelings",
    "profiles",
    "profile_pins",
    "weekly_reviews",
}


def test_migration_creates_every_table_and_is_idempotent(tmp_path: Path) -> None:
    conn = connect(tmp_path / "x.sqlite")
    assert migrate(conn) == TOP_MIGRATION
    assert migrate(conn) == TOP_MIGRATION
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert names >= TABLES
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_system_projects_are_seeded_and_cannot_be_deleted(store: Store) -> None:
    system = [p.slug for p in store.projects() if p.is_system]
    assert system == ["inbox", "life-admin"]
    with pytest.raises(sqlite3.IntegrityError, match="system projects cannot be deleted"):
        store.conn.execute("DELETE FROM projects WHERE slug = 'inbox'")


def test_messages_and_events_are_append_only(store: Store) -> None:
    msg = store.record_message("in", "hi", NOW)
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        store.conn.execute("UPDATE messages SET text = 'x' WHERE id = ?", (msg,))
    inbox = store.project_by_slug("inbox")
    assert inbox is not None
    item = store.create_item(
        title="t",
        project_id=inbox.id,
        priority=3,
        estimate_min=30,
        energy="light",
        soft_deadline=None,
        tag_confidence=1.0,
        source_message_id=msg,
        now=NOW,
        op=msg,
    )
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.conn.execute("UPDATE item_events SET kind = 'done' WHERE item_id = ?", (item,))


def test_times_are_stored_in_utc(store: Store) -> None:
    store.record_message("in", "hi", NOW)
    at = store.conn.execute("SELECT at FROM messages").fetchone()[0]
    assert at == "2026-11-11T03:44:00Z"


def test_config_reads_the_environment() -> None:
    env = {
        "TELEGRAM_BOT_TOKEN": "t",
        "TELEGRAM_ALLOWED_CHAT_ID": "-42",
        "ANTHROPIC_API_KEY": "k",
        "SB_DB_PATH": "/tmp/x.sqlite",
    }
    cfg = load_config(env)
    assert (cfg.allowed_chat_id, str(cfg.db_path), cfg.tz.key) == (
        -42,
        "/tmp/x.sqlite",
        "Asia/Kolkata",
    )
    assert (cfg.model_cheap, cfg.model_deep, cfg.monthly_budget_usd) == (
        "claude-haiku-5-5",
        "claude-opus-5-5",
        20.0,
    )
    tiered = load_config(
        {
            **env,
            "SB_MODEL_CHEAP": "claude-sonnet-5-5",
            "SB_MODEL_DEEP": "claude-fable-5-1",
            "SB_MONTHLY_BUDGET_USD": "12.5",
        }
    )
    assert (tiered.model_cheap, tiered.model_deep, tiered.monthly_budget_usd) == (
        "claude-sonnet-5-5",
        "claude-fable-5-1",
        12.5,
    )
    with pytest.raises(ConfigError, match="SB_MONTHLY_BUDGET_USD"):
        load_config({**env, "SB_MONTHLY_BUDGET_USD": "twenty"})
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        load_config({k: v for k, v in env.items() if k != "ANTHROPIC_API_KEY"})
    with pytest.raises(ConfigError, match="integer"):
        load_config({**env, "TELEGRAM_ALLOWED_CHAT_ID": "me"})
    assert cfg.captain_name == ""
    assert load_config({**env, "SB_CAPTAIN_NAME": " Sid "}).captain_name == "Sid"


def test_four_focus_areas_hold_the_seeded_projects(store: Store) -> None:
    areas = store.areas()
    assert [(a.slug, a.kind) for a in areas] == [
        ("income", "work"),
        ("investments", "work"),
        ("self", "daily"),
        ("skills", "work"),
    ]
    by_area: dict[str | None, list[str]] = {}
    for p in store.projects():
        by_area.setdefault(p.area_slug, []).append(p.slug)
    assert sorted(by_area["income"]) == [
        "agency",
        "company",
        "forex-brokerage",
        "freelance",
        "land-deals",
        "remote-jobs",
    ]
    assert sorted(by_area["investments"]) == ["bar", "bhopal-land", "investments-other", "stocks"]
    assert sorted(by_area["self"]) == ["content", "physique", "social", "style"]
    assert sorted(by_area["skills"]) == ["ai", "dsa", "hft-cpp"]
    assert sorted(by_area[None]) == ["inbox", "life-admin"]
    bar = store.project_by_slug("bar")
    assert bar is not None and bar.status == "parked"
    assert [h.slug for h in store.habits()] == ["workout", "protein", "steps"]
    assert {h.project_slug for h in store.habits()} == {"physique"}


def test_migration_002_keeps_an_existing_project_and_gives_it_its_area(tmp_path: Path) -> None:
    conn = connect(tmp_path / "x.sqlite")
    migrate(conn, _only_first(tmp_path))
    conn.execute(
        "INSERT INTO projects (slug, title, importance, created_at, updated_at)"
        " VALUES ('dsa', 'My DSA grind', 5, 'x', 'x')"
    )
    assert migrate(conn) == TOP_MIGRATION
    store = Store(conn, IST)
    dsa = store.project_by_slug("dsa")
    assert dsa is not None and (dsa.title, dsa.importance, dsa.area_slug) == (
        "My DSA grind",
        5,
        "skills",
    )


def _only_first(tmp_path: Path) -> Path:
    first = tmp_path / "migrations"
    first.mkdir()
    (first / "001_initial.sql").write_text(
        (MIGRATIONS_DIR / "001_initial.sql").read_text(encoding="utf-8"), encoding="utf-8"
    )
    return first


def test_upsert_project_sets_the_area(store: Store) -> None:
    assert store.upsert_project("chess", "Chess", 2, [], NOW, "skills")
    chess = store.project_by_slug("chess")
    assert chess is not None and chess.area_slug == "skills"
    store.upsert_project("chess", "Chess club", 2, [], NOW)
    chess = store.project_by_slug("chess")
    assert chess is not None and (chess.title, chess.area_slug) == ("Chess club", "skills")
    with pytest.raises(KeyError):
        store.upsert_project("x", "X", 2, [], NOW, "nope")


def test_rest_days_roll_once_per_month(store: Store) -> None:
    first = store.ensure_rest_days(date(2026, 12, 1), random.Random(1), NOW)
    assert len(first) == 3 and len(set(first)) == 3
    assert all(d.month == 12 for d in first)
    again = store.ensure_rest_days(date(2026, 12, 15), random.Random(99), NOW)
    assert again == first
    assert store.is_rest_day(first[0]) and not store.is_rest_day(date(2027, 1, 1))


def test_spend_ledger_sums_by_month_and_is_append_only(store: Store) -> None:
    store.record_spend(model="m", purpose="parse", month="2026-12", cost_usd=0.5, now=NOW)
    store.record_spend(model="m", purpose="parse", month="2026-12", cost_usd=0.25, now=NOW)
    store.record_spend(model="m", purpose="parse", month="2027-01", cost_usd=1.0, now=NOW)
    assert store.month_spend("2026-12") == 0.75
    assert store.month_spend("2027-01") == 1.0
    assert store.month_spend("2027-02") == 0.0
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.conn.execute("UPDATE spend_ledger SET cost_usd = 0")


def test_habits_log_once_a_day(store: Store) -> None:
    [workout, *_] = store.habits()
    assert store.log_habit(workout.id, date(2026, 11, 11), NOW)
    assert not store.log_habit(workout.id, date(2026, 11, 11), NOW)
    assert store.habits_done(date(2026, 11, 11)) == {workout.id}
    assert store.habits_done(date(2026, 11, 12)) == set()


def _item(store: Store, title: str, op: int, undoable: bool = True) -> int:
    inbox = store.project_by_slug("inbox")
    assert inbox is not None
    return store.create_item(
        title=title,
        project_id=inbox.id,
        priority=3,
        estimate_min=30,
        energy="light",
        soft_deadline=None,
        tag_confidence=1.0,
        source_message_id=None,
        now=NOW,
        op=op,
        undoable=undoable,
    )


def test_recent_messages_read_as_a_conversation(store: Store) -> None:
    first = store.record_message("in", "hi", NOW - timedelta(hours=7), None)
    store.record_message("in", "book dentist", NOW - timedelta(minutes=3), None)
    store.record_message("out", "Filed #1", NOW - timedelta(minutes=3), None)
    last = store.record_message("in", "what does it mean?", NOW, None)
    recent = store.recent_messages(NOW - timedelta(hours=6), 5, before_id=last)
    assert [(m.direction, m.text) for m in recent] == [("in", "book dentist"), ("out", "Filed #1")]
    assert first not in [m.id for m in store.recent_messages(NOW - timedelta(hours=6), 9)]


def test_recent_filings_are_the_captains_newest_first(store: Store) -> None:
    _item(store, "a", op=10)
    _item(store, "b", op=11)
    _item(store, "c", op=11)
    _item(store, "pushed in", op=12, undoable=False)  # another project's push is not his
    filings = store.recent_filings(NOW - timedelta(hours=1))
    assert [(op, [i.title for i in items]) for op, items in filings] == [
        (11, ["b", "c"]),
        (10, ["a"]),
    ]


def test_done_between_and_habit_days(store: Store) -> None:
    item = _item(store, "a", op=1)
    store.mutate_item(item, {"status": "done", "done_at": "2026-11-11T03:00:00Z"}, "done", NOW, 1)
    start = NOW.replace(hour=0, minute=0)
    assert [i.id for i in store.done_between(start, NOW)] == [item]
    assert store.done_between(start - timedelta(days=1), start) == []
    store.log_habit(1, NOW.date(), NOW)
    store.log_habit(1, NOW.date() - timedelta(days=1), NOW)
    assert store.habit_days(NOW.date() - timedelta(days=1)) == {
        1: {NOW.date(), NOW.date() - timedelta(days=1)}
    }


def test_spend_by_purpose_and_when_the_plan_was_shown(store: Store) -> None:
    for purpose, usd in [("parse", 0.001), ("parse", 0.002), ("coach", 0.02)]:
        store.record_spend(model="m", purpose=purpose, month="2026-11", cost_usd=usd, now=NOW)
    lines = store.month_spend_by_purpose("2026-11")
    assert [(x.purpose, x.calls, round(x.usd, 3)) for x in lines] == [
        ("coach", 1, 0.02),
        ("parse", 2, 0.003),
    ]
    store.save_plan(NOW.date(), "focus", {"tasks": []}, NOW)
    plan = store.plan_for(NOW.date())
    assert plan is not None and plan["shown_at"] == "2026-11-11T03:44:00Z"
