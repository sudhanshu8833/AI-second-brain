-- 002: the deterministic spine of the alive engine.
-- Four focus areas above projects, daily habits, to-dos pushed in by other projects,
-- the monthly rest-day roll, the day's plan, and the monthly Claude spend ledger.

-- The captain's four life focus areas. 'work' areas share the two-areas-a-day cap;
-- the 'daily' area (Self & lifestyle) runs every day and is never counted against it.
CREATE TABLE areas (
  id            INTEGER PRIMARY KEY,
  slug          TEXT NOT NULL UNIQUE,
  title         TEXT NOT NULL,
  kind          TEXT NOT NULL CHECK (kind IN ('work','daily')),
  position      INTEGER NOT NULL,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

INSERT INTO areas (slug, title, kind, position, created_at, updated_at) VALUES
  ('income', 'Income engines', 'work', 1,
   strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  ('investments', 'Investments', 'work', 2,
   strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  ('self', 'Self & lifestyle', 'daily', 3,
   strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  ('skills', 'Skills', 'work', 4,
   strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));

-- A project belongs to at most one area. The system projects (inbox, life-admin) have none.
ALTER TABLE projects ADD COLUMN area_id INTEGER REFERENCES areas(id);

-- The captain's projects from the focus-areas board. Existing slugs are kept as they are,
-- only given their area if they have none.
CREATE TEMP TABLE seed_projects (
  slug TEXT, title TEXT, area TEXT, importance INTEGER, status TEXT, keywords TEXT
);
INSERT INTO seed_projects VALUES
  ('company', 'Company', 'income', 4, 'active', '["company","office","team"]'),
  ('agency', 'Agency', 'income', 4, 'active', '["agency","lead gen","cold lead","leads"]'),
  ('freelance', 'Fiverr/Upwork', 'income', 3, 'active', '["fiverr","upwork","gig","proposal"]'),
  ('remote-jobs', 'Remote jobs (Mercor, micro1)', 'income', 3, 'active',
   '["mercor","micro1","remote job","interview"]'),
  ('forex-brokerage', 'Forex brokerage', 'income', 3, 'active', '["forex","brokerage","fx"]'),
  ('land-deals', 'Land deals', 'income', 3, 'active', '["land deal"]'),
  ('bhopal-land', 'Bhopal land', 'investments', 3, 'active', '["bhopal","plot","rera","tncp"]'),
  ('stocks', 'Stocks', 'investments', 3, 'active', '["stock","stocks","shares","nifty"]'),
  ('investments-other', 'Other investments', 'investments', 2, 'active', '["investment","invest"]'),
  ('bar', 'Bar (Nasik)', 'investments', 2, 'parked', '["bar","nasik","license"]'),
  ('physique', 'Physique', 'self', 5, 'active',
   '["gym","workout","protein","steps","diet","strength"]'),
  ('style', 'Style', 'self', 3, 'active', '["clothes","dressing","guitar","music","car"]'),
  ('social', 'Social', 'self', 3, 'active', '["date","hinge","bumble","friends"]'),
  ('content', 'Content', 'self', 3, 'active', '["video","reel","post"]'),
  ('dsa', 'DSA', 'skills', 4, 'active', '["dsa","leetcode","algorithm"]'),
  ('hft-cpp', 'HFT/C++', 'skills', 4, 'active', '["c++","hft","latency","lock-free"]'),
  ('ai', 'AI', 'skills', 4, 'active', '["ai","llm","paper"]');

INSERT OR IGNORE INTO projects (slug, title, importance, status, keywords, created_at, updated_at)
SELECT slug, title, importance, status, keywords,
       strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
FROM seed_projects;

UPDATE projects
SET area_id = (SELECT a.id FROM areas a JOIN seed_projects s ON s.area = a.slug
               WHERE s.slug = projects.slug)
WHERE area_id IS NULL AND slug IN (SELECT slug FROM seed_projects);

DROP TABLE seed_projects;

-- Where an item came from when another project pushed it in, and that caller's own id for
-- it, so a retried push files once.
ALTER TABLE items ADD COLUMN origin TEXT;
ALTER TABLE items ADD COLUMN external_key TEXT;
CREATE UNIQUE INDEX items_external ON items(origin, external_key)
  WHERE external_key IS NOT NULL;

-- Daily habits: the Self & lifestyle baseline shown every morning, outside the work cap.
CREATE TABLE habits (
  id            INTEGER PRIMARY KEY,
  slug          TEXT NOT NULL UNIQUE,
  title         TEXT NOT NULL,
  project_id    INTEGER NOT NULL REFERENCES projects(id),
  active        INTEGER NOT NULL DEFAULT 1,
  position      INTEGER NOT NULL DEFAULT 0,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

-- One row per habit per local day it was done.
CREATE TABLE habit_log (
  habit_id      INTEGER NOT NULL REFERENCES habits(id),
  day           TEXT NOT NULL,
  at            TEXT NOT NULL,
  PRIMARY KEY (habit_id, day)
);

INSERT INTO habits (slug, title, project_id, position, created_at, updated_at)
SELECT h.slug, h.title, p.id, h.position,
       strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
FROM (SELECT 'workout' AS slug, 'Workout' AS title, 1 AS position
      UNION ALL SELECT 'protein', 'Hit protein target', 2
      UNION ALL SELECT 'steps', 'Step count', 3) h
JOIN projects p ON p.slug = 'physique';

-- The month's rest days, rolled once per month (local dates). Never shown ahead of time.
CREATE TABLE rest_days (
  day           TEXT PRIMARY KEY,
  month         TEXT NOT NULL,
  rolled_at     TEXT NOT NULL
);
CREATE INDEX rest_days_month ON rest_days(month);

-- The day's plan as last shown, with the reasons, so "why these?" can be answered later.
CREATE TABLE daily_plans (
  day           TEXT PRIMARY KEY,
  mode          TEXT NOT NULL CHECK (mode IN ('rest','gentle','focus')),
  payload       TEXT NOT NULL,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

-- Every Claude call's cost. The month (local, YYYY-MM) is the budget period: it resets on
-- the 1st because a new month has no rows yet.
CREATE TABLE spend_ledger (
  id            INTEGER PRIMARY KEY,
  at            TEXT NOT NULL,
  month         TEXT NOT NULL,
  model         TEXT NOT NULL,
  purpose       TEXT NOT NULL,
  input_tokens  INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  cache_write_tokens INTEGER NOT NULL DEFAULT 0,
  cache_read_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd      REAL NOT NULL,
  estimated     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX spend_ledger_month ON spend_ledger(month);

CREATE TRIGGER spend_ledger_append_only BEFORE UPDATE ON spend_ledger
BEGIN
  SELECT RAISE(ABORT, 'spend_ledger is append-only');
END;
