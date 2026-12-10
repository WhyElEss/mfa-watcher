import asyncio
import json
import os
import time
from datetime import datetime, time as dtime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from telegram import Chat, Message, Update
from telegram.ext import CommandHandler

import bot
from conftest import ADMIN

S1 = ["Заявку подано", 1791923471000]
S2 = ["Дані відправлено на перевірку", 1791936117000]
S3 = ["Документ прибув до дипломатичної\xa0установи", 1795815522000]


def run(coro):
    return asyncio.run(coro)


def sub(chat_id, session_id, seen):
    bot.subscribe(chat_id, session_id, seen)


# --- 1: a number the site stops recognising --------------------------------------------------

def test_unknown_number_is_not_a_site_failure_and_is_dropped_after_three_checks(ctx, site):
    sub(1, "1111", [S1])
    site["1111"] = bot.NotFound("1111")

    for _ in range(bot.NOTFOUND_DROP_AFTER - 1):
        run(bot.daily_check(ctx))
        assert bot.chat_sessions(1) == ["1111"]
    assert bot.meta_get("failed_runs") == "0"           # the site answered: not an outage
    assert ctx.bot.sent == []                            # no admin alert, no user message yet

    run(bot.daily_check(ctx))
    assert bot.chat_sessions(1) == []                    # data deleted
    assert len(ctx.bot.to(1)) == 1 and "1111" in ctx.bot.to(1)[0]
    assert bot.meta_get("notfound:1111") is None
    assert ctx.bot.to(ADMIN) == []


def test_unknown_counter_resets_when_the_number_comes_back(ctx, site):
    sub(1, "1111", [S1])
    site["1111"] = bot.NotFound("1111")
    run(bot.daily_check(ctx))
    run(bot.daily_check(ctx))
    site["1111"] = [S1]
    run(bot.daily_check(ctx))
    assert bot.meta_get("notfound:1111") is None
    site["1111"] = bot.NotFound("1111")
    run(bot.daily_check(ctx))
    assert bot.chat_sessions(1) == ["1111"]              # counting starts over


# --- 11: admin alert once per outage, retried if it could not be delivered ------------------

def test_outage_alert_is_retried_until_delivered_then_all_clear(ctx, site):
    sub(1, "1111", [S1])
    site["1111"] = RuntimeError("HTTP 503")

    run(bot.daily_check(ctx))                            # 1st failure: below threshold
    assert ctx.bot.to(ADMIN) == []

    ctx.bot.failing.add(ADMIN)
    run(bot.daily_check(ctx))                            # threshold reached, delivery fails
    assert ctx.bot.to(ADMIN) == []

    ctx.bot.failing.clear()
    run(bot.daily_check(ctx))                            # retried and delivered
    assert len(ctx.bot.to(ADMIN)) == 1 and "⚠️" in ctx.bot.to(ADMIN)[0]

    run(bot.daily_check(ctx))                            # no repeat during the same outage
    assert len(ctx.bot.to(ADMIN)) == 1

    site["1111"] = [S1]
    run(bot.daily_check(ctx))                            # recovered
    assert len(ctx.bot.to(ADMIN)) == 2 and "✅" in ctx.bot.to(ADMIN)[1]
    run(bot.daily_check(ctx))
    assert len(ctx.bot.to(ADMIN)) == 2


# --- 5: one bad application does not stop the others ----------------------------------------

def test_unexpected_error_in_one_application_does_not_stop_the_rest(ctx, site):
    sub(1, "1111", [S1])
    sub(2, "2222", [S1])
    site["1111"] = [S1, ["Зламаний статус", None]]       # history() cannot format a None date
    site["2222"] = [S1, S2]

    run(bot.daily_check(ctx))

    assert len(ctx.bot.to(2)) == 1                       # the second application was still checked
    assert bot.meta_get("last_check_errors") == "1"
    assert bot.meta_get("last_check_at") is not None
    assert bot.meta_get("failed_runs") == "1"


# --- 6: whitespace changes are not news ------------------------------------------------------

def test_status_name_whitespace_change_does_not_renotify(ctx, site):
    sub(1, "1111", [S1, S3])                             # seen with a non-breaking space
    site["1111"] = [S1, ["Документ прибув до дипломатичної установи", S3[1]]]
    run(bot.daily_check(ctx))
    assert ctx.bot.sent == []


def test_real_new_status_is_still_notified(ctx, site):
    sub(1, "1111", [S1])
    site["1111"] = [S1, S2]
    run(bot.daily_check(ctx))
    assert len(ctx.bot.to(1)) == 1 and "🆕" in ctx.bot.to(1)[0]
    assert json.loads(bot.db.execute("SELECT seen FROM subscriptions").fetchone()[0]) == [S1, S2]


