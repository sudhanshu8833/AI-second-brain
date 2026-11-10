# second-brain

A personal "second brain": an AI-driven task surface that holds the captain's
todos, projects, aspirations and dreams, and - talked to over Telegram - lays
out what is on the table so the captain can pick what to do by mood (energy),
priority and time, instead of carrying the deciding in their head.

It is a smart menu, not an autopilot: nothing changes status without a captain
message or button tap.

Status: MVP (slices 0 and 1 of the design plan): dump, ask, close, mood.

## Layout

```
second_brain/
  core/    pure logic over dataclasses: rank.py (filter, score, slice), load.py (weekly
           assigned vs done), forgotten.py (staleness), markers.py, parse.py (ParsedMessage
           schema and prompt), render.py (reply text and buttons)
  store/   SQLite (WAL, UTC text times): db.py (connect, migrations), repo.py (queries)
  bot/     dispatch.py (ParsedMessage -> change -> reply, no Telegram), claude.py (the only
           Claude call, plus the recorded-fixture parser), handlers.py (python-telegram-bot)
  jobs/    scheduled jobs (none until slice 2)
migrations/  numbered SQL; 001 creates every table in the plan
launchd/     com.sid.second-brain.plist for the Mac
tests/       pytest, with recorded Claude fixtures in tests/fixtures/
```

Claude (`claude-opus-5-5`, effort `low`) is used only to turn a message into a
`ParsedMessage` via structured outputs. Ranking, load and every number shown are code.

## Develop

```
python3.12 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/mypy
```

Tests need no network: `FixtureParser` replays `tests/fixtures/parse_fixtures.jsonl`.
The current fixtures are hand-authored in the recorder's format. To replace them with real
responses, run the bot with `SB_RECORD_FIXTURES=data/parse_fixtures.jsonl` and copy the
lines you want into the fixture file.

## Run on the Mac

1. Create the bot with BotFather and find your chat id.
2. `git clone` to `/Users/sid/second-brain`, create the venv as above (`pip install -e .`).
3. `cp .env.example .env && chmod 600 .env`, then fill in the token, chat id and API key.
4. `mkdir -p data`, then install the launchd job (commands are in the plist header).

`.env`, `data/` and `backups/` are gitignored. Logs go to `data/second-brain.log`.

## Using it

Send `/help` in the chat. In short: type anything to file it (`#project @energy ~2h !p1`
markers are optional), ask "what's on my table" or "30 min, low energy", reply with a
number to start one, then "done". `/projects` lists projects; send it with lines of
`slug | Title | importance | keyword, keyword` to add or update them.

## Not built yet (later slices)

Weekly load (Monday prompt, carryover, Sunday report, daily 08:30 menu), forgotten
nudges in messages, tunables from Telegram, search, edit by text, buckets view, backups,
Goals mirroring, the VPS move, voice notes.
