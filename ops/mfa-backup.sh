#!/bin/bash
# Pull a nightly backup of the mfa-watcher bot from the Amsterdam VPS onto this Pi.
#
# The Pi PULLS rather than the VPS pushing, because this box is behind home NAT
# and nothing out there can open a connection to it. The key used here is pinned
# to a forced command on the VPS (/root/bin/mfa-backup-stream.sh), so it cannot
# run anything else on that box — same arrangement as sync-filters-standby.sh,
# in the other direction.
#
# The bundle lands only if it arrives whole: it is unpacked into a temporary
# directory, the database inside is verified with PRAGMA integrity_check, and
# only then is it moved into place under its timestamp. A failed run therefore
# leaves yesterday's good bundle untouched rather than replacing it with junk.
#
# Retention is a COUNT, not the MB cap feedgen-backup.sh uses: a bundle here is
# ~76 KB, so any sane disk limit would never fire and the real question is how
# many days of history to keep.
#
# BUNDLES CONTAIN .env, AND THEREFORE THE BOT TOKEN. The directory is forced to
# mode 700 below.
set -uo pipefail

STATE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# user@host of the VPS; set in the crontab line (the address stays out of the repository).
REMOTE="${MFA_BACKUP_REMOTE:-}"
KEY="${MFA_BACKUP_KEY:-$HOME/.ssh/id_mfa_backup}"
BACKUP_DIR="${MFA_BACKUP_DIR:-$HOME/mfa-backups}"
# 8 = one weekly-report cycle plus a day: damage first seen in Sunday's report can be undone
# from a bundle older than it. The privacy policy promises backup copies are gone within
# 10 days of unsubscribing; keep this well under that (pruning runs only after a good night).
KEEP="${MFA_BACKUP_KEEP:-8}"
# Runs 40 min after the 20:00 check, so a healthy bot started it well under an hour ago.
# A start older than this means today's check did not run.
STALE_AFTER="${MFA_STALE_AFTER:-$((23 * 3600))}"
LOG="${MFA_BACKUP_LOG:-$STATE_DIR/mfa-backup.log}"

exec >> "$LOG" 2>&1
echo "=== $(date -u "+%Y-%m-%dT%H:%M:%SZ") start ==="

notify() {
    # An alert that never arrives is worse than none: say what happened, never
    # where. Same one-liner the other cron scripts on this box use.
    if [ -n "${NTFY_TOPIC:-}" ]; then
        curl -fsS -m 20 --retry 2 --retry-delay 10 -H "Title: ${NTFY_HOST:+$NTFY_HOST: }mfa-watcher backup" -d "$1" \
             "${NTFY_URL:-https://ntfy.sh}/$NTFY_TOPIC" >/dev/null 2>&1 \
          || echo "!! could not send the failure notification either"
    fi
}

[ -n "$REMOTE" ] || { echo "!! MFA_BACKUP_REMOTE is not set"; notify "backup FAILED - MFA_BACKUP_REMOTE not set"; exit 1; }

mkdir -p "$BACKUP_DIR" || { echo "!! cannot create $BACKUP_DIR"; notify "backup FAILED - no backup dir"; exit 1; }
BACKUP_DIR="$(cd "$BACKUP_DIR" && pwd)"
if [ "$(stat -c %a "$BACKUP_DIR")" != "700" ]; then
    echo "tightening $BACKUP_DIR to 700 (it holds .env)"
    chmod 700 "$BACKUP_DIR"
fi

STAMP=$(date -u "+%Y-%m-%dT%H%M%SZ")
TMP="$BACKUP_DIR/.incoming-$STAMP"
umask 077
mkdir -p "$TMP" || { echo "!! cannot create $TMP"; notify "backup FAILED - no temp dir"; exit 1; }
# ssh's own stderr goes to a FILE, never to "$LOG" directly: inside the pipeline
# below /dev/stdout is the pipe into tar, so a log pointed at stdout (handy when
# running this by hand) would inject ssh's chatter straight into the tar stream.
ERRF=$(mktemp) || { echo "!! cannot create temp file"; exit 1; }
trap 'rm -rf -- "$TMP" "$ERRF"' EXIT

