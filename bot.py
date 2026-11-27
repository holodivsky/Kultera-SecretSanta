"""
KULTERA Secret Santa — Telegram-бот для книжкового обміну.

Як це працює:
  * Учасниці реєструються: ім'я + @нік, потім побажання щодо книжки.
  * Після кожної нової учасниці (або виходу) пари перемішуються заново —
    адміни в будь-який момент бачать актуальний список командою /pairs.
  * CLOSE_AT (30.11 11:00) — реєстрацію закрито, список остаточний.
  * DRAW_AT  (30.11 12:00) — кожна учасниця отримує, для кого обирає книжку.
  * Ніхто не може отримати саму себе.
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

from telegram import BotCommand, BotCommandScopeChat, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

# ---------------------------------------------------------------------------
# Налаштування (змінні середовища або файл .env поруч із bot.py)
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
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Europe/Berlin"))


def parse_time(name: str, default: str) -> datetime:
    return datetime.strptime(os.environ.get(name, default), "%Y-%m-%d %H:%M").replace(
        tzinfo=TZ
    )


CLOSE_AT = parse_time("CLOSE_AT", "2026-11-30 11:00")  # закриття реєстрації
DRAW_AT = parse_time("DRAW_AT", "2026-11-30 12:00")  # розсилка пар

# Адміни: Telegram-ніки (з @ або без) та/або числові ID через кому
_admins_raw = [
    a.strip() for a in os.environ.get("ADMINS", "").split(",") if a.strip()
]
ADMIN_STATIC_IDS = {int(a) for a in _admins_raw if a.lstrip("-").isdigit()}
ADMIN_USERNAMES = {
    a.lstrip("@").lower() for a in _admins_raw if not a.lstrip("-").isdigit()
}

DATA_DIR = os.environ.get("DATA_DIR", ".")
DB_PATH = os.path.join(DATA_DIR, "santa.db")

MAX_NAME_LEN = 100
MAX_WISH_LEN = 1000

MONTHS = [
    "", "січня", "лютого", "березня", "квітня", "травня", "червня",
    "липня", "серпня", "вересня", "жовтня", "листопада", "грудня",
]

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("santa")

ANNOUNCE_LOCK = asyncio.Lock()


def human_time(dt: datetime) -> str:
    return f"{dt.day} {MONTHS[dt.month]} о {dt:%H:%M}"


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
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS meta (
                key   TEXT PRIMARY KEY,
                value TEXT
            );
            """
        )
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(admins)")]
        if "username" not in cols:
            conn.execute("ALTER TABLE admins ADD COLUMN username TEXT")


def get_meta(key: str) -> bool:
    with closing(db()) as conn:
        return conn.execute("SELECT 1 FROM meta WHERE key = ?", (key,)).fetchone() is not None


def set_meta(key: str) -> None:
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
            (key, datetime.now(TZ).isoformat()),
        )


def is_closed() -> bool:
    return get_meta("closed")


def is_announced() -> bool:
    return get_meta("announced")


def get_participant(user_id: int):
    with closing(db()) as conn:
        return conn.execute(
            "SELECT * FROM participants WHERE user_id = ?", (user_id,)
        ).fetchone()


def upsert_participant(user_id: int, username, **fields) -> None:
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO participants (user_id, username, step, created_at) "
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
        return conn.execute(
            "DELETE FROM participants WHERE user_id = ?", (user_id,)
        ).rowcount > 0


def registered_participants():
    """Учасниці, які хоч раз повністю заповнили анкету (ім'я + побажання)."""
    with closing(db()) as conn:
        return conn.execute(
            "SELECT * FROM participants WHERE name IS NOT NULL AND wish IS NOT NULL "
            "ORDER BY created_at"
        ).fetchall()


def unfinished_participants():
    with closing(db()) as conn:
        return conn.execute(
            "SELECT * FROM participants WHERE name IS NULL OR wish IS NULL"
        ).fetchall()


