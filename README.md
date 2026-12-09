# second-brain

A personal "second brain": an AI-driven task surface that holds the captain's
todos, projects, aspirations and dreams, and - talked to over Telegram - lays
out what is on the table so the captain can pick what to do by mood (energy),
priority and time, instead of carrying the deciding in their head.

It is a smart menu, not an autopilot: nothing changes status without a captain
message or button tap.

Status: MVP (dump, ask, close, mood) plus phase 1 of the alive engine: the four focus
areas, the day's plan, rest days, to-dos pushed in from other projects, and the monthly
Claude budget. The brain is split in two: a deterministic spine (this code) owns what
exists, load, ranking, the rest-day calendar and money; Claude only reads messages.

## Layout

```
second_brain/
  core/    pure logic over dataclasses: rank.py (filter, score, slice), load.py (weekly
           assigned vs done), forgotten.py (staleness), markers.py, parse.py (ParsedMessage,
           the flat WireMessage sent to Claude, and the prompt), render.py (reply text and
           buttons), morning.py (the day's plan), restdays.py (the monthly roll),
           budget.py (prices and the budget rule), fallback.py (reading without Claude)
  store/   SQLite (WAL, UTC text times): db.py (connect, migrations), repo.py (queries)
  bot/     dispatch.py (ParsedMessage -> change -> reply, no Telegram), claude.py (the only
           Claude call, plus the recorded-fixture parser), budget.py (the monthly gate and
           spend ledger), handlers.py (python-telegram-bot)
  jobs/    scheduled jobs: the rest-day roll just after midnight
  inbound.py  push a to-do in from another project (see below)
migrations/  numbered SQL; 001 creates the MVP tables, 002 the alive-engine spine
launchd/     com.sid.second-brain.plist for the Mac
tests/       pytest, with recorded Claude fixtures in tests/fixtures/
```

Claude (the cheap model, `SB_MODEL_CHEAP`, effort `low`) is used only to turn a message
into a `ParsedMessage` via structured outputs. Ranking, load and every number shown are code.

The schema sent to the API is `WireMessage`: flat, every field required, no nullable or
union fields ("nothing" is `""`, `0` or `[]`), converted to `ParsedMessage` in code. The API
compiles the schema into a grammar and rejects it ("Schema is too complex") when optional
and union fields pile up; `tests/test_parse.py` pins the flat shape so it cannot grow back.

## Develop

```
python3.12 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/mypy
```

Tests need no network: `FixtureParser` replays `tests/fixtures/parse_fixtures.jsonl`.
The fixtures never send the schema, so before changing the parse contract also run the
opt-in live smoke (a fraction of a cent per model):

```
set -a; source ./.env; set +a; SB_LIVE_SMOKE=1 .venv/bin/pytest tests/test_live.py
```

The current fixtures are hand-authored in the recorder's format. To replace them with real
responses, run the bot with `SB_RECORD_FIXTURES=data/parse_fixtures.jsonl` and copy the
lines you want into the fixture file.

## Run on the Mac

1. Create the bot with BotFather and find your chat id.
2. `git clone` to `/Users/sid/second-brain`, create the venv as above (`pip install -e .`).
3. `cp .env.example .env && chmod 600 .env`, then fill in the token, chat id and API key.
4. `mkdir -p data`, then install the launchd job (commands are in the plist header).

`.env`, `data/` and `backups/` are gitignored. Logs go to `data/second-brain.log`.

Configuration is the environment only, and the same `.env` is meant to be copied verbatim
to a server; only the process runner differs (launchd here, systemd there). Besides the
Telegram, API key, `SB_DB_PATH` and `SB_TZ` settings, `.env.example` lists:

- `SB_MONTHLY_BUDGET_USD` (default 20): the hard monthly ceiling on Claude spend. Every
  Claude call is checked against the month's ledger first, with an upper-bound estimate;
  past the cap the bot reads messages without Claude (verbs with numbers, asks, and
  otherwise a dump to the inbox with the markers applied). Deep calls may only use 80% of
  the cap. The month is the local calendar month, so it resets on the 1st.
- `SB_MODEL_CHEAP` (default `claude-haiku-5-5`): the everyday model that files messages.
- `SB_MODEL_DEEP` (default `claude-opus-5-5`): kept for rare deep moments (phase 2).

## Pushing a to-do in from another project

Another process on the same machine (or server) files a to-do with the inbound entrypoint.
It writes to the database at `SB_DB_PATH` directly, with no Claude call, and the to-do
shows up in the day's plan and the table marked `from <source>`:

```
set -a; source /path/to/second-brain/.env; set +a
/path/to/second-brain/.venv/bin/python -m second_brain.inbound \
  "Follow up on the X listing" --source shankhanadha --project company \
  --key listing-42 --priority 2 --due 2026-12-20 --estimate 30 --energy social
# {"item_id": 12, "created": true, "project": "company", "area": "income"}
```

`--source` (required) names the pushing project. `--project` is a project slug (default
`inbox`); its area comes with it. `--key` is the caller's own id for the to-do: the same
source and key files once, so retries are safe (`"created": false` the second time).
Bad input exits 2 with a JSON error on stderr. The captain's "undo" never removes a pushed
to-do. The installed console script `second-brain-todo` is the same command.

## Using it

Send `/help` in the chat. In short: type anything to file it (`#project @energy ~2h !p1`
markers are optional), ask "what's on my table" or "30 min, low energy", reply with a
number to start one, then "done". `/projects` lists projects by area; send it with lines of
`slug | Title | importance | keyword, keyword | area` to add or update them.

Everything sits under four focus areas: Income engines (`income`), Investments
(`investments`), Self & lifestyle (`self`, the daily area) and Skills (`skills`), each with
the captain's projects (migration 002 seeds them). "what's on in skills" scopes an ask to
one area.

The day's plan: the first plain "what's on my table" of the day (or `/today` at any time)
answers with the daily Self & lifestyle habits (tap to mark one done; they never count
against the cap), at most one other Self & lifestyle item, and up to 3 work tasks from at
most 2 of the three work areas, with a short "why". Ask again for the full table. If the
captain's mood is light (tired, meh, fried) it is a slow start: the habits and one task of
30 minutes or less. On a rest day it is rest. The plan and its reasons are stored per day in
`daily_plans`.

Rest days: 3 random days a month (any weekday), rolled just after midnight on the 1st (or
on first use, among the days left, if the bot was down) and stored in `rest_days`. Nothing
shows them ahead of time; the plan reveals one that morning.

## Not built yet

Phase 2 of the alive engine: Claude voicing the day's plan and its tone, mood inference
from check-ins, the gentle-mode coaching copy, the psychologist and specialist coaches
("I'm low, help me"), the proactive morning ping, and asking "why these?", "what's my
state?" and "what have I spent this month?" in chat (the stored plans and the spend ledger
already hold the answers).

Later slices: weekly load (Monday prompt, carryover, Sunday report), forgotten nudges in
messages, tunables from Telegram, search, edit by text, buckets view, backups, Goals
mirroring, the VPS move, voice notes.
