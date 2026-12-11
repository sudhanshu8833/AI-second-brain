-- 007: reminders he asks for. "Remind me in 5 hours", "not now, remind me tonight": a one-off
-- reminder at the moment he named, kept here so it survives a restart, and sent by the push
-- tick when it is due. Snoozing a reminder ends it ('snoozed') and starts a new one that points
-- back at it (parent_id), so a chain of "later" keeps what was put off.

CREATE TABLE reminders (
  id                INTEGER PRIMARY KEY,
  -- What to remind him of, in his words ("do 10K steps").
  subject           TEXT NOT NULL CHECK (length(trim(subject)) > 0),
  due_at            TEXT NOT NULL,
  -- pending: waiting for due_at. fired: sent, not answered yet. done: he did it or dismissed
  -- it. cancelled: called off before it fired. snoozed: replaced by a later one (parent_id).
  status            TEXT NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending','fired','done','cancelled','snoozed')),
  created_at        TEXT NOT NULL,
  -- His time words ("in 5 hours"), as he said them.
  said              TEXT,
  source_message_id INTEGER REFERENCES messages(id),
  parent_id         INTEGER REFERENCES reminders(id),
  fired_at          TEXT,
  closed_at         TEXT
);
CREATE INDEX reminders_due ON reminders(due_at) WHERE status = 'pending';
