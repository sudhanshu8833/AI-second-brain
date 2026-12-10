-- 003: the push engine. The bot writes first: the morning note, the evening close and at most
-- one nudge a day. Code decides whether, when and what; these tables are its memory.

-- One row per unasked message actually sent, per local day and kind. The daily cap counts
-- these rows, and UNIQUE(day, kind) keeps a kind from going out twice in a day, across
-- restarts and catch-ups.
CREATE TABLE push_log (
  id            INTEGER PRIMARY KEY,
  day           TEXT NOT NULL,
  kind          TEXT NOT NULL CHECK (kind IN ('morning','evening','nudge')),
  at            TEXT NOT NULL,
  UNIQUE (day, kind)
);

-- Every nudge and what became of it: a tap (start, done, snooze, drop), the item acted on
-- some other way ('acted'), or nothing by the end of its day ('ignored'). Ignored twice in a
-- row, a nudge kind is demoted.
CREATE TABLE nudge_log (
  id            INTEGER PRIMARY KEY,
  day           TEXT NOT NULL,
  at            TEXT NOT NULL,
  kind          TEXT NOT NULL CHECK (kind IN ('follow_up','forgotten','deadline_tomorrow')),
  item_id       INTEGER NOT NULL REFERENCES items(id),
  response      TEXT CHECK (response IN ('start','done','snooze','drop','acted','ignored')),
  responded_at  TEXT,
  snooze_until  TEXT
);
CREATE INDEX nudge_log_day ON nudge_log(day);
CREATE INDEX nudge_log_item ON nudge_log(item_id, day);

-- The one word he gives the day at the evening close. The latest tap of the day wins.
CREATE TABLE evening_words (
  day           TEXT PRIMARY KEY,
  word          TEXT NOT NULL,
  at            TEXT NOT NULL
);
