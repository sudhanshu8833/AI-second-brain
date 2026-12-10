-- 006: knowing him. A profile code keeps of who he is, his feelings over time, the Sunday
-- review, and the dials he turns from the chat (those live in the 001 `settings` table, keys
-- 'push.*', read by the push engine on every tick). Code builds all of it; Claude only words
-- the review and reads the profile.

-- The push log learns a fourth kind: the Sunday review. SQLite cannot change a CHECK in
-- place, so the table is rebuilt with its rows.
CREATE TABLE push_log_006 (
  id            INTEGER PRIMARY KEY,
  day           TEXT NOT NULL,
  kind          TEXT NOT NULL CHECK (kind IN ('morning','evening','nudge','review')),
  at            TEXT NOT NULL,
  UNIQUE (day, kind)
);
INSERT INTO push_log_006 (id, day, kind, at) SELECT id, day, kind, at FROM push_log;
DROP TABLE push_log;
ALTER TABLE push_log_006 RENAME TO push_log;

-- Moments he said he was struggling (low, stuck, overwhelmed), read from his messages. The
-- feelings series is these, his evening words (evening_words) and his feeling notes
-- (memory_notes), read together; nothing is copied, so an undone note leaves the series too.
CREATE TABLE feelings (
  id            INTEGER PRIMARY KEY,
  -- Local date (YYYY-MM-DD) it was said on.
  day           TEXT NOT NULL,
  at            TEXT NOT NULL,
  source        TEXT NOT NULL CHECK (source IN ('struggle')),
  label         TEXT NOT NULL,
  -- -2 (heavy) .. 2 (bright); how code scores the label, for the trend.
  score         INTEGER CHECK (score BETWEEN -2 AND 2),
  -- What he said, shortened.
  said          TEXT,
  source_message_id INTEGER REFERENCES messages(id)
);
CREATE INDEX feelings_day ON feelings(day);

-- The profile: who he is, as code reads it from his notes, projects and days. Rebuilt once a
-- week (and when he corrects it); one row per ISO week, the latest is the one in use.
CREATE TABLE profiles (
  week          TEXT PRIMARY KEY,
  built_at      TEXT NOT NULL,
  -- The structured profile, as JSON, and the compact text the voice reads.
  body          TEXT NOT NULL,
  text          TEXT NOT NULL
);

-- What he told the profile directly ("/profile I've stopped the bar for now"). Shown in the
-- profile as his own words, above anything code inferred. Dropped lines stay, marked.
CREATE TABLE profile_pins (
  id            INTEGER PRIMARY KEY,
  text          TEXT NOT NULL CHECK (length(trim(text)) > 0),
  status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','dropped')),
  created_at    TEXT NOT NULL,
  dropped_at    TEXT
);

-- One Sunday review per week reviewed (`week` is that week's Monday, local). Its presence is
-- what makes the review go out once a week, even across a Monday catch-up.
CREATE TABLE weekly_reviews (
  week          TEXT PRIMARY KEY,
  sent_at       TEXT NOT NULL,
  -- The facts code assembled (the brief's context) and what was sent.
  facts         TEXT NOT NULL,
  text          TEXT NOT NULL,
  -- The model that worded it; NULL when the plain text went out.
  model         TEXT
);