# The forced command ignores whatever we ask for and streams the tar.
if ! ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=15 \
        -o RequestTTY=no "$REMOTE" 2>"$ERRF" | tar -xzf - -C "$TMP"; then
    echo "!! transfer FAILED - keeping existing bundles"
    sed 's/^/   remote: /' "$ERRF"
    notify "nightly backup FAILED (transfer) - check the log on the box"
    exit 1
fi

for f in bot.db bot.py docker-compose.yml .env RESTORE.md; do
    [ -s "$TMP/$f" ] || { echo "!! bundle incomplete: $f missing or empty"; \
        notify "nightly backup FAILED (incomplete bundle) - check the log on the box"; exit 1; }
done

# Verify what arrived, not what was sent: this is the copy we will restore from.
CHECK=$(python3 - "$TMP/bot.db" <<'PY'
import sqlite3, sys
try:
    c = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
    ok = c.execute("PRAGMA integrity_check").fetchone()[0]
    n = c.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0]
    # When the daily check last started (older bots only wrote when it finished).
    row = c.execute("SELECT value FROM meta WHERE key IN ('last_check_started_at', 'last_check_at') "
                    "ORDER BY key = 'last_check_started_at' DESC LIMIT 1").fetchone()
    print(f"{ok} {n} {row[0] if row else 0}")
except Exception as e:
    print(f"unreadable {e}")
PY
)
if [ "${CHECK%% *}" != "ok" ]; then
    echo "!! database in the received bundle is bad: $CHECK"
    notify "nightly backup FAILED (bad database) - check the log on the box"
    exit 1
fi

sed 's/^/   remote: /' "$ERRF"

# The bundle is good, but is the bot alive? This is the only check that does not depend on the
# bot itself: its own weekly report cannot announce that it is dead. A bad night is still stored.
read -r _ SUBS STARTED <<<"$CHECK"
if [ -e "$TMP/CONTAINER_WAS_DOWN" ]; then
    echo "!! the bot container was NOT running on the VPS"
    notify "mfa-watcher is DOWN on the VPS (container not running) - backup taken from the file"
elif [ $(( $(date +%s) - ${STARTED:-0} )) -gt "$STALE_AFTER" ]; then
    echo "!! daily check last started at ${STARTED:-never} (epoch) - it did not run today"
    notify "mfa-watcher: the daily check did not run today - check the bot on the VPS"
fi

DEST="$BACKUP_DIR/mfa-watcher-$STAMP"
mv -- "$TMP" "$DEST" || { echo "!! cannot move bundle into place"; notify "nightly backup FAILED (move) - check the log on the box"; exit 1; }
trap 'rm -f -- "$ERRF"' EXIT
echo "stored $DEST ($(du -sk "$DEST" | cut -f1) KB, subscriptions=$SUBS)"

# Prune newest-first so the kept history stays contiguous; never touch the newest.
n=0
while IFS= read -r d; do
    [[ "$d" =~ ^mfa-watcher-[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{6}Z$ ]] || continue
    n=$((n + 1))
    if [ "$n" -gt "$KEEP" ]; then
        echo "prune $d (#$n, keeping $KEEP)"
        rm -rf -- "${BACKUP_DIR:?}/$d"
    fi
done < <(ls -1 "$BACKUP_DIR" 2>/dev/null | sort -r)

echo "kept $(ls -1d "$BACKUP_DIR"/mfa-watcher-* 2>/dev/null | wc -l) bundle(s), $(du -sm "$BACKUP_DIR" | cut -f1) MB, $(df -h --output=avail "$HOME" | tail -1 | tr -d " ") free"
echo "=== $(date -u "+%Y-%m-%dT%H:%M:%SZ") done ==="

tail -n 500 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
