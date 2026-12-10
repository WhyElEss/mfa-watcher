#!/bin/bash
# Build the production image and run the tests in it, on the Pi (the Mac has no Docker).
# Run from the Mac:  PI=user@host bash tests/run-on-pi.sh
# Uses its own folder and image tags on the Pi; never touches a running bot or .env.
# The tests run with --network none. The optional smoke test (SMOKE=1) is the only step that
# goes online: one status lookup of a finished reference application, like the bot does daily.
set -euo pipefail
# PI=user@host of an arm64/x86 box with Docker (see OPS.md); SMOKE_ID=a finished application number.
PI="${PI:?set PI=user@host of the box that runs the tests}"
DIR="${PI_DIR:-mfa-watcher-test}"
cd "$(dirname "$0")/.."

ssh "$PI" "mkdir -p ~/$DIR"
COPYFILE_DISABLE=1 tar --no-xattrs -czf - bot.py Dockerfile Dockerfile.test docker-compose.yml .dockerignore tests ops \
  | ssh "$PI" "cd ~/$DIR && rm -rf tests ops && tar -xzf -"
ssh "$PI" "cd ~/$DIR && docker build -q -t mfa-watcher:test-prod . >/dev/null \
  && docker build -q -f Dockerfile.test -t mfa-watcher:test . >/dev/null \
  && docker run --rm --network none mfa-watcher:test"
if [ "${SMOKE:-0}" = 1 ]; then
  ssh "$PI" "docker run --rm -e TELEGRAM_BOT_TOKEN=0:x -e DATA_DIR=/tmp mfa-watcher:test-prod python -c \"
import bot; s = bot.fetch_statuses('${SMOKE_ID:?set SMOKE_ID}'); print(len(s), 'statuses, final:', bot.is_final(s)); print(bot.history(s))\""
fi
