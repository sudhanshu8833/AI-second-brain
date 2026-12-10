-- 005: multimodal intake. Every shared contact, location pin, photo and forwarded message is
-- logged here as it arrived, with the facts code extracted from it and, for a photo, where the
-- downloaded image is kept. What it became lives elsewhere: its notes in memory_notes and its
-- follow-up in items, both tied to the same message (source_message_id), so one Undo takes all
-- of it back. The log itself is never undone: it is the raw record.
CREATE TABLE intake_log (
  id              INTEGER PRIMARY KEY,
  kind            TEXT NOT NULL CHECK (kind IN ('contact','location','photo','forward')),
  message_id      INTEGER NOT NULL REFERENCES messages(id),
  -- JSON: the facts code extracted, and the model's read for a photo or a forward.
  payload         TEXT NOT NULL,
  -- Photos: the local path of the downloaded image, and Telegram's stable id for the file.
  file_path       TEXT,
  file_unique_id  TEXT,
  -- filed: read and filed. unread: kept without the model's read (no budget, the API failed).
  -- refused: not taken (too large, not an image); detail says why.
  status          TEXT NOT NULL CHECK (status IN ('filed','unread','refused')),
  detail          TEXT,
  created_at      TEXT NOT NULL
);
CREATE INDEX intake_log_message ON intake_log(message_id);
CREATE INDEX intake_log_kind ON intake_log(kind, created_at);