# --- 4: overlapping checks, concurrent updates ----------------------------------------------

def test_overlapping_checks_notify_once(ctx, site, monkeypatch):
    sub(1, "1111", [S1])

    def slow_fetch(session_id, attempts=1):
        time.sleep(0.2)
        return [list(S1), list(S2)]

    monkeypatch.setattr(bot, "fetch_statuses", slow_fetch)

    async def both():
        await asyncio.gather(bot.daily_check(ctx), bot.daily_check(ctx))

    run(both())
    assert len(ctx.bot.to(1)) == 1


class FakeMessage:
    def __init__(self):
        self.replies = []

    async def reply_html(self, text, **kwargs):
        self.replies.append(text)


def test_check_command_refuses_while_a_check_runs(ctx):
    msg = FakeMessage()
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=ADMIN), message=msg)

    async def go():
        async with bot.check_lock:
            await bot.cmd_check(update, ctx)

    run(go())
    assert msg.replies == ["Перевірка вже йде, дочекайтеся її завершення."]


def test_updates_are_processed_concurrently():
    app = bot.build_app()
    assert app.concurrent_updates > 1


# --- 13: groups get nothing -----------------------------------------------------------------

def _update(chat_type, text):
    chat = Chat(id=5, type=chat_type)
    return Update(1, message=Message(1, date=datetime.now(timezone.utc), chat=chat, text=text))


def test_handlers_only_answer_private_chats():
    app = bot.build_app()
    handlers = [h for h in app.handlers[0] if getattr(h, "filters", None) is not None]
    assert handlers
    for h in handlers:
        text = "/list" if isinstance(h, CommandHandler) else "12345"
        assert h.filters.check_update(_update(Chat.PRIVATE, text))
        assert not h.filters.check_update(_update(Chat.GROUP, text))
        assert not h.filters.check_update(_update(Chat.SUPERGROUP, text))


# --- 8: dates in Kyiv time ------------------------------------------------------------------

def test_dates_are_shown_in_kyiv_time():
    # 2026-10-14 03:01 in Kyiv is still 13 October in Toronto.
    assert "14.10.2026" in bot.history([S2])
    assert "13.10.2026" not in bot.history([S2])


# --- 9: not official ------------------------------------------------------------------------

def test_help_says_the_bot_is_unofficial():
    assert "неофіційний" in bot.HELP and "не пов’язаний з МЗС" in bot.HELP


# --- 12: weekly report day ------------------------------------------------------------------

def test_report_schedule_default_is_sunday_20_15():
    at, days = bot.report_schedule(dtime(20, 0, tzinfo=ZoneInfo("America/Toronto")))
    assert (at.hour, at.minute, days) == (20, 15, (0,))


def test_report_schedule_moves_to_monday_after_midnight():
    at, days = bot.report_schedule(dtime(23, 50, tzinfo=ZoneInfo("America/Toronto")))
    assert (at.hour, at.minute, days) == (0, 5, (1,))
    assert at.tzinfo is not None


# --- 7: image age in the weekly report ------------------------------------------------------

def test_report_nags_about_an_old_image(tmp_path, monkeypatch):
    f = tmp_path / "BUILT_AT"
    monkeypatch.setattr(bot, "BUILT_AT_FILE", f)

    f.write_text(str(int(time.time()) - 10 * 86400))
    assert "10 дн. тому" in bot.report_text()
    assert "Час оновити образ" not in bot.report_text()

    f.write_text(str(int(time.time()) - 90 * 86400))
    assert "Час оновити образ" in bot.report_text()


def test_report_without_build_stamp_still_works(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "BUILT_AT_FILE", tmp_path / "missing")
    assert "Бот працює" in bot.report_text()


def test_daily_check_records_its_start_for_the_backup_liveness_check(ctx, site):
    before = int(time.time())
    run(bot.daily_check(ctx))
    assert int(bot.meta_get("last_check_started_at")) >= before


# --- 14 / 7: the image itself ----------------------------------------------------------------

in_image = pytest.mark.skipif(os.environ.get("IN_IMAGE") != "1", reason="only inside the built image")


@in_image
def test_image_runs_as_non_root():
    assert os.getuid() == 10001


@in_image
def test_image_has_a_build_stamp_and_current_curl_cffi():
    import curl_cffi
    assert int(Path("/BUILT_AT").read_text()) > 1_700_000_000
    assert curl_cffi.__version__ == "0.17.0"
