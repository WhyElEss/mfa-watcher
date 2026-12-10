"""Telegram bot: anyone sends an application number, gets told when its passport status changes.

Statuses come from passport.mfa.gov.ua; every subscribed application is checked once a day.
Share t.me/<bot>?start=<sessionId> to subscribe someone in one tap.
"""

import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from curl_cffi import requests
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

STATUS_URL = "https://passport.mfa.gov.ua/Home/CurrentSessionStatus?sessionId={}"
FINAL_STATUS = "Документ видано"

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
# Owner: gets alerts when the site can't be checked. Optional.
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "").strip()
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
# Schedule time zone (the owner's). Status dates are shown in Kyiv time instead: users live
# everywhere, and the site itself renders dates in whatever zone the viewer's browser is in.
TZ = ZoneInfo(os.environ.get("TZ", "America/Toronto"))
DISPLAY_TZ = ZoneInfo("Europe/Kyiv")
CHECK_AT = dtime.fromisoformat(os.environ.get("CHECK_AT", "20:00")).replace(tzinfo=TZ)
MAX_PER_CHAT = int(os.environ.get("MAX_SUBSCRIPTIONS_PER_CHAT", "5"))
LOOKUP_COOLDOWN = 10  # seconds between site lookups triggered by one chat
FAIL_ALERT_AFTER = int(os.environ.get("FAIL_ALERT_AFTER", "2"))
# A number the site stops recognising is dropped after this many daily checks in a row.
NOTFOUND_DROP_AFTER = int(os.environ.get("NOTFOUND_DROP_AFTER", "3"))
PAUSE_BETWEEN = 3  # seconds between applications in the daily check: be gentle with the site
# Written by the Dockerfile right after the dependencies are installed, so its date is the
# age of the base image and the packages, not of the last bot.py edit.
BUILT_AT_FILE = Path(os.environ.get("BUILT_AT_FILE", "/BUILT_AT"))
IMAGE_MAX_AGE_DAYS = 60


def report_schedule(check_at):
    """Weekly report: 15 minutes after the daily check on Sunday, or on Monday if that crosses midnight."""
    base = datetime(2026, 1, 4)  # any Sunday
    at = datetime.combine(base.date(), check_at) + timedelta(minutes=15)
    return at.timetz(), ((at.date() - base.date()).days % 7,)  # PTB: 0 = Sunday


REPORT_AT, REPORT_DAYS = report_schedule(CHECK_AT)

log = logging.getLogger("mfa")

# --- storage ---------------------------------------------------------------

