"""The two backup scripts, run for real with fakes for docker, ssh and curl."""

import io
import os
import sqlite3
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

OPS = Path(__file__).resolve().parent.parent / "ops"

FAKE_DOCKER = r"""#!/bin/bash
# fake `docker compose -f X ps -q mfa-watcher` / `... exec -T mfa-watcher python -c CODE`
if [[ " $* " == *" ps "* ]]; then
    [ "$FAKE_UP" = 1 ] && echo deadbeef
    exit 0
fi
if [[ " $* " == *" exec "* ]]; then
    code="${@: -1}"
    exec python3 -c "${code//\/data\//$MFA_PROJECT/data/}"
fi
exit 1
"""


def make_db(path, meta):
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE subscriptions (chat_id INTEGER, session_id TEXT, seen TEXT, created_at INTEGER,
                                    PRIMARY KEY (chat_id, session_id));
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    c.execute("INSERT INTO subscriptions VALUES (1, '1111', '[]', 0)")
    c.executemany("INSERT INTO meta VALUES (?, ?)", [(k, str(v)) for k, v in meta.items()])
    c.commit()
    c.close()


def executable(path, text):
    path.write_text(text)
    path.chmod(0o755)
    return path


def stream_bundle(tmp_path, up, meta):
    """Run mfa-backup-stream.sh against a fake project; return the tar.gz bytes."""
    project = tmp_path / "project"
    (project / "data").mkdir(parents=True)
    for f in ["bot.py", "Dockerfile", "docker-compose.yml", ".env", ".env.example", ".dockerignore", "README.md"]:
        (project / f).write_text(f"# {f}\n")
    make_db(project / "data" / "bot.db", meta)
    docker = executable(tmp_path / "docker", FAKE_DOCKER)
    env = dict(os.environ, MFA_PROJECT=str(project), MFA_DOCKER=str(docker), FAKE_UP="1" if up else "0")
    r = subprocess.run(["bash", str(OPS / "mfa-backup-stream.sh")], env=env, capture_output=True, timeout=60)
    assert r.returncode == 0, r.stderr.decode()
    assert not (project / "data" / ".backup-snapshot.db").exists()
    return r.stdout


def names(bundle):
    with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as t:
        return {Path(n).name for n in t.getnames()}, t.extractfile("./RESTORE.md").read().decode()


def test_stream_marks_a_bundle_taken_while_the_bot_was_down(tmp_path):
    files, restore = names(stream_bundle(tmp_path, up=False, meta={}))
    assert "CONTAINER_WAS_DOWN" in files and "bot.db" in files
    assert "10001" in restore                            # restore notes the container uid


def test_stream_has_no_marker_when_the_bot_runs(tmp_path):
    files, _ = names(stream_bundle(tmp_path, up=True, meta={}))
    assert "CONTAINER_WAS_DOWN" not in files and "bot.db" in files


def pull(tmp_path, bundle, remote="backup@vps.test"):
    """Run mfa-backup.sh with a fake ssh serving `bundle`; return (exit, notifications, log)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "bundle.tgz").write_bytes(bundle)
    executable(bin_dir / "ssh", f"#!/bin/bash\ncat {tmp_path / 'bundle.tgz'}\n")
    executable(bin_dir / "curl", f"#!/bin/bash\necho \"${{@: -2:1}}\" >> {tmp_path / 'ntfy'}\n")
    log = tmp_path / "pull.log"
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", HOME=str(tmp_path),
               MFA_BACKUP_REMOTE=remote, MFA_BACKUP_DIR=str(tmp_path / "backups"), MFA_BACKUP_LOG=str(log), NTFY_TOPIC="test")
    r = subprocess.run(["bash", str(OPS / "mfa-backup.sh")], env=env, capture_output=True, timeout=60)
    ntfy = (tmp_path / "ntfy").read_text() if (tmp_path / "ntfy").exists() else ""
    stored = list((tmp_path / "backups").glob("mfa-watcher-*"))
    return r.returncode, ntfy, log.read_text(), stored


def test_pull_refuses_to_run_without_a_remote(tmp_path):
    # The VPS address is not in the repository; a crontab line without it must fail loudly.
    bundle = stream_bundle(tmp_path / "s", up=True, meta={"last_check_started_at": int(time.time()) - 2400})
    code, ntfy, log, stored = pull(tmp_path, bundle, remote="")
    assert code == 1 and "MFA_BACKUP_REMOTE" in ntfy and stored == [], log


def test_pull_healthy_bot_sends_nothing(tmp_path):
    bundle = stream_bundle(tmp_path / "s", up=True, meta={"last_check_started_at": int(time.time()) - 2400})
    code, ntfy, log, stored = pull(tmp_path, bundle)
    assert code == 0 and ntfy == "" and len(stored) == 1, log
    assert "subscriptions=1" in log


def test_pull_alerts_when_the_container_was_down(tmp_path):
    bundle = stream_bundle(tmp_path / "s", up=False, meta={"last_check_started_at": int(time.time()) - 2400})
    code, ntfy, log, stored = pull(tmp_path, bundle)
    assert code == 0 and len(stored) == 1                # the bundle is still kept
    assert "DOWN" in ntfy, log


def test_pull_alerts_when_the_daily_check_did_not_run(tmp_path):
    bundle = stream_bundle(tmp_path / "s", up=True, meta={"last_check_started_at": int(time.time()) - 2 * 86400})
    code, ntfy, log, stored = pull(tmp_path, bundle)
    assert code == 0 and len(stored) == 1
    assert "did not run today" in ntfy, log


def test_pull_accepts_a_bot_that_only_records_last_check_at(tmp_path):
    # The bot running before this change writes only last_check_at.
    bundle = stream_bundle(tmp_path / "s", up=True, meta={"last_check_at": int(time.time()) - 2400})
    code, ntfy, log, stored = pull(tmp_path, bundle)
    assert code == 0 and ntfy == "", log


def test_pull_alerts_when_no_check_ever_ran(tmp_path):
    bundle = stream_bundle(tmp_path / "s", up=True, meta={})
    code, ntfy, log, stored = pull(tmp_path, bundle)
    assert "did not run today" in ntfy, log


def test_pull_keeps_eight_bundles_by_default(tmp_path):
    # The privacy policy says backup copies are deleted within 10 days of unsubscribing.
    backups = tmp_path / "backups"
    for day in range(1, 13):
        (backups / f"mfa-watcher-2026-11-{day:02d}T014001Z").mkdir(parents=True)
    bundle = stream_bundle(tmp_path / "s", up=True, meta={"last_check_started_at": int(time.time())})
    code, ntfy, log, stored = pull(tmp_path, bundle)
    assert code == 0, log
    assert len(stored) == 8
    assert not (backups / "mfa-watcher-2026-11-05T014001Z").exists()   # oldest pruned
    assert (backups / "mfa-watcher-2026-11-12T014001Z").exists()
