#!/bin/bash
# Stream a consistent backup of the mfa-watcher bot to stdout as a gzipped tar.
#
# Runs on the VPS and is pinned as the FORCED COMMAND of the
# Pi's backup key, so that key cannot run anything else here. The Pi pulls,
# because it sits behind home NAT and this box cannot open a connection to it.
#
# STDOUT IS THE TAR STREAM. Every diagnostic must go to stderr or the bundle
# arrives corrupt. SSH_ORIGINAL_COMMAND is deliberately ignored.
#
# The database is snapshotted with sqlite3's own backup API from inside the
# running container, not copied: the bot writes to it at any moment, and a
# plain cp can catch a half-written page. Integrity is verified here, before
# anything is sent, so a bad snapshot fails loudly instead of quietly
# replacing good history on the Pi.
#
# THE BUNDLE CONTAINS .env, AND THEREFORE THE BOT TOKEN.
set -uo pipefail

# Overridable only for the tests: sshd on the VPS accepts no client environment
# (AcceptEnv LANG LC_*, PermitUserEnvironment no), so the Pi's key cannot set these.
PROJECT="${MFA_PROJECT:-/root/mfa-watcher}"
DOCKER="${MFA_DOCKER:-/usr/bin/docker}"
SNAP_IN_CONTAINER=/data/.backup-snapshot.db
SNAP_ON_HOST="$PROJECT/data/.backup-snapshot.db"
DC="$DOCKER compose -f $PROJECT/docker-compose.yml"

log() { echo "$(date -u "+%Y-%m-%dT%H:%M:%SZ") $*" >&2; }
fail() { log "!! $*"; rm -rf -- "${STAGE:-}" "$SNAP_ON_HOST"; exit 1; }

cd "$PROJECT" || fail "no project at $PROJECT"
rm -f -- "$SNAP_ON_HOST"

DOWN=0
if [ "$($DC ps -q mfa-watcher 2>/dev/null | wc -l)" -gt 0 ]; then
    # Container up: snapshot through sqlite3's backup API, then verify it.
    $DC exec -T mfa-watcher python -c "
import sqlite3, sys
src = sqlite3.connect('file:/data/bot.db?mode=ro', uri=True)
dst = sqlite3.connect('$SNAP_IN_CONTAINER')
with dst:
    src.backup(dst)
ok = dst.execute('PRAGMA integrity_check').fetchone()[0]
n  = dst.execute('SELECT COUNT(*) FROM subscriptions').fetchone()[0]
dst.close()
print(f'integrity={ok} subscriptions={n}', file=sys.stderr)
sys.exit(0 if ok == 'ok' else 1)
" >&2 || fail "snapshot failed or database is corrupt - nothing sent"
else
    # Container down: nobody is writing, so the file itself is the snapshot.
    log "container is NOT running - copying the database as it lies"
    DOWN=1
    cp -- "$PROJECT/data/bot.db" "$SNAP_ON_HOST" || fail "cannot copy bot.db"
fi

umask 077
STAGE=$(mktemp -d) || fail "cannot create staging dir"
trap 'rm -rf -- "$STAGE" "$SNAP_ON_HOST"' EXIT

mv -- "$SNAP_ON_HOST" "$STAGE/bot.db" || fail "snapshot missing"
# The Pi alerts on this marker: the bot being down is otherwise silent until Sunday.
[ "$DOWN" = 1 ] && date -u "+%Y-%m-%dT%H:%M:%SZ" > "$STAGE/CONTAINER_WAS_DOWN"
for f in bot.py Dockerfile docker-compose.yml .env .env.example .dockerignore README.md; do
    cp -- "$PROJECT/$f" "$STAGE/$f" || fail "missing $f"
done

cat > "$STAGE/RESTORE.md" <<'EOF'
# Restoring mfa-watcher from this bundle

This is a backup of the Telegram bot @MFApassport_bot, taken from the Amsterdam
VPS (`/root/mfa-watcher`; its address is in the owner's OPS.md). It contains the whole service: source,
compose file, `.env` and a consistent snapshot of the subscriptions database.

**`.env` holds the bot token. Keep this bundle at mode 700 and off anything public.**

## Before you restore: only one instance may run

Telegram allows a single long-polling client per token. Starting a second one
makes both fail with HTTP 409 Conflict. So:

1. Stop the bot in Amsterdam first:
   `ssh root@<vps> 'cd /root/mfa-watcher && docker compose down'`
2. Only then start the restored copy.

## Restore onto any box with Docker

    mkdir -p ~/mfa-watcher/data
    cp bot.py Dockerfile docker-compose.yml .env .env.example .dockerignore README.md ~/mfa-watcher/
    cp bot.db ~/mfa-watcher/data/
    sudo chown -R 10001:10001 ~/mfa-watcher/data   # the container runs as uid 10001
    chmod 600 ~/mfa-watcher/.env
    cd ~/mfa-watcher && docker compose up -d --build
    docker compose logs -f          # expect "bot started, daily check at 20:00"

The schedule follows `TZ` in `docker-compose.yml` (America/Toronto), not the host clock.

## Restore just the database

With the bot stopped (`docker compose down`), copy `bot.db` over `data/bot.db`,
`chown 10001:10001 data/bot.db` (the container's uid) and start it again. Subscribers whose rows reappear keep their history, so nobody
is re-notified about statuses they were already told about.

## Check a bundle without restoring it

    python3 -c "import sqlite3;c=sqlite3.connect('bot.db');\
print(c.execute('PRAGMA integrity_check').fetchone()[0]);\
print(c.execute('SELECT chat_id,session_id FROM subscriptions').fetchall())"
EOF

tar -czf - -C "$STAGE" . || fail "tar failed"
log "sent $(du -sk "$STAGE" | cut -f1) KB staged from $PROJECT"
