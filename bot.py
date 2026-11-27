"""
KULTERA Secret Santa — Telegram-бот для книжкового обміну.

Учасниці реєструються (ім'я + бажаний жанр), а в заданий момент (DRAW_AT)
бот автоматично проводить жеребкування і кожній надсилає, кому вона дарує книгу.
Ніхто не може витягнути саму себе.
"""

import asyncio
import html
import logging
import os
import random
import sqlite3
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import BotCommand, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ---------------------------------------------------------------------------
# Налаштування (через змінні середовища або файл .env поруч із bot.py)
# ---------------------------------------------------------------------------


def load_dotenv() -> None:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())


load_dotenv()

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x
}
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Europe/Kyiv"))
DRAW_AT = datetime.strptime(
    os.environ.get("DRAW_AT", "2026-11-30 12:00"), "%Y-%m-%d %H:%M"
).replace(tzinfo=TZ)
DATA_DIR = os.environ.get("DATA_DIR", ".")
DB_PATH = os.path.join(DATA_DIR, "santa.db")

MAX_NAME_LEN = 60
MAX_WISH_LEN = 500

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("santa")

DRAW_LOCK = asyncio.Lock()

# ---------------------------------------------------------------------------
# База даних
# ---------------------------------------------------------------------------


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with closing(db()) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS participants (
                user_id    INTEGER PRIMARY KEY,
                username   TEXT,
                name       TEXT,
                wish       TEXT,
                step       TEXT NOT NULL,          -- name | wish | done
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pairs (
                giver_id    INTEGER PRIMARY KEY,
                receiver_id INTEGER NOT NULL,
                notified    INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS meta (
                key   TEXT PRIMARY KEY,
                value TEXT
            );
            """
        )


def get_participant(user_id: int):
    with closing(db()) as conn:
        return conn.execute(
            "SELECT * FROM participants WHERE user_id = ?", (user_id,)
        ).fetchone()


def upsert_participant(user_id: int, username, **fields) -> None:
    with closing(db()) as conn, conn:
        exists = conn.execute(
            "SELECT 1 FROM participants WHERE user_id = ?", (user_id,)
        ).fetchone()
        if not exists:
            conn.execute(
                "INSERT INTO participants (user_id, username, step, created_at) "
                "VALUES (?, ?, 'name', ?)",
                (user_id, username, datetime.now(TZ).isoformat()),
            )
        fields["username"] = username
        cols = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(
            f"UPDATE participants SET {cols} WHERE user_id = ?",
            (*fields.values(), user_id),
        )


def delete_participant(user_id: int) -> bool:
    with closing(db()) as conn, conn:
        cur = conn.execute("DELETE FROM participants WHERE user_id = ?", (user_id,))
        return cur.rowcount > 0


def all_participants():
    with closing(db()) as conn:
        return conn.execute(
            "SELECT * FROM participants ORDER BY created_at"
        ).fetchall()


def is_drawn() -> bool:
    with closing(db()) as conn:
        return (
            conn.execute("SELECT 1 FROM meta WHERE key = 'drawn_at'").fetchone()
            is not None
        )


def get_assignment(giver_id: int):
    """Повертає рядок учасниці, якій дарує giver_id (або None)."""
    with closing(db()) as conn:
        return conn.execute(
            "SELECT p.* FROM pairs x JOIN participants p ON p.user_id = x.receiver_id "
            "WHERE x.giver_id = ?",
            (giver_id,),
        ).fetchone()


# ---------------------------------------------------------------------------
# Жеребкування
# ---------------------------------------------------------------------------


def make_pairs(user_ids):
    """
    Перемішує учасниць у одне велике коло: кожна дарує наступній.
    Гарантує, що ніхто не отримає саму себе (за умови, що учасниць >= 2).
    """
    ids = list(user_ids)
    if len(ids) < 2:
        raise ValueError("Потрібно щонайменше 2 учасниці")
    random.SystemRandom().shuffle(ids)
    return [(ids[i], ids[(i + 1) % len(ids)]) for i in range(len(ids))]


def assignment_text(receiver) -> str:
    return (
        "🎄📚 <b>Жеребкування KULTERA Secret Santa відбулося!</b>\n\n"
        f"Ти даруєш книгу для: <b>{html.escape(receiver['name'])}</b>\n\n"
        f"✨ Її побажання:\n<i>{html.escape(receiver['wish'])}</i>\n\n"
        "Тримай це в секреті 🤫\n"
        "Нагадати, кому даруєш, можна командою /whom"
    )


async def notify_admins(app: Application, text: str) -> None:
    for admin_id in ADMIN_IDS:
        try:
            await app.bot.send_message(admin_id, text, parse_mode=ParseMode.HTML)
        except TelegramError as e:
            log.warning("Не вдалося написати адміну %s: %s", admin_id, e)


async def send_assignments(app: Application):
    """Надсилає пари всім, кому ще не надіслано. Повертає (ок, список невдалих)."""
    with closing(db()) as conn:
        rows = conn.execute(
            "SELECT giver_id FROM pairs WHERE notified = 0"
        ).fetchall()

    sent, failed = 0, []
    for row in rows:
        giver_id = row["giver_id"]
        receiver = get_assignment(giver_id)
        for attempt in range(3):
            try:
                await app.bot.send_message(
                    giver_id, assignment_text(receiver), parse_mode=ParseMode.HTML
                )
                with closing(db()) as conn, conn:
                    conn.execute(
                        "UPDATE pairs SET notified = 1 WHERE giver_id = ?", (giver_id,)
                    )
                sent += 1
                break
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except (Forbidden, BadRequest):
                giver = get_participant(giver_id)
                failed.append(giver["name"] if giver else str(giver_id))
                break
            except TelegramError as e:
                log.warning("Помилка надсилання %s: %s", giver_id, e)
                if attempt == 2:
                    giver = get_participant(giver_id)
                    failed.append(giver["name"] if giver else str(giver_id))
                await asyncio.sleep(2)
        await asyncio.sleep(0.1)  # не перевищувати ліміти Telegram
    return sent, failed


async def perform_draw(app: Application) -> str:
    async with DRAW_LOCK:
        if is_drawn():
            return "Жеребкування вже було проведено раніше."

        people = [p for p in all_participants() if p["step"] == "done"]
        unfinished = [p for p in all_participants() if p["step"] != "done"]

        if len(people) < 2:
            msg = (
                f"⚠️ Жеребкування не відбулося: зареєстровано лише {len(people)} "
                "учасниць (потрібно щонайменше 2). Після реєстрації запустіть "
                "<code>/draw now</code> вручну."
            )
            await notify_admins(app, msg)
            return msg

        pairs = make_pairs(p["user_id"] for p in people)
        with closing(db()) as conn, conn:
            conn.executemany(
                "INSERT INTO pairs (giver_id, receiver_id) VALUES (?, ?)", pairs
            )
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('drawn_at', ?)",
                (datetime.now(TZ).isoformat(),),
            )
        log.info("Жеребкування проведено: %d учасниць", len(pairs))

    sent, failed = await send_assignments(app)

    for p in unfinished:
        try:
            await app.bot.send_message(
                p["user_id"],
                "На жаль, реєстрацію вже закрито, а твою анкету не було завершено 😔 "
                "Звернись до організаторок клубу KULTERA.",
            )
        except TelegramError:
            pass

    report = (
        f"✅ Жеребкування завершено!\nУчасниць: {len(pairs)}\n"
        f"Повідомлень надіслано: {sent}"
    )
    if failed:
        report += (
            "\n\n⚠️ Не вдалося надіслати (заблокували бота): "
            + html.escape(", ".join(failed))
            + "\nКоли вони напишуть боту /start — отримають пару, "
            "або запустіть /resend."
        )
    if unfinished:
        report += f"\n\nНе завершили анкету (не беруть участі): {len(unfinished)}"
    await notify_admins(app, report)
    return report


async def scheduled_draw(context: ContextTypes.DEFAULT_TYPE) -> None:
    await perform_draw(context.application)


# ---------------------------------------------------------------------------
# Хендлери для учасниць
# ---------------------------------------------------------------------------


def draw_time_str() -> str:
    return DRAW_AT.strftime("%d.%m о %H:%M")


def profile_text(p) -> str:
    return (
        f"👤 Ім'я: <b>{html.escape(p['name'] or '—')}</b>\n"
        f"📚 Побажання: <i>{html.escape(p['wish'] or '—')}</i>"
    )


async def show_after_draw(update: Update) -> None:
    receiver = get_assignment(update.effective_user.id)
    if receiver:
        await update.message.reply_html(assignment_text(receiver))
        with closing(db()) as conn, conn:
            conn.execute(
                "UPDATE pairs SET notified = 1 WHERE giver_id = ?",
                (update.effective_user.id,),
            )
    else:
        await update.message.reply_text(
            "Жеребкування вже відбулося, реєстрацію закрито 🎄\n"
            "Якщо вважаєш, що це помилка — звернись до організаторок клубу KULTERA."
        )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_drawn():
        await show_after_draw(update)
        return

    user = update.effective_user
    p = get_participant(user.id)
    if p and p["step"] == "done":
        await update.message.reply_html(
            "Ти вже зареєстрована ✨\n\n"
            f"{profile_text(p)}\n\n"
            f"Жеребкування — <b>{draw_time_str()}</b>, я сама тобі напишу.\n"
            "Змінити анкету: /edit"
        )
        return

    upsert_participant(user.id, user.username, step="name")
    await update.message.reply_html(
        "Привіт! 🎄📚 Це <b>KULTERA Secret Santa</b> — книжковий обмін "
        "нашого клубу.\n\n"
        "Ти заповнюєш коротку анкету, а "
        f"<b>{draw_time_str()}</b> я випадково розподілю учасниць, і кожна "
        "дізнається, кому даруватиме книгу.\n\n"
        "Як тебе звати? Напиши ім'я (і прізвище, якщо в клубі є тезки)."
    )


async def cmd_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_drawn():
        await update.message.reply_text(
            "Жеребкування вже відбулося, анкету змінити не можна 🙈"
        )
        return
    user = update.effective_user
    upsert_participant(user.id, user.username, step="name")
    await update.message.reply_text("Добре, заповнимо заново ✍️\nЯк тебе звати?")


async def cmd_me(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    p = get_participant(update.effective_user.id)
    if not p or p["step"] != "done":
        await update.message.reply_text(
            "Ти ще не завершила реєстрацію. Натисни /start 🙂"
        )
        return
    await update.message.reply_html(
        f"Твоя анкета:\n\n{profile_text(p)}\n\nЗмінити: /edit"
    )


async def cmd_whom(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_drawn():
        await update.message.reply_html(
            f"Жеребкування ще не було — воно відбудеться <b>{draw_time_str()}</b> ⏳"
        )
        return
    await show_after_draw(update)


async def cmd_leave(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_drawn():
        await update.message.reply_text(
            "Жеребкування вже відбулося, вийти не можна — тебе вже хтось чекає 🎁"
        )
        return
    if delete_participant(update.effective_user.id):
        await update.message.reply_text(
            "Тебе видалено зі списку учасниць. Передумаєш — натисни /start 💛"
        )
    else:
        await update.message.reply_text("Тебе і так немає у списку 🙂")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "📚 <b>KULTERA Secret Santa</b>\n\n"
        "/start — зареєструватися\n"
        "/me — моя анкета\n"
        "/edit — змінити анкету\n"
        "/whom — кому я дарую (після жеребкування)\n"
        "/leave — вийти з гри (до жеребкування)\n\n"
        f"Жеребкування: <b>{draw_time_str()}</b>"
    )
    if update.effective_user.id in ADMIN_IDS:
        text += (
            "\n\n<b>Для адмінів:</b>\n"
            "/list — список учасниць\n"
            "/remove &lt;id&gt; — видалити учасницю\n"
            "/draw now — провести жеребкування зараз\n"
            "/resend — повторно надіслати пари тим, кому не дійшло"
        )
    await update.message.reply_html(text)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_drawn():
        await show_after_draw(update)
        return

    user = update.effective_user
    p = get_participant(user.id)
    text = (update.message.text or "").strip()

    if not p:
        await update.message.reply_text("Щоб узяти участь, натисни /start 🎄")
        return

    if p["step"] == "name":
        if not text or len(text) > MAX_NAME_LEN:
            await update.message.reply_text(
                f"Напиши, будь ласка, ім'я (до {MAX_NAME_LEN} символів)."
            )
            return
        upsert_participant(user.id, user.username, name=text, step="wish")
        await update.message.reply_html(
            f"Приємно познайомитись, <b>{html.escape(text)}</b>! 💛\n\n"
            "Тепер напиши, <b>книгу якого жанру</b> ти хочеш отримати.\n"
            "Можеш додати деталі: улюблені автори, мова, чого точно не хочеш, "
            "що вже маєш тощо."
        )
        return

    if p["step"] == "wish":
        if not text or len(text) > MAX_WISH_LEN:
            await update.message.reply_text(
                f"Напиши, будь ласка, побажання (до {MAX_WISH_LEN} символів)."
            )
            return
        upsert_participant(user.id, user.username, wish=text, step="done")
        p = get_participant(user.id)
        await update.message.reply_html(
            "Готово, ти в грі! 🎉\n\n"
            f"{profile_text(p)}\n\n"
            f"<b>{draw_time_str()}</b> я напишу тобі, кому ти даруєш книгу.\n"
            "Змінити анкету: /edit · Вийти: /leave"
        )
        return

    await update.message.reply_text(
        "Ти вже зареєстрована ✨ Подивитись анкету: /me · Змінити: /edit"
    )


# ---------------------------------------------------------------------------
# Адмін-команди
# ---------------------------------------------------------------------------


def admin_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id not in ADMIN_IDS:
            await update.message.reply_text("Ця команда лише для організаторок 🙂")
            return
        return await func(update, context)

    return wrapper


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_html(
        f"Твій Telegram ID: <code>{update.effective_user.id}</code>"
    )


@admin_only
async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    people = all_participants()
    done = [p for p in people if p["step"] == "done"]
    pending = [p for p in people if p["step"] != "done"]

    lines = [f"<b>Зареєстровано: {len(done)}</b>"]
    for i, p in enumerate(done, 1):
        uname = f" @{p['username']}" if p["username"] else ""
        lines.append(
            f"{i}. {html.escape(p['name'])}{html.escape(uname)} — "
            f"<i>{html.escape(p['wish'])}</i> [<code>{p['user_id']}</code>]"
        )
    if pending:
        lines.append(f"\n<b>Не завершили анкету: {len(pending)}</b>")
        for p in pending:
            uname = f"@{p['username']}" if p["username"] else ""
            lines.append(
                f"• {html.escape(p['name'] or '(без імені)')} {html.escape(uname)} "
                f"[<code>{p['user_id']}</code>]"
            )
    lines.append(
        "\nЖеребкування: "
        + ("✅ проведено" if is_drawn() else f"⏳ {draw_time_str()}")
    )

    # Telegram обмежує повідомлення 4096 символами — ріжемо на шматки
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) + 1 > 4000:
            await update.message.reply_html(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk:
        await update.message.reply_html(chunk)


@admin_only
async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_drawn():
        await update.message.reply_text("Після жеребкування видаляти не можна.")
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await update.message.reply_html(
            "Використання: <code>/remove 123456789</code> (ID видно в /list)"
        )
        return
    uid = int(context.args[0])
    if delete_participant(uid):
        await update.message.reply_text(f"Учасницю {uid} видалено.")
    else:
        await update.message.reply_text("Такої учасниці немає.")


@admin_only
async def cmd_draw(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_drawn():
        await update.message.reply_text("Жеребкування вже проведено.")
        return
    if not context.args or context.args[0].lower() != "now":
        await update.message.reply_html(
            f"Автоматичне жеребкування: <b>{draw_time_str()}</b>.\n"
            "Щоб провести його <b>прямо зараз</b> (реєстрацію буде закрито), "
            "надішли <code>/draw now</code>"
        )
        return
    await update.message.reply_text("Запускаю жеребкування… 🎲")
    await perform_draw(context.application)  # звіт прийде всім адмінам


@admin_only
async def cmd_resend(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_drawn():
        await update.message.reply_text("Жеребкування ще не було.")
        return
    sent, failed = await send_assignments(context.application)
    msg = f"Надіслано повторно: {sent}"
    if failed:
        msg += "\nВсе ще не вдалося: " + ", ".join(failed)
    await update.message.reply_text(msg)


# ---------------------------------------------------------------------------
# Запуск
# ---------------------------------------------------------------------------


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands(
        [
            BotCommand("start", "Зареєструватися"),
            BotCommand("me", "Моя анкета"),
            BotCommand("edit", "Змінити анкету"),
            BotCommand("whom", "Кому я дарую"),
            BotCommand("leave", "Вийти з гри"),
            BotCommand("help", "Допомога"),
        ]
    )

    now = datetime.now(TZ)
    if is_drawn():
        log.info("Жеребкування вже було. Дісилаю тим, кому не дійшло.")
        await send_assignments(app)
    elif now >= DRAW_AT:
        log.info("Час жеребкування минув під час простою — проводжу зараз.")
        await perform_draw(app)
    else:
        app.job_queue.run_once(scheduled_draw, when=DRAW_AT, name="draw")
        log.info("Жеребкування заплановано на %s", DRAW_AT.isoformat())


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Не задано BOT_TOKEN")
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS не задано — адмін-команди недоступні")

    init_db()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", cmd_start, filters=private))
    app.add_handler(CommandHandler("edit", cmd_edit, filters=private))
    app.add_handler(CommandHandler("me", cmd_me, filters=private))
    app.add_handler(CommandHandler("whom", cmd_whom, filters=private))
    app.add_handler(CommandHandler("leave", cmd_leave, filters=private))
    app.add_handler(CommandHandler("help", cmd_help, filters=private))
    app.add_handler(CommandHandler("myid", cmd_myid, filters=private))
    app.add_handler(CommandHandler("list", cmd_list, filters=private))
    app.add_handler(CommandHandler("remove", cmd_remove, filters=private))
    app.add_handler(CommandHandler("draw", cmd_draw, filters=private))
    app.add_handler(CommandHandler("resend", cmd_resend, filters=private))
    app.add_handler(
        MessageHandler(private & filters.TEXT & ~filters.COMMAND, on_text)
    )

    log.info("Бот запущено")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