def get_assignment(giver_id: int):
    """Учасниця, для якої обирає книжку giver_id (або None)."""
    with closing(db()) as conn:
        return conn.execute(
            "SELECT p.* FROM pairs x JOIN participants p ON p.user_id = x.receiver_id "
            "WHERE x.giver_id = ?",
            (giver_id,),
        ).fetchone()


def all_pairs():
    with closing(db()) as conn:
        return conn.execute(
            "SELECT g.name AS g_name, g.username AS g_user, "
            "       r.name AS r_name, r.username AS r_user "
            "FROM pairs x "
            "JOIN participants g ON g.user_id = x.giver_id "
            "JOIN participants r ON r.user_id = x.receiver_id "
            "ORDER BY g.created_at"
        ).fetchall()


# ---------------------------------------------------------------------------
# Пари
# ---------------------------------------------------------------------------


def make_pairs(user_ids):
    """
    Перемішує учасниць в одне коло: кожна дарує наступній.
    Ніхто не отримує саму себе (за умови, що учасниць >= 2).
    """
    ids = list(user_ids)
    if len(ids) < 2:
        return []
    random.SystemRandom().shuffle(ids)
    return [(ids[i], ids[(i + 1) % len(ids)]) for i in range(len(ids))]


def reshuffle() -> None:
    """Генерує нові пари з усіх зареєстрованих. Лише до закриття реєстрації."""
    if is_closed():
        return
    pairs = make_pairs(p["user_id"] for p in registered_participants())
    with closing(db()) as conn, conn:
        conn.execute("DELETE FROM pairs")
        conn.executemany(
            "INSERT INTO pairs (giver_id, receiver_id) VALUES (?, ?)", pairs
        )
    log.info("Пари перемішано: %d учасниць", len(pairs))


# ---------------------------------------------------------------------------
# Адміни
# ---------------------------------------------------------------------------


def is_admin(user) -> bool:
    if user is None:
        return False
    if user.id in ADMIN_STATIC_IDS:
        return True
    return bool(user.username) and user.username.lower() in ADMIN_USERNAMES


def admin_chat_ids():
    """chat_id тих, хто зараз є в ADMINS (колишніх адмінів відкидаємо)."""
    with closing(db()) as conn:
        rows = conn.execute("SELECT user_id, username FROM admins").fetchall()
    stored = {
        r["user_id"]
        for r in rows
        if r["user_id"] in ADMIN_STATIC_IDS
        or (r["username"] or "").lower() in ADMIN_USERNAMES
    }
    return stored | ADMIN_STATIC_IDS


def former_admin_ids():
    with closing(db()) as conn:
        ids = {
            r["user_id"]
            for r in conn.execute("SELECT user_id FROM admins WHERE username IS NOT NULL")
        }
    return ids - admin_chat_ids()


PARTICIPANT_COMMANDS = [
    BotCommand("start", "Зареєструватися"),
    BotCommand("me", "Моя анкета"),
    BotCommand("edit", "Змінити анкету"),
    BotCommand("whom", "Для кого я обираю книжку"),
    BotCommand("leave", "Вийти з гри"),
    BotCommand("help", "Допомога"),
]
ADMIN_COMMANDS = [
    BotCommand("pairs", "👑 Хто кому дарує"),
    BotCommand("resend", "👑 Повторно надіслати пари"),
    BotCommand("reset", "👑 Очистити всі анкети"),
] + PARTICIPANT_COMMANDS


async def set_admin_menu(bot_, chat_id: int) -> None:
    """Показує адмінські команди в меню «/» саме цього адміна."""
    try:
        await bot_.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id))
    except TelegramError as e:
        log.warning("Не вдалося встановити меню адміна %s: %s", chat_id, e)


