"""Test setup. bot.py reads its environment and opens the database at import time, so the
environment is set here, before anything imports it: a fake token and a throwaway DATA_DIR.
The tests never reach Telegram or the ministry's site (the test container runs with
--network none)."""

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST-TOKEN-NOT-REAL"
os.environ["ADMIN_CHAT_ID"] = "999"
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="mfa-test-")
os.environ["TZ"] = "America/Toronto"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from telegram.error import Forbidden, TelegramError  # noqa: E402

import bot  # noqa: E402

ADMIN = 999


class FakeBot:
    def __init__(self):
        self.sent = []          # (chat_id, text)
        self.failing = set()    # chats whose sends raise a generic TelegramError
        self.blocked = set()    # chats that blocked the bot

    async def send_message(self, chat_id, text, **kwargs):
        if chat_id in self.blocked:
            raise Forbidden("Forbidden: bot was blocked by the user")
        if chat_id in self.failing:
            raise TelegramError("temporary failure")
        self.sent.append((chat_id, text))

    def to(self, chat_id):
        return [t for c, t in self.sent if c == chat_id]


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    bot.db.execute("DELETE FROM subscriptions")
    bot.db.execute("DELETE FROM meta")
    bot.db.commit()
    monkeypatch.setattr(bot, "PAUSE_BETWEEN", 0)
    yield


@pytest.fixture
def ctx():
    return SimpleNamespace(bot=FakeBot())


@pytest.fixture
def site(monkeypatch):
    """site[session_id] = list of statuses, or an exception instance to raise."""
    answers = {}

    def fake_fetch(session_id, attempts=1):
        a = answers[session_id]
        if isinstance(a, BaseException):
            raise a
        return [list(s) for s in a]

    monkeypatch.setattr(bot, "fetch_statuses", fake_fetch)
    return answers
