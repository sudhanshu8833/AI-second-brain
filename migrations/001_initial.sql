-- 001: every table from the design plan, section 1.1.
-- Times are TEXT in UTC, format YYYY-MM-DDTHH:MM:SSZ, so string order is time order.
-- Later slices (weekly load, forgotten nudges, tunables) use these tables without a schema change.

-- Long-horizon containers: aspirations and dreams. Reviewed rarely.
CREATE TABLE buckets (
  id            INTEGER PRIMARY KEY,
  slug          TEXT NOT NULL UNIQUE,
  title         TEXT NOT NULL,
  kind          TEXT NOT NULL CHECK (kind IN ('aspiration','dream')),
  horizon       TEXT,
  conviction    INTEGER CHECK (conviction BETWEEN 1 AND 10),
  status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','parked','dead')),
  notes         TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

-- Short-horizon containers. Load is tracked here, per week.
CREATE TABLE projects (
  id            INTEGER PRIMARY KEY,
  slug          TEXT NOT NULL UNIQUE,
  title         TEXT NOT NULL,
  bucket_id     INTEGER REFERENCES buckets(id),
  importance    INTEGER NOT NULL DEFAULT 3 CHECK (importance BETWEEN 1 AND 5),
  status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','parked','done')),
  weekly_budget_min INTEGER,
  keywords      TEXT,
  is_system     INTEGER NOT NULL DEFAULT 0,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

-- The unit of work. One line on the table.
CREATE TABLE items (
  id            INTEGER PRIMARY KEY,
  title         TEXT NOT NULL,
  project_id    INTEGER NOT NULL REFERENCES projects(id),
  priority      INTEGER NOT NULL DEFAULT 3 CHECK (priority BETWEEN 1 AND 4),
  estimate_min  INTEGER NOT NULL DEFAULT 30 CHECK (estimate_min IN (15,30,60,120,240)),
  energy        TEXT NOT NULL DEFAULT 'light' CHECK (energy IN ('deep','light','admin','social')),
  status        TEXT NOT NULL DEFAULT 'table' CHECK (status IN ('table','doing','done','dropped')),
  soft_deadline TEXT,
  notes         TEXT,
  created_at    TEXT NOT NULL,
  last_touched_at TEXT NOT NULL,
  started_at    TEXT,
  done_at       TEXT,
  source_message_id INTEGER REFERENCES messages(id),
  tag_confidence REAL,
  surfaced_count INTEGER NOT NULL DEFAULT 0,
  updated_at    TEXT NOT NULL
);
CREATE INDEX items_open ON items(status, project_id) WHERE status IN ('table','doing');

-- Which items the captain put on which week. The "assigned" side of load.
CREATE TABLE item_weeks (
  item_id       INTEGER NOT NULL REFERENCES items(id),
  iso_week      TEXT NOT NULL,
  assigned_at   TEXT NOT NULL,
  assigned_by   TEXT NOT NULL CHECK (assigned_by IN ('captain','carryover','deadline')),
  PRIMARY KEY (item_id, iso_week)
);

-- Append-only history. Load, streaks, and "forgotten" all derive from here plus items.
CREATE TABLE item_events (
  id            INTEGER PRIMARY KEY,
  item_id       INTEGER NOT NULL REFERENCES items(id),
  kind          TEXT NOT NULL CHECK (kind IN
                ('created','edited','assigned','started','done','dropped','deferred','touched','surfaced','picked')),
  at            TEXT NOT NULL,
  iso_week      TEXT NOT NULL,
  payload       TEXT
);
CREATE INDEX item_events_week ON item_events(iso_week, kind);

-- The captain's current state. Latest row within 3 hours is "current mood".
CREATE TABLE mood_log (
  id            INTEGER PRIMARY KEY,
  at            TEXT NOT NULL,
  energy        TEXT NOT NULL CHECK (energy IN ('deep','light','admin','social')),
  minutes_available INTEGER,
  raw_text      TEXT
);

-- Every inbound and outbound Telegram message, immutable.
CREATE TABLE messages (
  id            INTEGER PRIMARY KEY,
  telegram_message_id INTEGER,
  direction     TEXT NOT NULL CHECK (direction IN ('in','out')),
  at            TEXT NOT NULL,
  text          TEXT NOT NULL,
  parsed_intent TEXT,
  model_usage   TEXT
);

-- Tunables the captain can change from Telegram without a deploy.
CREATE TABLE settings (
  key           TEXT PRIMARY KEY,
  value         TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

-- The two system projects. They cannot be deleted.
INSERT INTO projects (slug, title, importance, keywords, is_system, created_at, updated_at) VALUES
  ('inbox', 'Inbox: not yet filed', 2, '[]', 1,
   strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  ('life-admin', 'Life admin: chores with no project', 3,
   '["bill","pay","book","renew","dentist","doctor","bank","tax","insurance","rent"]', 1,
   strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));

CREATE TRIGGER projects_system_no_delete BEFORE DELETE ON projects
WHEN OLD.is_system = 1
BEGIN
  SELECT RAISE(ABORT, 'system projects cannot be deleted');
END;

CREATE TRIGGER messages_immutable BEFORE UPDATE ON messages
BEGIN
  SELECT RAISE(ABORT, 'messages are immutable');
END;

CREATE TRIGGER item_events_append_only BEFORE UPDATE ON item_events
BEGIN
  SELECT RAISE(ABORT, 'item_events are append-only');
END;