db = sqlite3.connect(DATA_DIR / "bot.db")
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS subscriptions (
        chat_id    INTEGER NOT NULL,
        session_id TEXT    NOT NULL,
        seen       TEXT    NOT NULL,  -- JSON [[name, epoch_ms], ...] this chat was already told about
        created_at INTEGER NOT NULL,
        PRIMARY KEY (chat_id, session_id)
    );
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """
)


def meta_get(key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def meta_set(key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(value)))
    db.commit()


def meta_del(key):
    db.execute("DELETE FROM meta WHERE key = ?", (key,))
    db.commit()


def subscribe(chat_id, session_id, statuses):
    db.execute(
        "INSERT OR REPLACE INTO subscriptions VALUES (?, ?, ?, ?)",
        (chat_id, session_id, json.dumps(statuses, ensure_ascii=False), int(time.time())),
    )
    db.commit()


def mark_seen(chat_id, session_id, statuses):
    db.execute("UPDATE subscriptions SET seen = ? WHERE chat_id = ? AND session_id = ?",
               (json.dumps(statuses, ensure_ascii=False), chat_id, session_id))
    db.commit()


def unsubscribe(chat_id, session_id=None):
    if session_id is None:
        db.execute("DELETE FROM subscriptions WHERE chat_id = ?", (chat_id,))
    else:
        db.execute("DELETE FROM subscriptions WHERE chat_id = ? AND session_id = ?", (chat_id, session_id))
    db.commit()


def chat_sessions(chat_id):
    return [r[0] for r in db.execute(
        "SELECT session_id FROM subscriptions WHERE chat_id = ? ORDER BY created_at", (chat_id,))]


# --- site ------------------------------------------------------------------

class NotFound(Exception):
    pass


def fetch_statuses(session_id, attempts=1):
    """[[name, epoch_ms], ...] oldest first. NotFound for unknown numbers, RuntimeError if the site misbehaves."""
    last_error = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(30 * attempt)
        try:
            # curl_cffi mimics Chrome's TLS fingerprint; plain curl/requests get a Cloudflare 403.
            r = requests.get(STATUS_URL.format(session_id), impersonate="chrome", timeout=30)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            # Unknown numbers come back as 200 with an empty body.
            if not r.text.strip():
                raise NotFound(session_id)
            return [[s["StatusName"], s["StatusDateUF"]] for s in r.json()["StatusInfo"]]
        except NotFound:
            raise
        except Exception as e:
            last_error = e
            log.warning("%s: attempt %d failed: %s", session_id, attempt + 1, e)
    raise RuntimeError(str(last_error))


def normalize(name):
    # Status names on the site sometimes contain non-breaking spaces.
    return " ".join(name.split())


def status_key(status):
    name, ms = status
    return normalize(name), ms


def new_statuses(statuses, seen):
    """Statuses not yet told about, compared on normalized names: whitespace changes are not news."""
    known = {status_key(s) for s in seen}
    return [s for s in statuses if status_key(s) not in known]


def is_final(statuses):
    return any(normalize(name) == FINAL_STATUS for name, _ in statuses)


def history(statuses, new=()):
    lines = []
    for name, ms in statuses:
        mark = "🆕" if [name, ms] in new else "▫️"
        when = datetime.fromtimestamp(ms / 1000, DISPLAY_TZ).strftime("%d.%m.%Y")
        lines.append(f"{mark} {when} — {html.escape(normalize(name))}")
    return "\n".join(lines) or "Статусів поки немає."


def parse_session_id(text):
    m = re.search(r"sessionId=(\d+)", text) or re.fullmatch(r"\s*(\d{4,10})\s*", text)
    return m.group(1) if m else None


# --- handlers --------------------------------------------------------------

HELP = (
    "Я стежу за станом оформлення закордонного паспорта і пишу, коли він змінюється.\n\n"
    "Надішліть <b>номер у рамці на довідці</b>, яку вам видали в посольстві чи консульстві, коли ви подавали "
    "документи на паспорт. На довідці він названий «ідентифікатор сесії». Це той самий номер, який вводять "
    "на сайті МЗС для перевірки стану паспорта.\n\n"
    f"Перевіряю раз на день о {CHECK_AT:%H:%M} за часом Торонто. Дати статусів показую за київським часом.\n\n"
    "Це неофіційний бот: він не пов’язаний з МЗС України, а лише читає ту саму сторінку, що й ви.\n\n"
    "/list — мої заявки\n/help — як користуватися"
)


def unsub_button(session_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton(f"Відписатися від {session_id}", callback_data=f"unsub:{session_id}")]])


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # t.me/<bot>?start=<sessionId> arrives as "/start <sessionId>"
    if context.args and (session_id := parse_session_id(context.args[0])):
        await track(update, context, session_id)
    else:
        await update.message.reply_html(HELP)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_html(HELP)


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sessions = chat_sessions(update.effective_chat.id)
    if not sessions:
        await update.message.reply_html("Ви поки ні за чим не стежите. Надішліть номер у рамці на довідці.")
        return
    for session_id in sessions:
        row = db.execute(
            "SELECT seen FROM subscriptions WHERE chat_id = ? AND session_id = ?",
            (update.effective_chat.id, session_id)).fetchone()
        if row is None:  # unsubscribed meanwhile: updates are processed concurrently
            continue
        await update.message.reply_html(
            f"Заявка <b>{session_id}</b> (на момент останньої перевірки):\n\n{history(json.loads(row[0]))}",
            reply_markup=unsub_button(session_id),
        )


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    session_id = parse_session_id(update.message.text)
    if not session_id:
        await update.message.reply_html("Не зрозумів. Надішліть номер у рамці на довідці з посольства чи консульства (лише цифри).")
        return
    await track(update, context, session_id)


async def track(update: Update, context: ContextTypes.DEFAULT_TYPE, session_id):
    chat_id = update.effective_chat.id
    already = session_id in chat_sessions(chat_id)
    if not already and len(chat_sessions(chat_id)) >= MAX_PER_CHAT:
        await update.message.reply_html(f"Можна стежити щонайбільше за {MAX_PER_CHAT} заявками. Відпишіться від зайвих у /list.")
        return

    # Checked and set with no await in between, so it also holds with concurrent updates.
    last = context.chat_data.get("last_lookup", 0)
    if time.monotonic() - last < LOOKUP_COOLDOWN:
        await update.message.reply_html("Секунду, не так швидко. Спробуйте ще раз за кілька секунд.")
        return
    context.chat_data["last_lookup"] = time.monotonic()

    try:
        statuses = await asyncio.to_thread(fetch_statuses, session_id)
    except NotFound:
        await update.message.reply_html(f"За номером <b>{session_id}</b> нічого не знайдено. Перевірте його на довідці.")
        return
    except Exception as e:
        log.warning("%s: lookup for chat %s failed: %s", session_id, chat_id, e)
        await update.message.reply_html("Сайт МЗС зараз не відповідає. Спробуйте пізніше.")
        return

    if is_final(statuses):
        unsubscribe(chat_id, session_id)
        await update.message.reply_html(
            f"Заявка <b>{session_id}</b>:\n\n{history(statuses)}\n\n🎉 Документ уже видано, стежити більше нема за чим.")
        return

    subscribe(chat_id, session_id, statuses)
    log.info("%s: chat %s subscribed (already=%s)", session_id, chat_id, already)
    lead = "Ви вже стежите за цією заявкою." if already else "✅ Стежу за заявкою. Напишу, коли статус зміниться."
    await update.message.reply_html(
        f"{lead}\n\nЗаявка <b>{session_id}</b>:\n\n{history(statuses)}",
        reply_markup=unsub_button(session_id),
    )


async def on_unsub(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    session_id = query.data.removeprefix("unsub:")
    unsubscribe(update.effective_chat.id, session_id)
    await query.answer("Готово")
    await query.edit_message_reply_markup(None)
    await query.message.reply_html(f"Більше не стежу за заявкою <b>{html.escape(session_id)}</b>.")


# --- daily check -----------------------------------------------------------

# One check at a time: an admin /check that overlaps the scheduled run would otherwise read the
# same "seen" lists and notify everyone twice.
check_lock = asyncio.Lock()


async def notify(context, chat_id, text):
    """True if delivered. A chat that blocked the bot loses its subscriptions."""
    try:
        await context.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        return True
    except Forbidden:
        log.info("chat %s blocked the bot, dropping its subscriptions", chat_id)
        unsubscribe(chat_id)
    except TelegramError as e:
        log.warning("send to %s failed: %s", chat_id, e)
    return False


async def drop_unknown(context, session_id):
    """The site no longer knows this number: tell its subscribers and stop watching it."""
    text = (f"За номером <b>{session_id}</b> сайт МЗС уже кілька днів поспіль нічого не показує, "
            "тому я припинив стежити за цією заявкою. Якщо це помилка, просто надішліть номер ще раз.")
    for (chat_id,) in db.execute(
            "SELECT chat_id FROM subscriptions WHERE session_id = ?", (session_id,)).fetchall():
        await notify(context, chat_id, text)
        unsubscribe(chat_id, session_id)
    meta_del(f"notfound:{session_id}")
    log.info("%s: unknown to the site %d checks in a row, subscriptions dropped", session_id, NOTFOUND_DROP_AFTER)


async def check_one(context, session_id):
    """Check one application and notify its subscribers. Raises if the site could not be read."""
    try:
        statuses = await asyncio.to_thread(fetch_statuses, session_id, 3)
    except NotFound:
        # Not a site failure: the site answered, it just doesn't know the number (any more).
        misses = int(meta_get(f"notfound:{session_id}", 0)) + 1
        log.warning("%s: unknown to the site (%d in a row)", session_id, misses)
        if misses >= NOTFOUND_DROP_AFTER:
            await drop_unknown(context, session_id)
        else:
            meta_set(f"notfound:{session_id}", misses)
        return
    meta_del(f"notfound:{session_id}")
    finished = is_final(statuses)

    for chat_id, seen_json in db.execute(
            "SELECT chat_id, seen FROM subscriptions WHERE session_id = ?", (session_id,)).fetchall():
        new = new_statuses(statuses, json.loads(seen_json))
        if not new:
            continue
        footer = "\n\n🎉 Документ видано, відстеження зупинено." if finished else ""
        text = f"🛂 Заявка <b>{session_id}</b>: <b>{html.escape(normalize(new[-1][0]))}</b>\n\n{history(statuses, new)}{footer}"
        # Remember only what was delivered: a failed send is retried at the next check.
        if await notify(context, chat_id, text):
            meta_set("notified_since_report", int(meta_get("notified_since_report", 0)) + 1)
            if finished:
                unsubscribe(chat_id, session_id)
            else:
                mark_seen(chat_id, session_id, statuses)

    log.info("%s: %d statuses, latest: %s", session_id, len(statuses), statuses[-1][0] if statuses else "—")


async def daily_check(context: ContextTypes.DEFAULT_TYPE):
    async with check_lock:
        await _daily_check(context)


async def _daily_check(context):
    # Read by the Pi's nightly backup: a start older than a day means the check is not running.
    meta_set("last_check_started_at", int(time.time()))
    session_ids = [r[0] for r in db.execute("SELECT DISTINCT session_id FROM subscriptions")]
    log.info("daily check: %d applications", len(session_ids))
    errors = []

    for i, session_id in enumerate(session_ids):
        if i:
            await asyncio.sleep(PAUSE_BETWEEN)
        # One bad application must not stop the check for everybody else.
        try:
            await check_one(context, session_id)
        except Exception as e:
            errors.append(f"{session_id}: {e}")
            if not isinstance(e, RuntimeError):  # RuntimeError is the site; anything else is a bug
                log.exception("%s: unexpected error in the daily check", session_id)

    failures = int(meta_get("failed_runs", 0))
    failures = failures + 1 if errors else 0
    meta_set("failed_runs", failures)
    meta_set("last_check_at", int(time.time()))
    meta_set("last_check_errors", len(errors))
    if errors:
        log.warning("daily check errors (%d runs in a row): %s", failures, errors)
    await alert_admin(context, failures, errors)


async def alert_admin(context, failures, errors):
    """Alert once per outage and once when it ends; an alert that failed to send is retried next run."""
    if not ADMIN_CHAT_ID:
        return
    alerted = meta_get("alert_sent") == "1"
    if failures >= FAIL_ALERT_AFTER and not alerted:
        text = (f"⚠️ Перевірка статусів не вдається вже {failures} рази поспіль:\n"
                f"<code>{html.escape(chr(10).join(errors))}</code>")
        if await notify(context, int(ADMIN_CHAT_ID), text):
            meta_set("alert_sent", 1)
    elif failures == 0 and alerted:
        if await notify(context, int(ADMIN_CHAT_ID), "✅ Перевірка статусів знову працює."):
            meta_del("alert_sent")


def image_built_at():
    try:
        return int(BUILT_AT_FILE.read_text().strip())
    except (OSError, ValueError):
        return None


def report_text():
    apps, chats = db.execute("SELECT COUNT(DISTINCT session_id), COUNT(DISTINCT chat_id) FROM subscriptions").fetchone()
    lines = ["🟢 Бот працює.", f"Заявок: {apps}, підписників: {chats}."]

    last = meta_get("last_check_at")
    if last is None:
        lines.append("Щоденна перевірка ще жодного разу не запускалася.")
    else:
        when = datetime.fromtimestamp(int(last), TZ)
        errors = int(meta_get("last_check_errors", 0))
        result = "успішна" if errors == 0 else f"з помилками ({errors})"
        lines.append(f"Остання перевірка: {when:%d.%m.%Y %H:%M} — {result}.")
        # The daily job should never be more than a day old; if it is, the scheduler itself is stuck.
        if time.time() - int(last) > 26 * 3600:
            lines.append("⚠️ Щоденна перевірка давно не запускалася, щось не так.")

    lines.append(f"Надіслано сповіщень про зміни з минулого звіту: {meta_get('notified_since_report', 0)}.")

    built = image_built_at()
    if built is not None:
        days = int((time.time() - built) // 86400)
        lines.append(f"Образ (база й залежності) зібрано {datetime.fromtimestamp(built, TZ):%d.%m.%Y}, {days} дн. тому.")
        if days > IMAGE_MAX_AGE_DAYS:
            lines.append("⚠️ Час оновити образ: docker compose build --pull && docker compose up -d")
    return "\n".join(lines)


async def weekly_report(context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_CHAT_ID and await notify(context, int(ADMIN_CHAT_ID), report_text()):
        meta_set("notified_since_report", 0)


async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ADMIN_CHAT_ID:
        return
    await update.message.reply_html(report_text())


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ADMIN_CHAT_ID:
        return
    if check_lock.locked():
        await update.message.reply_html("Перевірка вже йде, дочекайтеся її завершення.")
        return
    await update.message.reply_html("Запускаю перевірку всіх заявок…")
    await daily_check(context)
    count = db.execute("SELECT COUNT(DISTINCT session_id), COUNT(DISTINCT chat_id) FROM subscriptions").fetchone()
    await update.message.reply_html(f"Готово. Заявок: {count[0]}, підписників: {count[1]}.")


# --- wiring ----------------------------------------------------------------

async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    # Telegram's own 5xx and timeouts while polling: python-telegram-bot retries on its own,
    # so a full traceback every time is just noise. BadRequest subclasses NetworkError but means
    # we sent something wrong, so it stays with the real errors below.
    if isinstance(err, NetworkError) and not isinstance(err, BadRequest):
        log.warning("Telegram network error: %s", err)
        return
    chat = getattr(getattr(update, "effective_chat", None), "id", None)
    where = f"chat {chat}" if chat else getattr(getattr(context, "job", None), "name", "no update")
    log.error("unhandled error (%s): %s", where, err, exc_info=err)


async def post_init(app: Application):
    # About/Description are edited in @BotFather only; setting them here would undo those edits on every restart.
    await app.bot.set_my_commands([
        BotCommand("list", "Мої заявки"),
        BotCommand("help", "Як користуватися"),
    ])


def build_app():
    # Updates are processed concurrently: by default PTB handles them one by one, and a single
    # 30-second site lookup (or an admin /check) would freeze the bot for every other user.
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).concurrent_updates(True).build()
    private = filters.ChatType.PRIVATE  # subscriptions are personal; groups get nothing
    app.add_handler(CommandHandler("start", cmd_start, filters=private))
    app.add_handler(CommandHandler("help", cmd_help, filters=private))
    app.add_handler(CommandHandler("list", cmd_list, filters=private))
    app.add_handler(CommandHandler("check", cmd_check, filters=private))
    app.add_handler(CommandHandler("report", cmd_report, filters=private))
    app.add_handler(CallbackQueryHandler(on_unsub, pattern=r"^unsub:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & private, on_text))
    app.add_error_handler(on_error)
    app.job_queue.run_daily(daily_check, CHECK_AT, name="daily_check")
    app.job_queue.run_daily(weekly_report, REPORT_AT, days=REPORT_DAYS, name="weekly_report")
    return app


def main():
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    app = build_app()
    log.info("bot started, daily check at %s, weekly report %s %s (%s)",
             CHECK_AT.strftime("%H:%M"), "Sun" if REPORT_DAYS == (0,) else "Mon",
             REPORT_AT.strftime("%H:%M"), TZ.key)
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
