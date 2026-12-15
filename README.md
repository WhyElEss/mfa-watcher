# mfa-watcher

Telegram bot [@MFApassport_bot](https://t.me/MFApassport_bot) ("Стан оформлення паспорта") that tracks
passport application status on passport.mfa.gov.ua. Anyone opens the bot, sends the number printed on the
consular certificate (довідка) and gets a message whenever the status changes. Every subscribed
application is checked once a day at 20:00 Toronto time.

Where it runs, the box addresses and the exact operating commands are kept in `OPS.md`, which is
not in this repository.

## How it works

- `GET https://passport.mfa.gov.ua/Home/CurrentSessionStatus?sessionId=<number>` returns JSON
  (`StatusInfo[].StatusName` + `StatusDateUF`, epoch ms). An unknown number returns 200 with an empty body.
- That endpoint is behind Cloudflare, which rejects plain curl/requests by TLS fingerprint (403 even with
  full browser headers). `curl_cffi` with `impersonate="chrome"` gets through — this is the core of the
  service, not a side detail: without it nothing can be checked.
- Status names can contain non-breaking spaces, so they are normalized before comparing.
- Subscriptions live in SQLite (`data/bot.db`). Each one remembers which statuses that chat was already
  told about, so a failed delivery is retried at the next check instead of being lost.
- Status names are compared after that normalization too, so a whitespace change on the site is
  not reported as a new status.
- A chat that blocks the bot is unsubscribed automatically; a subscription ends after
  "Документ видано" has been delivered.
- A number the site stops recognising (empty answer) is not a site failure. After
  `NOTFOUND_DROP_AFTER` (3) daily checks in a row its subscribers are told and it is dropped.
- Status dates are shown in Kyiv time. The site renders them in the viewer's own browser zone
  (`new Date(StatusDateUF).toLocaleString()`), so no single zone matches it for everyone; Toronto
  would put a 03:00-Kyiv status on the previous day.
- Updates are processed concurrently (`concurrent_updates(True)`): by default PTB handles them one
  at a time, and one 30-second site lookup would freeze the bot for everyone. One check runs at a
  time (`check_lock`), so an admin `/check` cannot overlap the 20:00 run and notify twice.
- One application that fails in an unexpected way is logged with a traceback and counted as an
  error; the check carries on with the others.
- The bot answers in private chats only.

## Bot commands

- send a number: subscribe and see the current statuses (a status-page link also works, undocumented)
- `/list`: your applications, each with an unsubscribe button
- `/help`: how to use the bot
- `/check`: admin only, run the check for all applications now
- `/report`: admin only, the weekly status report on demand

## Deployment

Runs on an Amsterdam VPS (Ubuntu 26.04, x86_64) in `/root/mfa-watcher`, as one Docker Compose stack.
Moved there from a Raspberry Pi on 2026-09-17; nothing is left on the Pi.

**That box is shared** with other services of the owner. Touch only this stack.

Deploy or redeploy (`<vps>` is the server, see `OPS.md`):

    scp bot.py Dockerfile docker-compose.yml root@<vps>:/root/mfa-watcher/
    ssh root@<vps> 'cd /root/mfa-watcher && docker compose build --pull && docker compose up -d'

`--pull` fetches the current `python:3.12-slim`; nothing else on the box rebuilds this image.
The weekly report shows how old the image's base and packages are (`/BUILT_AT`) and asks for a
rebuild after 60 days.

The container runs as **uid 10001**, not root, so `data/` must belong to it:
`chown -R 10001:10001 /root/mfa-watcher/data` (once; the backup snapshot is written there too).

First time only: `cp .env.example .env && chmod 600 .env`, then fill in the token and the admin id.
`TZ` is set in `docker-compose.yml`, so the check stays on Toronto time whatever the server's clock says.

The nightly `update-all-docker.sh` on that box skips this stack, because the image is built locally.

## Operating it

- **Liveness signal: the weekly report**, sent to the admin every Sunday at 20:15 Toronto (15 min after
  the check). No report on a Sunday means the VPS or the container is down — nothing else will say so.
- Two consecutive failed daily checks trigger an admin alert; a later success sends an "all clear".
  Each is sent once per outage, and an alert Telegram did not accept is retried at the next check.
- **Independent liveness check:** the Pi's nightly backup (20:40) sends an ntfy alert when the
  container was not running, or when the daily check has not started in the last 23 hours
  (`meta.last_check_started_at`). This does not depend on the bot being alive.
- `WARNING Telegram network error: …` lines are transient Telegram API hiccups (502s, timeouts);
  python-telegram-bot retries on its own. `ERROR unhandled error (…)` with a traceback is the real
  thing to look at — it names the chat, or the job, it came from.
- Don't move hosts near 20:00 Toronto, and never run two instances on one token (Telegram returns 409).

## Backups

A Raspberry Pi at home pulls a nightly bundle from the VPS at 20:40 Toronto, 40 minutes
after the daily check, so each bundle holds that day's result. **The Pi pulls** — it is behind home
NAT, so the VPS cannot reach it.

- Pi: `~/cron-tasks/mfa-backup.sh` (cron, with `MFA_BACKUP_REMOTE=root@<vps>` and `NTFY_TOPIC` on the
  crontab line, plus `NTFY_URL` if not ntfy.sh and `NTFY_HOST` to put the box name in the title;
  log beside it), bundles in `~/mfa-backups/mfa-watcher-<stamp>Z`,
  mode 700, **8 kept** (one weekly-report cycle plus a day), ~80 KB each. The privacy policy promises
  that backup copies are gone within 10 days of unsubscribing, so do not raise this past ~8. ntfy alert on failure, same topic as the box's other cron scripts.
- Both scripts are kept in `ops/` here too, so the Mac copy is the reference if a box is rebuilt.
- VPS: `/root/bin/mfa-backup-stream.sh` snapshots the database through sqlite3's backup API from
  inside the running container (never a plain `cp` of a live file), verifies it, and streams a tar.
- The Pi's key (`~/.ssh/id_mfa_backup`) is pinned to that script as a forced command with `restrict`,
  so it cannot run anything else on the VPS, open a shell or forward a port — verified.
- A bundle lands only if it arrives whole and its database passes `PRAGMA integrity_check`; a failed
  run leaves the previous bundle untouched.
- A bundle taken while the container was down carries a `CONTAINER_WAS_DOWN` marker; the Pi alerts
  on it (and on a stale daily check) but still keeps the bundle.
- Redeploying the scripts: `scp ops/mfa-backup-stream.sh root@<vps>:/root/bin/` and
  `scp ops/mfa-backup.sh <pi>:cron-tasks/`.
- Each bundle carries `RESTORE.md`. **Stop the Amsterdam instance before starting a restored one** —
  two long-polling clients on one token both fail with 409.

Restoring was tested end to end on the Pi on 2026-11-05: the image builds on arm64 from the bundle,
the restored database opens, and the schedule and report render correctly.

## Texts and bot profile

- All user-facing copy is Ukrainian and lives in `bot.py`.
- Call the number **"номер у рамці на довідці"**. Not "число" (reads as a calendar date to Slavic
  speakers) and not bare "ідентифікатор сесії" (users don't know the term) — that label is mentioned
  only as the wording printed on the paper. Never show URLs or `sessionId=` links: the site hides them
  (the QR code goes to the home page, the input field is manual).
- **Name, About and Description belong to @BotFather**; the bot deliberately no longer sets them, or a
  restart would silently undo edits made there. The bot still sets the `/list` and `/help` command menu.
- Description picture: `dovidka-960x540.png` (mockup of the certificate with the number highlighted;
  all data on it is fictional). `-640x360` and `-1280x720` are the same image in other sizes.
- Privacy policy (uk + en): https://telegra.ph/MFApassport-bot-Privacy-Policy-09-17
  (edition of 02.12.2026: data in the Netherlands and Canada, deleted when the subscription ends,
  from backups within 10 days). Change it whenever storage places or retention change.
  The Telegraph access token needed to edit it is in `telegraph-privacy.json` (mode 600, kept out of
  the repository).
  Telegraph slugs come from the title at creation and can never be changed — create a page with a Latin
  title, then `editPage` the real title. The first page had a Cyrillic slug and is now a "moved" stub.

## Tests

The Mac has no Docker, so the tests run on the Pi, inside the production image plus pytest
(`Dockerfile.test`), with `--network none` and a fake token — they cannot reach Telegram or the site:

    PI=<pi> bash tests/run-on-pi.sh                         # build in ~/mfa-watcher-test, run pytest
    PI=<pi> SMOKE=1 SMOKE_ID=<number> bash tests/run-on-pi.sh   # plus one live lookup of a finished application

`tests/test_bot.py` covers the bot's logic with a fake Telegram bot and a fake site;
`tests/test_backup.py` runs both backup scripts for real with fake docker, ssh and curl.
Never run the test image with the real `.env`: two pollers on one token both get 409.

GitHub Actions (`.github/workflows/ci.yml`) runs the same steps on every push to `main` and on
pull requests: it builds both images and runs pytest with no network. The live smoke test stays manual.

## Configuration

`.env` (see `.env.example`): `TELEGRAM_BOT_TOKEN`, `ADMIN_CHAT_ID`, and the optional `CHECK_AT`,
`MAX_SUBSCRIPTIONS_PER_CHAT`, `FAIL_ALERT_AFTER`, `NOTFOUND_DROP_AFTER`. `DATA_DIR` defaults to `/data` (the mounted volume).