async def remember_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Запам'ятовує chat_id адмінів, щоб бот міг сам їм писати, і дає їм адмін-меню."""
    user = update.effective_user
    if is_admin(user):
        with closing(db()) as conn, conn:
            is_new = conn.execute(
                "INSERT OR IGNORE INTO admins (user_id, username) VALUES (?, ?)",
                (user.id, user.username),
            ).rowcount > 0
            conn.execute(
                "UPDATE admins SET username = ? WHERE user_id = ?",
                (user.username, user.id),
            )
        if is_new:
            await set_admin_menu(context.bot, user.id)


async def notify_admins(app: Application, text: str) -> None:
    for chat_id in admin_chat_ids():
        for chunk in split_message(text):
            try:
                await app.bot.send_message(chat_id, chunk, parse_mode=ParseMode.HTML)
            except TelegramError as e:
                log.warning("Не вдалося написати адміну %s: %s", chat_id, e)


def split_message(text: str, limit: int = 4000):
    chunks, current = [], ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = ""
        current += line + "\n"
    if current.strip():
        chunks.append(current)
    return chunks


def person(name, username) -> str:
    """Ім'я учасниці + її @нік з Telegram, якщо його ще немає в імені."""
    text = name or "—"
    if username and f"@{username}".lower() not in text.lower():
        text += f" (@{username})"
    return html.escape(text)


