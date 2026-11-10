from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from second_brain.config import ConfigError, load_config
from second_brain.store.db import connect, migrate
from second_brain.store.repo import Store
from tests.conftest import NOW

TABLES = {
    "buckets",
    "projects",
    "items",
    "item_weeks",
    "item_events",
    "mood_log",
    "messages",
    "settings",
}


def test_migration_creates_every_table_and_is_idempotent(tmp_path: Path) -> None:
    conn = connect(tmp_path / "x.sqlite")
    assert migrate(conn) == 1
    assert migrate(conn) == 1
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
    assert cfg.model == "claude-opus-5-5"
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        load_config({k: v for k, v in env.items() if k != "ANTHROPIC_API_KEY"})
    with pytest.raises(ConfigError, match="integer"):
        load_config({**env, "TELEGRAM_ALLOWED_CHAT_ID": "me"})
