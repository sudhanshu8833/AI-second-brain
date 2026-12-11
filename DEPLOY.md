# Deploying to SUDH-prod

The bot runs in Docker on SUDH-prod (EC2 t3.small, 2 GB RAM, Ubuntu, ap-south-1), as one more
service in `/srv/sudh-prod/compose.yml` next to latency-labs and caddy. It only makes outbound
connections (Telegram long polling and the Anthropic API), so it has no port and no caddy route.

What is in the repo:

- `Dockerfile`: `python:3.12-slim` with ffmpeg, plus `whisper-cli` (whisper.cpp v1.9.6, built
  from source in a build stage, pinned to its commit) and the `ggml-base.en.bin` model (checked
  against its SHA-1). Voice notes work with no setup on the host. Runs as uid 10001, never root.
- `deploy/compose.sudh-prod.yml`: the `second-brain` service block for the server compose file.

Commands below marked **Mac** run on the captain's Mac, **server** on SUDH-prod (as the usual
sudo-capable login user). `SUDH-prod` stands for the ssh host; use the same alias or address
the latency-labs deploy uses.

## Layout on the server

```
/srv/sudh-prod/
  compose.yml            existing; gains the second-brain service
  second-brain/          the repo, rsynced (--delete is safe: nothing server-only lives here)
  second-brain.env       secrets, mode 600, never in git, outside the rsync target
  second-brain-data/     the SQLite database (+ WAL) and photos, owned by uid 10001
```

The env file and the data folder sit beside `second-brain/`, not inside it, so
`rsync --delete` into `second-brain/` can never remove them.

## One poller only

Telegram lets exactly one process long-poll a bot token. The Mac instance polls it now. The
server container must not start until the Mac one is stopped; a second poller makes both log
`Conflict: terminated by other getUpdates request` and messages land on either at random.
Step 4 stops the Mac first, and the database moves across in the same step so nothing written
on the Mac is lost and the push engine does not repeat a note it already sent today.

## 1. Check the box has room (server)

```
free -m                      # available memory
swapon --show                # a t3.small Ubuntu AMI usually has no swap
df -h /                      # the first build needs about 2.5 GB free
grep -m1 -o -w avx2 /proc/cpuinfo   # avx2: whisper-cli is built for it (every t3 has it)
docker stats --no-stream     # what latency-labs and caddy use now
```

Budget for the bot: about 90 MB idle (measured), up to about 415 MB for a few seconds while a
long voice note is transcribed (measured: 142 s note), capped at 640 MB by `mem_limit`. If the
cap is hit, the kernel kills `whisper-cli`, not the bot, and the captain gets the usual
"couldn't transcribe" reply.

CPU: a voice note is the only heavy work. Capped at one CPU (`cpus: 1.0`), a 142 s note took
about 24 s to transcribe in the local smoke (ARM laptop); expect the same order on the t3.
t3 instances are burstable, so these short bursts spend CPU credits; a handful of notes a day
is far inside what the box earns.

The first image build compiles whisper.cpp (one compile job, a few hundred MB, several minutes).
If `free -m` shows under about 700 MB available, add swap first so neither the build nor a
voice note can push latency-labs into the OOM killer:

```
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

## 2. Place the code (Mac)

From a clean checkout of `master` (the same rsync-into-`/srv/sudh-prod` pattern as latency-labs):

```
rsync -az --delete \
  --exclude .git --exclude .venv --exclude .env --exclude data --exclude backups \
  --exclude .claude --exclude __pycache__ --exclude '.*_cache' --exclude '*.egg-info' \
  ./ SUDH-prod:/srv/sudh-prod/second-brain/
```

Only `pyproject.toml`, `README.md`, `migrations/` and `second_brain/` go into the image
(`.dockerignore`), so anything else rsynced along is harmless.

## 3. Secrets, compose and the image (server)

The env file. Copy the three secrets from the Mac's `/Users/sid/second-brain/.env`, plus any
tuning set there (for example `SB_CAPTAIN_NAME`, `SB_MONTHLY_BUDGET_USD`, model or push
settings). Paths do not matter: compose sets `SB_DB_PATH`, `SB_PHOTO_DIR`, `SB_TZ` and the
whisper paths for the container and wins over the env file.

```
cd /srv/sudh-prod
install -m 600 /dev/null second-brain.env      # as the user that runs docker compose
nano second-brain.env
#   TELEGRAM_BOT_TOKEN=...
#   TELEGRAM_ALLOWED_CHAT_ID=...
#   ANTHROPIC_API_KEY=...
ls -l second-brain.env                         # -rw------- owned by that user
```

`docker compose` reads the env file as the user running it, so do not make it root-owned.

The compose service. Back up the file, then paste the `second-brain:` block from
`second-brain/deploy/compose.sudh-prod.yml` under `services:` in `compose.yml` (indented like
the other services). Check it parses and nothing else changed:

```
cp compose.yml compose.yml.bak-$(date +%Y%m%d)
docker compose config --services            # latency-labs, caddy, second-brain (any order)
docker compose config --quiet && echo ok
```

The data folder, owned by the container user:

```
sudo mkdir -p second-brain-data && sudo chown 10001:10001 second-brain-data
```

Build the image now, before the cutover; building starts no container and does not touch the
running ones:

```
docker compose build second-brain
docker image ls second-brain                # about 750 MB on disk
docker compose run --rm --no-deps second-brain sh -c 'ffmpeg -loglevel error -f lavfi \
  -i anullsrc=r=16000:cl=mono -t 2 -c:a pcm_s16le /tmp/s.wav \
  && whisper-cli -m "$SB_WHISPER_MODEL" -f /tmp/s.wav -nt -np; echo whisper-rc=$?'
