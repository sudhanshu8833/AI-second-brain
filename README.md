# second-brain

A personal "second brain": an AI-driven task surface that holds the captain's
todos, projects, aspirations and dreams, and - talked to over Telegram - lays
out what is on the table so the captain can pick what to do by mood (energy),
priority and time, instead of carrying the deciding in their head.

It is a smart menu, not an autopilot: nothing changes status without a captain
message or button tap.

Status: MVP (dump, ask, close, mood), phase 1 of the alive engine (the four focus areas,
the day's plan, rest days, to-dos pushed in from other projects, the monthly Claude budget)
and phase 2, the brain: it tells a task from talk before filing anything, answers in chat
from a compact context, voices the morning, and eases him in on a low day with a coach.
The push engine makes it write first: a morning note, an evening close and at most one nudge
a day, decided by code under a hard daily cap and quiet hours.
It also remembers: "remember that ..." keeps a typed note (person, place, idea, fact,
decision, feeling), and "what do I know about Raj?" finds it again (see Memory notes).
And it takes things as life sends them: a shared contact, a location pin, a photo, a forwarded
message or a quick "idea: ..." each becomes the right notes and any follow-up (see Intake).
And it gets to know him: a weekly profile code keeps from his notes and days, his feelings
over time, a Sunday review of his week, and dials he turns from the chat (see Knowing him).

The brain is split in two. The deterministic spine (code) owns what exists, the load and
selection, ranking, the rest-day calendar and money. Claude owns understanding, voice, mood
and coaching: it reads each message, and it puts into words what code already decided. It
never picks the plan, the rest days or anything about money.

## Layout

```
second_brain/
  core/    pure logic over dataclasses: rank.py (filter, score, slice), load.py (weekly
           assigned vs done), forgotten.py (staleness), markers.py, parse.py (ParsedMessage,
           the flat WireMessage sent to Claude, and the prompt), render.py (reply text and
           buttons), morning.py (the day's plan), restdays.py (the monthly roll),
           budget.py (prices and the budget rule), fallback.py (reading without Claude),
           notes.py (memory notes: kinds, search terms, how a note reads),
           intake.py (what a contact, pin, photo, forward or quick idea becomes, and the
           photo and forward read schemas), voice.py (the brain's persona, ground rules and
           briefs, and the context block it reads), coaches.py (the easing coach; area
           coaches plug in here), push.py (the push policy: daily cap, quiet hours,
           catch-up; and the nudge planner),
           dials.py (the push dials he turns from the chat), feelings.py (his feelings
           series and its summary), profile.py (the weekly profile), review.py (the
           Sunday review's facts)
  store/   SQLite (WAL, UTC text times): db.py (connect, migrations), repo.py (queries),
           notes.py (memory notes: add_note, recall over FTS5, Undo)
  bot/     dispatch.py (ParsedMessage -> change -> reply, no Telegram), claude.py (the only
           Claude calls: ClaudeParser reads, ClaudeVoice speaks, ClaudeReader reads a photo or
           a forward; plus the recorded-fixture parser), intake.py (contacts, pins, photos and
           forwards -> notes and follow-ups -> reply, no Telegram), brain.py (context -> voice, with the plain fallbacks), context.py (the
           compact snapshot the voice reads), budget.py (the monthly gate and spend ledger),
           transcribe.py (voice notes to text, locally: ffmpeg + whisper.cpp),
           push.py (the push engine at run time: policy -> compose -> send),
           knowing.py (reads the store for the profile, feelings and the week's facts),
           handlers.py (python-telegram-bot)
  jobs/    scheduled jobs: the rest-day roll just after midnight, the push tick every minute
  inbound.py  push a to-do in from another project (see below)
migrations/  numbered SQL; 001 creates the MVP tables, 002 the alive-engine spine, 003 the
             push engine (push_log, nudge_log, evening_words), 004 the memory notes and their
             FTS5 index, 005 the intake log, 006 knowing him (feelings, profiles,
             profile_pins, weekly_reviews, and the review kind in push_log), 007 the
             reminders he asks for. Applied versions
             are kept in schema_migrations, so a lower number merged later still runs.
launchd/     com.sid.second-brain.plist for the Mac
tests/       pytest, with recorded Claude fixtures in tests/fixtures/
```

Claude is called in two ways, both through the budget gate. Reading: the cheap model
(`SB_MODEL_CHEAP`, effort `low`) turns every message into a `ParsedMessage` via structured
outputs: one or more tasks to file, a command, or talk (never filed), plus his mood and
whether he is struggling. It sees the last few messages, so "what does it mean?" is a
question and not a task. Speaking: `ClaudeVoice` puts what code decided into words, from a
compact snapshot (today's plan and its reasons, progress, open counts, the few items next in
line, overdue items, habit streaks, the month's spend and the last few messages, never the
whole history). Mornings, table replies and talk use the cheap model; only the easing coach
(Opus) and the Sunday review (Sonnet) use a deep one. Ranking, load and every number shown are
code.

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

Tests need no network: `FixtureParser` replays `tests/fixtures/parse_fixtures.jsonl` and
a fake voice stands in for Claude's. The fixtures never send the schema and the fake never
proves a real voice speaks, so before changing the parse contract or the voice also run the
opt-in live smoke (a few cents):

```
set -a; source ./.env; set +a; SB_LIVE_SMOKE=1 .venv/bin/pytest tests/test_live.py
```

The current fixtures are hand-authored in the recorder's format. To replace them with real
responses, run the bot with `SB_RECORD_FIXTURES=data/parse_fixtures.jsonl` and copy the
lines you want into the fixture file.

## Run on the Mac, always on

The bot writes first at set times, so it has to be awake then. It stays on the Mac: launchd
keeps the process alive and `caffeinate` keeps the Mac from sleeping while it runs.

1. Create the bot with BotFather and find your chat id.
2. `git clone` to `/Users/sid/second-brain`, create the venv as above (`pip install -e .`).
3. `cp .env.example .env && chmod 600 .env`, then fill in the token, chat id and API key.
4. `mkdir -p data`, then install the launchd job (commands are in the plist header).
5. Optional, for voice notes: install whisper.cpp and a model (next section).

`.env`, `data/` and `backups/` are gitignored. Logs go to `data/second-brain.log`.

`launchd/com.sid.second-brain.plist` is a LaunchDaemon that runs as `sid`: it starts at boot,
keeps running after logout, and is restarted by launchd if it exits (`KeepAlive`). It runs the
bot under `caffeinate -i -s`, which holds two power assertions for exactly as long as the bot
runs: no idle sleep, and no system sleep while on mains power. `pmset -g assertions` shows
them. What it cannot beat, and the backstops:

- Closing the lid sleeps a MacBook anyway (unless an external display is attached), and on
  battery only idle sleep is held off. A missed morning note goes out on the first tick after
  the Mac wakes, until noon.
- To wake the Mac for the morning even from sleep, schedule a daily wake a few minutes early:
  `sudo pmset repeat wakeorpoweron MTWRFSU 06:55:00` (`pmset -g sched` shows it,
  `sudo pmset repeat cancel` removes it).
- After a reboot with FileVault on, nothing runs until the disk is unlocked at the login
  screen.

Only one process may poll the bot token. Stop any copy started by hand before installing the
daemon (and `launchctl bootout` the daemon before running one by hand).

The production server (SUDH-prod) runs it in Docker instead, with ffmpeg and whisper.cpp
baked into the image: `Dockerfile`, `deploy/compose.sudh-prod.yml`, and the runbook in
`DEPLOY.md`.

On another server without Docker the code and `.env` are the same; only the runner differs.
A systemd unit (`/etc/systemd/system/second-brain.service`) does what the plist does, minus
`caffeinate`:

```
[Service]
User=sid
WorkingDirectory=/home/sid/second-brain
EnvironmentFile=/home/sid/second-brain/.env
ExecStart=/home/sid/second-brain/.venv/bin/python -m second_brain
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
```

Configuration is the environment only, and the same `.env` is meant to be copied verbatim
to a server; only the process runner differs (launchd here, systemd there). Besides the
Telegram, API key, `SB_DB_PATH` and `SB_TZ` settings, `.env.example` lists:

- `SB_MONTHLY_BUDGET_USD` (default 20): the hard monthly ceiling on Claude spend. Every
  Claude call is checked against the month's ledger first, with an upper-bound estimate;
  past the cap the bot reads messages without Claude (verbs with numbers, asks, and
  otherwise a dump to the inbox with the markers applied). Deep calls may only use 80% of
  the cap. The month is the local calendar month, so it resets on the 1st.
- `SB_MODEL_CHEAP` (default `claude-haiku-5-5`): the everyday model. It reads every
  message and voices mornings, table replies and talk.
- `SB_MODEL_DEEP` (default `claude-opus-5-5`): the rare deep moments, today the easing
  coach. When the deep share of the cap is used up the coach speaks with the cheap model.
- `SB_MODEL_REVIEW` (default `claude-sonnet-5-5`): the Sunday review, the one weekly deep
  moment. It counts against the same 80% deep share and falls back to the cheap model past
  it.
- `SB_CAPTAIN_NAME` (default empty): what the brain calls him. Empty means his Telegram
  first name.
- `SB_PUSH_ENABLED` (default 1): the push engine. 0 means nothing is ever sent unasked.
- `SB_MORNING_AT` (default 07:00, before 12:00), `SB_NUDGE_AT` (13:00) and `SB_EVENING_AT`
  (21:00): local times of the morning note, the start of the nudge window and the evening
  close (which also ends the nudge window). `SB_REVIEW_AT` (18:00): the Sunday review.
- `SB_QUIET_HOURS` (default 22:00-08:00): no nudge in this window. The two fixed digests
  keep the times set above, inside it or not.
- `SB_PUSH_DAILY_CAP` (default 3): the most unasked messages in a local calendar day.
- `SB_MODEL_VISION` (default: `SB_MODEL_CHEAP`): the model that reads photos.
- `SB_PHOTO_DIR` (default: a `photos` folder beside `SB_DB_PATH`): where photos are kept.
- `SB_PHOTO_MAX_MB` (default 5, at most 5, the API's limit for one image): the largest photo
  it takes; a bigger one is refused with a short reply before it is downloaded.

The push times, quiet hours, the cap and the nudge and review switches are defaults: what he
sets from the chat is stored in the database and wins (see Knowing him).

## Voice notes (local transcription)

Send a voice note in the chat and the bot transcribes it on the machine it runs on and
handles the words exactly as if you had typed them (it replies `Heard: ...` first, so a
mishearing is visible). Replies stay text. Transcription uses whisper.cpp with ffmpeg
to decode Telegram's OGG/Opus audio: no cloud service, no API key, no per-minute cost, and
no Claude tokens (the transcript costs what the same typed message would).

macOS:

```
brew install whisper-cpp ffmpeg          # provides the whisper-cli binary
mkdir -p ~/whisper-models
curl -L -o ~/whisper-models/ggml-base.en.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin
```

Linux or a server: install `ffmpeg` from the package manager, build whisper.cpp
(`git clone https://github.com/ggml-org/whisper.cpp`, then `cmake -B build && cmake --build
build -j --config Release`, which produces `build/bin/whisper-cli`), and download the same
model with `models/download-ggml-model.sh base.en` or the `curl` line above.

Then set, in `.env` (same names on the Mac and the server; only the paths differ):

```
SB_WHISPER_BIN=whisper-cli                      # a name on PATH, or an absolute path
SB_WHISPER_MODEL=/Users/sid/whisper-models/ggml-base.en.bin
```

launchd and systemd start the bot with a minimal `PATH`, so use absolute paths there
(`which whisper-cli`, and make sure `ffmpeg` is on the service's `PATH`).
`base.en` (about 150 MB) is fast and good enough for dictated tasks; `small.en` is slower
and more accurate. Both are English-only models. Voice notes longer than
`SB_VOICE_MAX_SECONDS` (default 180) are refused with a friendly reply. With the two
variables empty, or the binary or model missing, a voice note gets a short "voice isn't set
up yet" reply and everything else keeps working. The bot reads `.env` only at start, so
restart it after editing `.env`; installing the binary or model needs no restart.

What it costs, measured live: reading a message about $0.0001, a voiced morning or reply
about $0.0003 to $0.001 on Haiku, a coach turn about $0.012 to $0.022 on Opus. A heavy month
(30 messages and a morning every day, a few low days) stays around $1 to $2, far inside the
cap. Setting `SB_MODEL_CHEAP=claude-sonnet-5-5` gives a richer everyday voice at roughly 20
times the per-call cost, still well inside it.

When the voice cannot speak (the cap is reached, or the API fails) every reply falls back to
the plain text: the plan as a list, the filing receipts, the Phase 1 lines. When the cap is
reached before a message is even read, the bot behaves exactly as Phase 1 did without
Claude, and says so.

## The bot writes first

Code decides whether, when and what to send unasked (`core/push.py`); Claude only words the
one message code chose, through the same budget gate and ledger as every other call, and the
plain text goes out when it cannot speak. A tick every minute asks the policy what is due, so
a restart never sends anything twice and a machine that slept catches up.

- Morning note at `SB_MORNING_AT`: the day's plan, voiced, exactly as "what's on my table"
  gives it (reply with a number to start one). On a rest day, the rest note. Missed (the Mac
  was asleep or off), it goes out once when the bot next runs, until local noon. Not sent if
  he already asked for the day's plan.
- Evening close at `SB_EVENING_AT` (or up to two hours later if missed): a short wrap of the
  day, the habits still open as buttons, and "how was today, in a word?" with four word
  buttons (great, good, meh, rough). The word is stored per day and answered with one line.
- At most one nudge a day, between `SB_NUDGE_AT` and the evening close, outside quiet hours,
  and not while he was active in the chat in the last hour. The planner picks one open item:
  due today or overdue (a follow-up), due tomorrow, or important and forgotten (stale for its
  priority and untouched for a week). Never the same item twice in a week. Buttons: Start,
  Done, Snooze 3 days, Drop. Every nudge and its answer is logged in `nudge_log`; one never
  answered by the end of its day counts as ignored (or "acted" if he touched the item some
  other way), and a kind ignored twice in a row is demoted, so it only goes out when nothing
  else qualifies.
- The Sunday review at `SB_REVIEW_AT` on Sundays (see Knowing him). No nudge on review
  Sunday. On a rest-day Sunday, or if the machine slept through it, it is caught up on Monday
  morning, outside quiet hours, until noon; it goes out once per week.
- Hard limits, in code: `SB_PUSH_DAILY_CAP` unasked messages a day (default 3), no nudge in
  quiet hours, and on a rest day only the rest note.

Why this shape: batching notifications into a few fixed times a day improved attention and
well-being where an hourly trickle did not (Fitz et al. 2019), and Duolingo's reminders work as
one conditional message a day with templates demoted when ignored. The three a day cost about
$0.002 together on Haiku, well under $0.10 a month.

## Remind me later

"Remind me at 6 to call mom", or, answering anything it brought up (a nudge, a habit, a
reminder), "not now, remind me in 5 hours". The one cheap parse every message already gets
names the intent (`remind`, `unremind`), what to remind him of, and his time words; from there
code owns it, with no further model call. `core/remind.py` reads the time in `SB_TZ`: delays
("in 30 mins", "in an hour and a half", "2 days later"), clock times ("at 6pm", "18:30", a bare
"at 6" is the first 6 still ahead), parts of the day (morning 09:00, evening 18:00, tonight
21:00) and days ("tomorrow morning", "monday", "next friday at 4pm"). Words it cannot pin down
("later", "in a bit", a time today already past) are never guessed: it asks when, and a bare
time sent back ("6pm") is read in code without a model call.

The reminder is kept in `reminders` (migration 007), so a restart loses nothing, and a reminder
tick every minute sends it at its time, in code's words: "Earlier you asked me to remind you:
do 10K steps", with Done and "again in 1 hour / 3 hours / tomorrow morning" buttons. It is his
own request, so it goes out in quiet hours, on a rest day, past the daily cap and with
`SB_PUSH_ENABLED=0`, and it does not count toward the cap. One missed while the machine slept
goes out on the next tick, saying it is late. "Remind me again in an hour" on a reminder snoozes
it (the new one points back at it, keeping what was put off), "done" right after it marks it
done, "cancel that" calls one off, and /reminders lists what is coming.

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

Send `/help` in the chat. In short: send a task to file it (several at once, one per line;
`#project @energy ~2h !p1` markers are optional), ask "what's on my table" or "30 min, low
energy", reply with a number to start one, then "done". Filed something that was not a task?
"that's not a task" takes back what you just filed (with an Undo); a filing older than half
an hour goes back only by name ("#41 isn't a task"), so a stray remark never empties the
list. "41 is deep, P1" edits an item. Talk to it: "why these?", "what's my state?", "what
have I spent this month?", or how you feel. `/projects` lists projects by area; send it with
lines of `slug | Title | importance | keyword, keyword | area` to add or update them.

Talk is answered, never filed: "dump a few tasks" gets an invitation, "what does it mean?"
an explanation, and a correction is taken back. A low, stuck or overwhelmed message ("I'm
feeling low, help me", "I'm wasting time") starts the day slowly: code sets a light mood, so
the day's plan is the slow start (the daily habits and one small win), and the easing coach
speaks: it acknowledges, slows things down, offers one small step and asks one gentle
question, and keeps the conversation for a while. Asking for the table hands back to the
everyday voice.

Everything sits under four focus areas: Income engines (`income`), Investments
(`investments`), Self & lifestyle (`self`, the daily area) and Skills (`skills`), each with
the captain's projects (migration 002 seeds them). "what's on in skills" scopes an ask to
one area.

The day's plan: the first "what's on my table" of the day (or `/today` at any time) answers
with the daily Self & lifestyle habits (tap to mark one done; they never count against the
cap), at most one other Self & lifestyle item, and up to 3 work tasks from at most 2 of the
three work areas, with a short "why". The brain speaks it as a short morning note, with the
plain list folded underneath. Ask again for the full table, led by a line or two. The mood
shapes the day, stated or implied ("slept 4 hours, what's on?" reads as light): a full day,
a light one (a slow start: the habits and one task of 30 minutes or less), or, when he is
struggling, the slow start with the coach. On a rest day it is rest. The plan and its
reasons are stored per day in `daily_plans`.

Rest days: 3 random days a month (any weekday), rolled just after midnight on the 1st (or
on first use, among the days left, if the bot was down) and stored in `rest_days`. Nothing
shows them ahead of time; the plan reveals one that morning.

## Memory notes

A message he asks it to keep ("remember that the forex licence costs 15 lakh", "note: Raj is
the broker for the Bhopal plot") is read as `note`: the same single parse call writes one
atomic, typed note per thing (person, place, idea, fact, decision or feeling), tied to a
project and, by name, to a person or place, with an optional date to see it again. Code stores
it in `memory_notes`; the receipt carries an Undo, and "undo" within 10 minutes forgets it.
A thing to do ("remember to call mom") is still a task.

Asking ("what do I know about Raj?", "where was that plot?") is read as `recall`. Code searches
the notes with SQLite FTS5 (porter stemming, BM25, the person, place and project weighing more
than the text) and his item titles, with no model call; the voice answers from the hits, which
are folded under the reply. Past the budget it still works, as a plain list. Every other reply
also sees the handful of notes that match his message, in a small block of its context.

Other code adds notes through `store.notes.add_note(kind, text, now=..., project_slug=...,
person=..., place=..., resurface_on=..., source=..., facts=...)` and finds them with
`store.notes.recall(query, kinds=..., project_slug=..., limit=...)`; see
`second_brain/store/notes.py`.

## Intake: contacts, pins, photos, forwards and ideas

Share it the way it arrives; each becomes atomic typed notes (through `add_note`, so recall
finds them) and, when it asks for something, one follow-up to-do on the table. Every receipt
carries one Undo for all of it (notes forgotten, the to-do taken back). Each one is also logged
as it arrived in `intake_log` (migration 005), with what code extracted and, for a photo, where
the image is kept.

- A shared contact is a `person` note: the name, phone, and from its vCard the organisation,
  role, email and website (all in the note's facts). Code only, no model call.
- A location pin or venue is a `place` note: the venue's name and address when it has them,
  the coordinates and a map link. Code only, no model call, no geocoding.
- A photo (or an image sent as a file) is downloaded and kept under `SB_PHOTO_DIR`, then read
  once by the vision model (`SB_MODEL_VISION`) with his caption. Of the largest sizes Telegram
  sends it takes the one about 1,600 px across, so a read costs about a tenth of a cent on
  Haiku. The read fills a flat form: what it is (a business card, whiteboard, receipt,
  document, screenshot), one line saying what it shows, the card's fields, a few notes, and a
  follow-up if the photo or caption asks for one. Code decides what is kept: a business card
  is one `person` note written from the card's fields, other notes only of the kinds a photo
  can carry (never a feeling), at most 5, and at most one follow-up. The reply starts with
  `Saw: ...` so a misread is visible. When the read cannot run (the month's budget is spent,
  the API failed) the photo is still kept and its caption becomes a note.
- A forwarded text is one note with its gist (the cheap model, one read), tied to the sender
  Telegram names, with the original text in its facts, plus the follow-up it asks for. A
  forwarded photo is read as a photo, with the sender kept. Without the read the forwarded text
  itself is kept as a note.
- "idea: ..." (or "💡 ...") is an `idea` note, with no model call. A trailing "tomorrow",
  "next week" or "next month" sets its see-again date. "Make it a task" under it files it as a
  someday (P4) task in the inbox, once.

Telegram sends no caption with a contact or a pin, so what it is ("that's Raj, the Bhopal
broker") is the next message, read as a note with the contact or pin in its recent context.
The reads go through the same budget gate and ledger as every other call (purposes `vision`
and `gist`). Other code can reuse the pieces: `core.intake` turns a contact, pin, photo read
or forward read into note drafts, and `bot.intake.Intake` files them.

## Knowing him

Code builds all of this; Claude only words the review and reads the profile.

- **Weekly profile.** Once a week (at the midnight job, and before each review) code rebuilds
  a compact profile from his notes and days: the projects his time went to, the people and
  places he talks about with the latest thing said, words that keep coming up, his latest
  decisions and ideas, his habits over four weeks and how he felt. No model call. It sits in
  the voice's cached system prompt, so every reply is grounded in who he is. /profile shows
  it; "/profile <a line>" adds his own line, which outranks anything inferred; "/profile drop
  2" removes one.
- **Feelings over time.** The series is what he said: his evening word, each time he said he
  was low, stuck or overwhelmed (stored in `feelings`), and the feelings he asked it to keep
  (feeling notes; an undone note leaves the series). Code summarises a window (evening words,
  struggles, and a lighter/steady/heavier trend against the window before); every brief sees
  the last 7 and 30 days, so "how have I been this month?" is answered from facts. No
  diagnosis.
- **Sunday review.** At `SB_REVIEW_AT` on Sundays code assembles the week (done and where,
  planned and carried over, habits, feelings, notes kept, nudges and what became of them, what
  is due next week, notes set to resurface) and the review model (`SB_MODEL_REVIEW`, Sonnet)
  reflects on it with his profile, through the budget gate at the deep tier; past the budget
  the plain review goes out. Each review is kept in `weekly_reviews`. "How was my week?"
  answers any day with this week so far, in code's plain words.
- **Dials from the chat.** "Morning note at 7:30", "evening close at 9:30pm", "nudge from 2pm",
  "quiet hours 11pm to 7am", "no more nudges", "skip the Sunday review", "review at 7pm", "at
  most 2 messages a day", "morning back to default". The reading names the dial and his value;
  code parses and validates it against the whole policy (the morning before noon, the nudge
  window before the evening close, a cap of 0 to 6), stores it in `settings` (`push.*`), and
  says the change back with a "Put it back" button. The push engine applies the stored dials
  on every tick, so a change holds from the next minute. /settings, or "what are my
  settings?", shows them.

## Not built yet

Next for the brain: specialist and area coaches beside the easing one (a physique coach for
Self & lifestyle, a career coach for Income engines; `core/coaches.py` is where they plug
in), PDFs and other files, and ideas and notes that resurface on their date (the date is
stored, nothing brings them back yet; the Sunday review lists the ones due next week).

Reminders are one-off: repeating ones ("every day at 7") and calendar events are not built.

Later slices: weekly load (Monday prompt, carryover), setting next week by taps from the
review, buckets view, backups, Goals mirroring.
