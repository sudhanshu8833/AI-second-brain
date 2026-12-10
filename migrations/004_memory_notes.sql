-- 004: the memory layer's foundation. Atomic typed notes the captain asked the brain to keep,
-- and a full-text index over them for recall. Code writes and searches them; Claude only reads
-- what he meant and puts what code found into words.

-- One small note per thing he told it to keep: a person, a place, an idea, a fact, a decision
-- or a feeling. Tied to a project (and so an area) when it is about one, and to a person or a
-- place by name (a people table can link these later). Notes are never deleted: Undo marks
-- one forgotten, which takes it out of recall.
CREATE TABLE memory_notes (
  id            INTEGER PRIMARY KEY,
  kind          TEXT NOT NULL
                CHECK (kind IN ('person','place','idea','fact','decision','feeling')),
  text          TEXT NOT NULL CHECK (length(trim(text)) > 0),
  project_id    INTEGER REFERENCES projects(id),
  person        TEXT,
  place         TEXT,
  -- Local date (YYYY-MM-DD) he asked to see it again, if any.
  resurface_on  TEXT,
  -- How it reached the brain: 'chat' for a typed or spoken message; intake kinds later.
  source        TEXT NOT NULL DEFAULT 'chat',
  -- Structured facts code extracted (coordinates, a phone number, a sender), as JSON.
  facts         TEXT,
  source_message_id INTEGER REFERENCES messages(id),
  status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','forgotten')),
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  forgotten_at  TEXT
);
CREATE INDEX memory_notes_project ON memory_notes(project_id) WHERE status = 'active';
CREATE INDEX memory_notes_resurface ON memory_notes(resurface_on)
  WHERE resurface_on IS NOT NULL AND status = 'active';
CREATE INDEX memory_notes_source_message ON memory_notes(source_message_id);

-- Keyword recall. rowid is the note id; only active notes are indexed. The project column
-- holds the project's slug and title, so "forex" finds a note filed under forex-brokerage;
-- the kind column lets "any ideas?" or "my decisions" find notes by their kind.
-- Porter stemming lets "plots" find "plot"; remove_diacritics folds accents.
CREATE VIRTUAL TABLE memory_notes_fts USING fts5(
  text, person, place, project, kind,
  tokenize = 'porter unicode61 remove_diacritics 2'
);

CREATE TRIGGER memory_notes_fts_insert AFTER INSERT ON memory_notes
WHEN NEW.status = 'active'
BEGIN
  INSERT INTO memory_notes_fts (rowid, text, person, place, project, kind)
  VALUES (NEW.id, NEW.text, coalesce(NEW.person, ''), coalesce(NEW.place, ''),
          coalesce((SELECT slug || ' ' || title FROM projects WHERE id = NEW.project_id), ''),
          NEW.kind);
END;

CREATE TRIGGER memory_notes_fts_update AFTER UPDATE ON memory_notes
BEGIN
  DELETE FROM memory_notes_fts WHERE rowid = OLD.id;
  INSERT INTO memory_notes_fts (rowid, text, person, place, project, kind)
  SELECT NEW.id, NEW.text, coalesce(NEW.person, ''), coalesce(NEW.place, ''),
         coalesce((SELECT slug || ' ' || title FROM projects WHERE id = NEW.project_id), ''),
         NEW.kind
  WHERE NEW.status = 'active';
END;

CREATE TRIGGER memory_notes_fts_delete AFTER DELETE ON memory_notes
BEGIN
  DELETE FROM memory_notes_fts WHERE rowid = OLD.id;
END;

-- A renamed project re-indexes its notes, so recall by the new name finds them.
CREATE TRIGGER memory_notes_fts_project AFTER UPDATE OF slug, title ON projects
BEGIN
  DELETE FROM memory_notes_fts
  WHERE rowid IN (SELECT id FROM memory_notes WHERE project_id = NEW.id);
  INSERT INTO memory_notes_fts (rowid, text, person, place, project, kind)
  SELECT n.id, n.text, coalesce(n.person, ''), coalesce(n.place, ''),
         NEW.slug || ' ' || NEW.title, n.kind
  FROM memory_notes n WHERE n.project_id = NEW.id AND n.status = 'active';
END;