```

That transcribes two seconds of silence on this CPU: expect a stray word or nothing, then
`whisper-rc=0`. `whisper-rc=132` (illegal instruction) means the CPU lacks AVX2; rebuild with
the `WHISPER_X86_FLAGS` OFF set described in the Dockerfile. (`run --rm` starts a throwaway
container that runs only that command; it does not poll.)

## 4. Cutover: stop the Mac, move the database (Mac, then server)

**Mac**: stop the daemon and make sure nothing else polls the token.

```
sudo launchctl bootout system/com.sid.second-brain
pgrep -fl 'second_brain' || echo 'no bot running'
```

Take a consistent copy of the database (safe with WAL) and check it:

```
cd /Users/sid/second-brain
sqlite3 data/sb.sqlite ".backup data/sb-cutover.sqlite"
sqlite3 data/sb-cutover.sqlite "PRAGMA integrity_check;"     # ok
```

Copy it and the photos to the server:

```
rsync -az data/sb-cutover.sqlite SUDH-prod:/tmp/sb.sqlite
[ -d data/photos ] && rsync -az data/photos/ SUDH-prod:/tmp/sb-photos/
```

**Server**: put them in the data folder, owned by the container user.

```
cd /srv/sudh-prod
sudo mv /tmp/sb.sqlite second-brain-data/sb.sqlite
[ -d /tmp/sb-photos ] && sudo mkdir -p second-brain-data/photos \
  && sudo cp -a /tmp/sb-photos/. second-brain-data/photos/ && sudo rm -rf /tmp/sb-photos
sudo chown -R 10001:10001 second-brain-data
```

If the Mac has no database worth keeping, skip the copy: the bot creates and migrates a new
one on first start.

## 5. Start only second-brain (server)

```
cd /srv/sudh-prod
docker compose ps                                  # note latency-labs and caddy: up, how long
docker compose up -d --no-deps second-brain
docker compose ps                                  # latency-labs and caddy uptimes unchanged
```

`--no-deps` with the one service name creates or recreates that container alone; latency-labs
and caddy are not restarted. Do not run a bare `docker compose up -d` or `down` for this.

## 6. Verify (server, then Telegram)

```
docker compose logs --tail 40 second-brain
```

Expected, in order (from the local smoke): `database /data/sb.sqlite at schema 6` (or the
latest number), `push engine on: morning 07:00, ...`, `Scheduler started`,
`Application started`. A rejected token shows `InvalidToken` and the container restart-loops;
fix the env file and `docker compose up -d --no-deps second-brain` again.

It is the sole poller when, a few minutes in, there is no conflict in the log and messages are
answered:

```
docker compose logs --since 10m second-brain | grep -i conflict || echo 'no conflict'
```

Then, in Telegram: send `/help` and a short task (it answers and files it), ask "what's on my
table", and send a short voice note (it replies `Heard: ...` first). Check the data is the
Mac's (the table lists the existing items) and that it lives in the data folder:

```
ls -l second-brain-data/                           # sb.sqlite, sb.sqlite-wal, photos/
docker stats --no-stream second-brain              # about 90 MB idle
```

Leave the Mac daemon unloaded. Keep the Mac's `data/` as the pre-cutover backup for a while.

## Routine updates

```
# Mac, from master
rsync -az --delete ...as in step 2... ./ SUDH-prod:/srv/sudh-prod/second-brain/
# server
cd /srv/sudh-prod && docker compose up -d --build --no-deps second-brain
```

Rebuilds reuse the cached whisper stage, so only the Python layers rebuild (seconds). The
database is in `second-brain-data/`, outside the image, so it survives rebuilds and recreates;
migrations run on start. A restart sends nothing twice (the push engine reads what it already
sent from the database). If the build cache was pruned, the next build compiles whisper.cpp
again.

## Operations

- Logs: `docker compose logs -f second-brain` (json-file, rotated at 3 x 10 MB).
- Stop: `docker compose stop second-brain`. It is `restart: unless-stopped`, so it comes back
  after a reboot or a crash, but stays down after a manual stop.
- Back up the database without stopping it:
  `docker compose exec second-brain python -c "import sqlite3; sqlite3.connect('/data/sb.sqlite').backup(sqlite3.connect('/data/sb-backup.sqlite'))"`,
  then copy `second-brain-data/sb-backup.sqlite` off the box.
- Push a to-do from another process on the box (see README, "Pushing a to-do in"):
  `docker compose exec second-brain second-brain-todo "Follow up on X" --source <project>`.

## Rollback to the Mac

```
# server: stop the bot, then take a consistent copy with a throwaway container (it does not poll)
cd /srv/sudh-prod && docker compose stop second-brain
docker compose run --rm --no-deps second-brain python -c \
  "import sqlite3; sqlite3.connect('/data/sb.sqlite').backup(sqlite3.connect('/data/sb-rollback.sqlite'))"
# Mac
rsync -az SUDH-prod:/srv/sudh-prod/second-brain-data/sb-rollback.sqlite /Users/sid/second-brain/data/sb.sqlite
rm -f /Users/sid/second-brain/data/sb.sqlite-wal /Users/sid/second-brain/data/sb.sqlite-shm
sudo launchctl bootstrap system /Library/LaunchDaemons/com.sid.second-brain.plist
```

Stop the server container before starting the Mac daemon: one poller only, in both directions.