def pairs_text() -> str:
    pairs = all_pairs()
    if is_closed():
        status = "🔒 Реєстрацію закрито — список остаточний."
    else:
        status = (
            f"🟢 Реєстрація відкрита до {human_time(CLOSE_AT)}. "
            "З кожною новою учасницею пари перемішуються заново."
        )
    if not pairs:
        return (
            f"<b>🎁 Хто кому дарує</b>\n\nПоки що пар немає — потрібно щонайменше "
            f"2 учасниці (зараз: {len(registered_participants())}).\n\n{status}"
        )
    lines = [f"<b>🎁 Хто кому дарує ({len(pairs)}):</b>\n"]
    for i, p in enumerate(pairs, 1):
        lines.append(
            f"{i}. {person(p['g_name'], p['g_user'])} → "
            f"<b>{person(p['r_name'], p['r_user'])}</b>"
        )
    lines.append(f"\n{status}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Закриття реєстрації і розсилка
# ---------------------------------------------------------------------------


def assignment_text(receiver) -> str:
    return (
        f"Твоя учасниця для Secret Santa -💫 {html.escape(receiver['name'])} 💫\n\n"
        "Її книжкові побажання:\n"
        f"{html.escape(receiver['wish'])} 📚\n\n"
        "Підготуй подарунок і гарно його запакуй 🎀  Сподіваємося, її побажання "
        "допоможуть знайти саме ту ✨\n\n"
        "Замовити можна на Knygoman. Промокод KULTERA дає знижку 5%.\n\n"
        "Якщо не зможеш прийти на обмін, напиши @gospodi6 або @alyona_saltykova: "
        "ми передамо твій подарунок, а твій передамо тобі пізніше."
    )


async def close_registration(app: Application) -> None:
    if is_closed():
        return
    set_meta("closed")
    log.info("Реєстрацію закрито")

    await notify_admins(
        app,
        "🔒 <b>Реєстрацію закрито!</b>\n"
        f"О {DRAW_AT:%H:%M} учасниці отримають свої пари.\n\n" + pairs_text(),
    )
    admins = admin_chat_ids()
    for p in unfinished_participants():
        if p["user_id"] in admins:
            continue  # адмін, який не бере участі, — не турбуємо
        try:
            await app.bot.send_message(
                p["user_id"],
                "На жаль, реєстрацію вже закрито, а твою анкету не було "
                "завершено 😔 Звернись до організаторок клубу KULTERA.",
            )
        except TelegramError:
            pass


async def send_assignments(app: Application):
    """Надсилає пари всім, кому ще не надіслано. Повертає (к-сть, невдалі)."""
    with closing(db()) as conn:
        rows = conn.execute("SELECT giver_id FROM pairs WHERE notified = 0").fetchall()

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


async def announce(app: Application) -> None:
    async with ANNOUNCE_LOCK:
        if is_announced():
            return
        await close_registration(app)
        set_meta("announced")

    total = len(all_pairs())
    if total == 0:
        await notify_admins(
            app, "⚠️ Розсилки не було: зареєструвалось менше 2 учасниць."
        )
        return

    sent, failed = await send_assignments(app)
    report = f"✅ <b>Пари розіслано!</b>\nУчасниць: {total}, надіслано: {sent}"
    if failed:
        report += (
            "\n\n⚠️ Не вдалося надіслати (заблокували бота): "
            + html.escape(", ".join(failed))
            + "\nЯк тільки вони напишуть боту /start — отримають свою пару. "
            "Або спробуй /resend."
        )
    await notify_admins(app, report)


async def job_close(context: ContextTypes.DEFAULT_TYPE) -> None:
    await close_registration(context.application)


async def job_announce(context: ContextTypes.DEFAULT_TYPE) -> None:
    await announce(context.application)


# ---------------------------------------------------------------------------
# Хендлери для учасниць
# ---------------------------------------------------------------------------

START_TEXT = (
    "Привіт! 🎄📚\n"
    "Раді, що ти з нами на KULTERA Secret Santa - нашому книжковому обміні ✨\n\n"
    "Спершу познайомимося: напиши, будь ласка, як до тебе звертатися, "
    "і свій @нік у Telegram.\n\n"
    f"{human_time(DRAW_AT)} ми розподілимо учасниць і напишемо тобі, "
    "для кого ти обиратимеш книжку 🎁"
)

WISH_PROMPT = (
    "Супер, {name}, ти в грі! 🎄📚\n\n"
    "Щоб твоєму Таємному Санті було легше обрати для тебе книжку, напиши "
    "кілька слів про свої вподобання: які жанри й автори любиш, що хотіла б "
    "прочитати, а що вже маєш або точно не хочеш отримати.\n\n"
    "Книжку обиратимемо українською 💛"
)

DONE_TEXT = (
    "Дякую, записали твої побажання! 💛\n\n"
    "Коли отримаєш ім’я своєї учасниці, обери для неї книжку українською. "
    "Замовити можна на Knygoman ( https://knygoman.com/) — промокод KULTERA "
    "дає знижку 5% 📚🎁"
)


def display_name(text: str) -> str:
    """'Оля @olya_reads' -> 'Оля' (для звертання)."""
    words = [w for w in text.split() if not w.startswith("@")]
    name = " ".join(words).strip(" ,;-–—")
    return name or text


def profile_text(p) -> str:
    return (
        f"👤 {html.escape(p['name'] or '—')}\n"
        f"📚 <i>{html.escape(p['wish'] or '—')}</i>"
    )


def admin_hint(user) -> str:
    return "\n\n👑 Ти адмін: /pairs — хто кому дарує" if is_admin(user) else ""


async def reply_closed(update: Update) -> None:
    """Відповідь будь-кому після закриття реєстрації."""
    user = update.effective_user
    if is_announced():
        receiver = get_assignment(user.id)
        if receiver:
            await update.message.reply_html(assignment_text(receiver))
            with closing(db()) as conn, conn:
                conn.execute(
                    "UPDATE pairs SET notified = 1 WHERE giver_id = ?", (user.id,)
                )
            return
    elif get_assignment(user.id):
        await update.message.reply_text(
            "Реєстрацію закрито ✨ "
            f"{human_time(DRAW_AT)} я напишу, для кого ти обиратимеш книжку 🎁"
            + admin_hint(user)
        )
        return
    await update.message.reply_text(
        "На жаль, реєстрацію вже закрито 😔 "
        "Якщо це помилка — звернись до організаторок клубу KULTERA." + admin_hint(user)
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_closed():
        await reply_closed(update)
        return
    user = update.effective_user
    p = get_participant(user.id)
    if p and p["step"] == "done":
        await update.message.reply_html(
            "Ти вже зареєстрована ✨\n\n"
            f"{profile_text(p)}\n\n"
            f"{human_time(DRAW_AT)} я напишу, для кого ти обиратимеш книжку 🎁\n"
            "Змінити анкету: /edit" + admin_hint(user)
        )
        return
    upsert_participant(user.id, user.username, step="name")
    await update.message.reply_text(START_TEXT)


async def cmd_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_closed():
        await update.message.reply_text("Реєстрацію закрито, анкету змінити вже не можна 🙈")
        return
    user = update.effective_user
    upsert_participant(user.id, user.username, step="name")
    await update.message.reply_text(
        "Добре, заповнимо заново ✍️\n"
        "Напиши, як до тебе звертатися, і свій @нік у Telegram."
    )


async def cmd_me(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    p = get_participant(update.effective_user.id)
    if not p or not p["wish"]:
        await update.message.reply_text("Ти ще не завершила реєстрацію. Натисни /start 🙂")
        return
    extra = "" if is_closed() else "\n\nЗмінити: /edit"
    await update.message.reply_html(f"Твоя анкета:\n\n{profile_text(p)}{extra}")


async def cmd_whom(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_announced():
        await update.message.reply_text(
            f"Ще трохи терпіння ⏳ {human_time(DRAW_AT)} я напишу, "
            "для кого ти обиратимеш книжку 🎁"
        )
        return
    await reply_closed(update)


async def cmd_leave(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_closed():
        await update.message.reply_text(
            "Реєстрацію вже закрито — тебе вже хтось чекає 🎁 "
            "Якщо щось трапилось, напиши організаторкам."
        )
        return
    if delete_participant(update.effective_user.id):
        reshuffle()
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
        "/whom — для кого я обираю книжку\n"
        "/leave — вийти з гри\n\n"
        f"Реєстрація до: <b>{human_time(CLOSE_AT)}</b>\n"
        f"Розподіл: <b>{human_time(DRAW_AT)}</b>"
    )
    if is_admin(update.effective_user):
        text += (
            "\n\n👑 <b>Для адмінів:</b>\n"
            "/pairs — хто кому дарує\n"
            "/resend — повторно надіслати пари тим, кому не дійшло\n"
            "/reset — очистити всі анкети (для тестів)"
        )
    await update.message.reply_html(text)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_closed():
        await reply_closed(update)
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
                f"Напиши, будь ласка, ім'я і @нік (до {MAX_NAME_LEN} символів)."
            )
            return
        upsert_participant(user.id, user.username, name=text, step="wish")
        await update.message.reply_text(WISH_PROMPT.format(name=display_name(text)))
        return

    if p["step"] == "wish":
        if not text or len(text) > MAX_WISH_LEN:
            await update.message.reply_text(
                f"Напиши, будь ласка, побажання (до {MAX_WISH_LEN} символів)."
            )
            return
        is_new = p["wish"] is None
        upsert_participant(user.id, user.username, wish=text, step="done")
        if is_new:
            reshuffle()
        await update.message.reply_text(DONE_TEXT)
        return

    await update.message.reply_text(
        "Ти вже зареєстрована ✨ Анкета: /me · Змінити: /edit"
    )


# ---------------------------------------------------------------------------
# Адмін-команди
# ---------------------------------------------------------------------------


def admin_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not is_admin(update.effective_user):
            await update.message.reply_text("Ця команда лише для адмінів 🙂")
            return
        return await func(update, context)

    return wrapper


@admin_only
async def cmd_pairs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    for chunk in split_message(pairs_text()):
        await update.message.reply_html(chunk)


@admin_only
async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Повністю очищає анкети, пари і статус закриття/розсилки (для тестів)."""
    if not context.args or context.args[0].lower() not in ("так", "yes"):
        await update.message.reply_html(
            f"⚠️ Це видалить <b>усі анкети ({len(registered_participants())})</b> "
            "і пари без можливості відновлення, а реєстрація знову відкриється.\n\n"
            "Якщо впевнений — надішли <code>/reset так</code>"
        )
        return
    with closing(db()) as conn, conn:
        conn.execute("DELETE FROM pairs")
        conn.execute("DELETE FROM participants")
        conn.execute("DELETE FROM meta")
    schedule_jobs(context.application)
    log.info("База очищена адміном %s", update.effective_user.id)
    await update.message.reply_text("🧹 Готово: усі анкети й пари видалено.")


@admin_only
async def cmd_resend(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_announced():
        await update.message.reply_text(
            f"Пари ще не розсилались — це станеться {human_time(DRAW_AT)}."
        )
        return
    sent, failed = await send_assignments(context.application)
    msg = f"Надіслано повторно: {sent}"
    if failed:
        msg += "\nВсе ще не вдалося: " + ", ".join(failed)
    await update.message.reply_text(msg)


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    nick = f"@{html.escape(user.username)}" if user.username else "немає"
    await update.message.reply_html(
        f"Твій Telegram ID: <code>{user.id}</code>\n"
        f"Нік: {nick}\n"
        f"Адмін: {'так 👑' if is_admin(user) else 'ні'}"
    )


# ---------------------------------------------------------------------------
# Запуск
# ---------------------------------------------------------------------------


def schedule_jobs(app: Application) -> None:
    """(Пере)ставить у розклад закриття реєстрації і розсилку, якщо вони ще попереду."""
    now = datetime.now(TZ)
    for name in ("close", "announce"):
        for job in app.job_queue.get_jobs_by_name(name):
            job.schedule_removal()
    if now < CLOSE_AT:
        app.job_queue.run_once(job_close, when=CLOSE_AT, name="close")
    if now < DRAW_AT:
        app.job_queue.run_once(job_announce, when=DRAW_AT, name="announce")


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands(PARTICIPANT_COMMANDS)
    for chat_id in admin_chat_ids():
        await set_admin_menu(app.bot, chat_id)
    for chat_id in former_admin_ids():  # прибрали з ADMINS — прибираємо й меню
        try:
            await app.bot.delete_my_commands(scope=BotCommandScopeChat(chat_id))
        except TelegramError:
            pass
        with closing(db()) as conn, conn:
            conn.execute("DELETE FROM admins WHERE user_id = ?", (chat_id,))

    now = datetime.now(TZ)
    # Якщо бот був вимкнений у потрібний момент — надолужуємо одразу
    if now >= CLOSE_AT:
        await close_registration(app)
    if now >= DRAW_AT:
        if is_announced():
            await send_assignments(app)  # дісилаємо тим, кому не дійшло
        else:
            await announce(app)

    schedule_jobs(app)
    log.info(
        "Закриття реєстрації: %s, розсилка: %s (%s)",
        CLOSE_AT.strftime("%d.%m %H:%M"),
        DRAW_AT.strftime("%d.%m %H:%M"),
        TZ.key,
    )


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Не задано BOT_TOKEN")
    if not (ADMIN_STATIC_IDS or ADMIN_USERNAMES):
        log.warning("ADMINS не задано — команда /pairs нікому не доступна")

    init_db()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    private = filters.ChatType.PRIVATE
    app.add_handler(TypeHandler(Update, remember_admin), group=-1)
    for name, handler in [
        ("start", cmd_start),
        ("edit", cmd_edit),
        ("me", cmd_me),
        ("whom", cmd_whom),
        ("leave", cmd_leave),
        ("help", cmd_help),
        ("myid", cmd_myid),
        ("pairs", cmd_pairs),
        ("resend", cmd_resend),
        ("reset", cmd_reset),
    ]:
        app.add_handler(CommandHandler(name, handler, filters=private))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, on_text))

    log.info("Бот запущено")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
