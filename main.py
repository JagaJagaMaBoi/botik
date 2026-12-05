from os import getenv
import asyncio
import html
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import (
    ADMINISTRATOR,
    IS_NOT_MEMBER,
    MEMBER,
    ChatMemberUpdatedFilter,
    Command,
    CommandObject,
    CommandStart,
)
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    User,
)

# ---------- НАСТРОЙКИ ----------
TOKEN = getenv("BOT_TOKEN")      # токен от @BotFather (никому не показывайте)
OWNER_ID = getenv("OWNER_ID")     # ваш Telegram ID (узнать: команда /myid у этого бота)
DB_PATH = "reports.db"
HINT_LIFETIME = 30       # сколько секунд в группе висит подсказка с кнопкой
PIN_PANEL = True         # закреплять сообщение с кнопкой (нужно право «Закрепление сообщений»)
ONLY_OWNER_CAN_ADD = True  # True: бот сам выходит из чатов, куда его добавили не вы
UTC_OFFSET_HOURS = 0     # сдвиг от UTC для времени в истории (например, 3 для Москвы)
PAGE_SIZE = 8            # сколько жалоб на странице в /history
# --------------------------------

logging.basicConfig(level=logging.INFO)
bot = Bot(token=TOKEN)
dp = Dispatcher()

BOT_USERNAME = "HranitelZakona"  # заполняется при старте

# Жалобы, которые сейчас оформляются: user_id -> данные сессии
# (при перезапуске бота незавершённые жалобы сбрасываются)
sessions: dict[int, dict] = {}

WELCOME = (
    "Привет! Я принимаю жалобы.\n\n"
    "Чтобы пожаловаться, нажмите кнопку «Подать жалобу» в чате "
    "или напишите в чате /report. Команда удалится, а я напишу вам сюда."
)


# ---------- БАЗА ДАННЫХ ----------
def db_connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    return db


def db_init() -> None:
    with closing(db_connect()) as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY);

            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,               -- 'report' или 'admin' (жалоба на модератора)
                reporter_id INTEGER NOT NULL,
                reporter_name TEXT NOT NULL,
                reporter_username TEXT,
                chat_id INTEGER NOT NULL,
                chat_title TEXT NOT NULL,
                target_id INTEGER,                -- на какого модератора (если известно)
                target_name TEXT,
                target_username TEXT,
                ref_id INTEGER,                   -- номер исходной жалобы (если это обжалование)
                status TEXT NOT NULL DEFAULT 'new',   -- new / in_review / rejected / closed
                handler_id INTEGER,
                handler_name TEXT,
                handler_username TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                handled_at TEXT,
                closed_at TEXT,
                closed_by INTEGER
            );

            CREATE TABLE IF NOT EXISTS report_messages (
                report_id INTEGER NOT NULL,
                admin_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS evidence (
                report_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                kind TEXT NOT NULL,               -- text / photo / video / document / ... / other
                text TEXT,                        -- текст сообщения или подпись к файлу
                file_id TEXT                      -- по нему вложение отправляется повторно
            );
            """
        )
        # Миграция для базы, созданной предыдущей версией бота
        columns = {row["name"] for row in db.execute("PRAGMA table_info(reports)")}
        for name, ddl in (("closed_at", "TEXT"), ("closed_by", "INTEGER")):
            if name not in columns:
                db.execute(f"ALTER TABLE reports ADD COLUMN {name} {ddl}")
        db.commit()


def get_admins() -> set[int]:
    with closing(db_connect()) as db:
        return {row["user_id"] for row in db.execute("SELECT user_id FROM admins")}


def add_admin(user_id: int) -> None:
    with closing(db_connect()) as db:
        db.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (user_id,))
        db.commit()


def remove_admin(user_id: int) -> bool:
    with closing(db_connect()) as db:
        cur = db.execute("DELETE FROM admins WHERE user_id = ?", (user_id,))
        db.commit()
        return cur.rowcount > 0


def create_report(
    kind: str,
    reporter: User,
    chat_id: int,
    chat_title: str,
    target: dict | None = None,
    ref_id: int | None = None,
) -> int:
    with closing(db_connect()) as db:
        cur = db.execute(
            """
            INSERT INTO reports (
                kind, reporter_id, reporter_name, reporter_username, chat_id, chat_title,
                target_id, target_name, target_username, ref_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                kind,
                reporter.id,
                reporter.full_name,
                reporter.username,
                chat_id,
                chat_title,
                target["id"] if target else None,
                target["name"] if target else None,
                target["username"] if target else None,
                ref_id,
            ),
        )
        db.commit()
        return cur.lastrowid


def get_report(report_id: int) -> sqlite3.Row | None:
    with closing(db_connect()) as db:
        return db.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()


def claim_report(report_id: int, status: str, handler: User) -> bool:
    """Закрепляет жалобу за модератором. True только для первого нажавшего."""
    with closing(db_connect()) as db:
        cur = db.execute(
            """
            UPDATE reports
            SET status = ?, handler_id = ?, handler_name = ?, handler_username = ?,
                handled_at = datetime('now')
            WHERE id = ? AND status = 'new'
            """,
            (status, handler.id, handler.full_name, handler.username, report_id),
        )
        db.commit()
        return cur.rowcount == 1


def save_report_message(report_id: int, admin_id: int, message_id: int) -> None:
    with closing(db_connect()) as db:
        db.execute(
            "INSERT INTO report_messages (report_id, admin_id, message_id) VALUES (?, ?, ?)",
            (report_id, admin_id, message_id),
        )
        db.commit()


def get_report_messages(report_id: int) -> list[tuple[int, int]]:
    with closing(db_connect()) as db:
        rows = db.execute(
            "SELECT admin_id, message_id FROM report_messages WHERE report_id = ?",
            (report_id,),
        ).fetchall()
        return [(r["admin_id"], r["message_id"]) for r in rows]


def close_report_in_db(report_id: int, closed_by: int) -> bool:
    """Закрывает жалобу, находящуюся на рассмотрении. True, если закрыта именно сейчас."""
    with closing(db_connect()) as db:
        cur = db.execute(
            """
            UPDATE reports
            SET status = 'closed', closed_at = datetime('now'), closed_by = ?
            WHERE id = ? AND status = 'in_review'
            """,
            (closed_by, report_id),
        )
        db.commit()
        return cur.rowcount == 1


def save_evidence(report_id: int, items: list[dict]) -> None:
    with closing(db_connect()) as db:
        db.executemany(
            "INSERT INTO evidence (report_id, position, kind, text, file_id) VALUES (?, ?, ?, ?, ?)",
            [(report_id, i, it["kind"], it["text"], it["file_id"]) for i, it in enumerate(items)],
        )
        db.commit()


def get_evidence(report_id: int) -> list[sqlite3.Row]:
    with closing(db_connect()) as db:
        return db.execute(
            "SELECT kind, text, file_id FROM evidence WHERE report_id = ? ORDER BY position",
            (report_id,),
        ).fetchall()


def list_reports(kind: str | None, limit: int, offset: int) -> tuple[list[sqlite3.Row], int]:
    """Страница истории (новые сверху) и общее число жалоб. kind=None: все."""
    where, params = ("WHERE kind = ?", (kind,)) if kind else ("", ())
    with closing(db_connect()) as db:
        total = db.execute(f"SELECT COUNT(*) FROM reports {where}", params).fetchone()[0]
        rows = db.execute(
            f"SELECT * FROM reports {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    return rows, total


# ---------- ВСПОМОГАТЕЛЬНОЕ ----------
def report_keyboard(kind: str = "report", allow_switch: bool = True) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="✅ Отправить", callback_data="report:send"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="report:cancel"),
        ]
    ]
    if allow_switch:
        if kind == "report":
            rows.append(
                [InlineKeyboardButton(text="⚠️ Это жалоба на модератора", callback_data="report:kind:admin")]
            )
        else:
            rows.append(
                [InlineKeyboardButton(text="↩️ Это обычная жалоба", callback_data="report:kind:report")]
            )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def review_keyboard(report_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Принять", callback_data=f"rev:accept:{report_id}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rev:reject:{report_id}"),
            ]
        ]
    )


def close_keyboard(report_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔒 Закрыть жалобу", callback_data=f"rev:close:{report_id}")]
        ]
    )


def admin_keyboard(report: sqlite3.Row, admin_id: int) -> InlineKeyboardMarkup | None:
    """Какие кнопки видит конкретный получатель под шапкой жалобы."""
    if report["status"] == "new":
        return review_keyboard(report["id"])
    if report["status"] == "in_review" and admin_id in (report["handler_id"], OWNER_ID):
        return close_keyboard(report["id"])
    return None


def person_html(user_id: int, name: str, username: str | None) -> str:
    text = f'<a href="tg://user?id={user_id}">{html.escape(name)}</a>'
    if username:
        text += f" (@{html.escape(username)})"
    return text + f" · ID <code>{user_id}</code>"


def render_header(r: sqlite3.Row) -> str:
    """Текст шапки жалобы для модераторов (обновляется после принятия/отклонения)."""
    if r["kind"] == "admin":
        text = f"⚠️ <b>Жалоба на модератора №{r['id']}</b>"
        if r["ref_id"]:
            text += f" (по жалобе №{r['ref_id']})"
        text += "\n"
        if r["target_id"]:
            text += f"На: {person_html(r['target_id'], r['target_name'], r['target_username'])}\n"
    else:
        text = f"🚨 <b>Жалоба №{r['id']}</b>\n"

    text += f"Чат: {html.escape(r['chat_title'])}\n"
    text += f"От: {person_html(r['reporter_id'], r['reporter_name'], r['reporter_username'])}"

    if r["status"] in ("in_review", "rejected", "closed"):
        handler = person_html(r["handler_id"], r["handler_name"], r["handler_username"])
        label = {
            "in_review": "✅ Принял в рассмотрение",
            "rejected": "❌ Отклонил",
            "closed": "🔒 Рассмотрел и закрыл",
        }[r["status"]]
        text += f"\n\n{label}: {handler}"
        if r["status"] == "closed" and r["closed_by"] == OWNER_ID and r["handler_id"] != OWNER_ID:
            text += "\n(закрыто владельцем бота)"
    return text


def recipients_for(report: sqlite3.Row) -> set[int]:
    """Кто видит жалобу. Жалобы на модераторов видит только владелец бота."""
    if report["kind"] == "admin":
        return {OWNER_ID}
    return get_admins() | {OWNER_ID}


def report_link(chat_id: int) -> str:
    return f"https://t.me/{BOT_USERNAME}?start=report_{chat_id}"


def report_button(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🚨 Подать жалобу", url=report_link(chat_id))]]
    )


async def delete_later(message: Message, delay: int) -> None:
    await asyncio.sleep(delay)
    try:
        await message.delete()
    except TelegramAPIError:
        pass


async def post_report_panel(chat_id: int) -> None:
    """Публикует в чате сообщение с кнопкой «Подать жалобу» (и закрепляет его)."""
    msg = await bot.send_message(
        chat_id,
        "Заметили нарушение? Нажмите кнопку ниже: бот откроется в личных сообщениях, "
        "и там можно отправить жалобу с доказательствами. "
        "Её увидят только модераторы.",
        reply_markup=report_button(chat_id),
    )
    if PIN_PANEL:
        try:
            await bot.pin_chat_message(chat_id, msg.message_id, disable_notification=True)
        except TelegramAPIError:
            logging.info("Нет права закреплять сообщения в чате %s", chat_id)


async def begin_report(user_id: int, chat_id: int, chat_title: str) -> None:
    """Пишет пользователю в личку и открывает сессию жалобы.

    Бросает TelegramForbiddenError, если пользователь ещё не запускал бота.
    """
    await bot.send_message(
        user_id,
        f"Жалоба по чату «{chat_title}».\n\n"
        "Отправьте сюда доказательства: текст, скриншоты, видео, файлы. "
        "Можно несколько сообщений. Когда закончите, нажмите «Отправить».\n\n"
        "Если жалоба на модератора, нажмите кнопку ниже: тогда её увидит только владелец бота.",
        reply_markup=report_keyboard("report", True),
    )
    sessions[user_id] = {
        "kind": "report",
        "chat_id": chat_id,
        "chat_title": chat_title,
        "target": None,
        "ref_id": None,
        "items": [],
        "last_group": None,
    }


# ---------- АРХИВ ДОКАЗАТЕЛЬСТВ И ИСТОРИЯ ----------
MEDIA_SENDERS = {
    "photo": "send_photo",
    "video": "send_video",
    "animation": "send_animation",
    "document": "send_document",
    "audio": "send_audio",
    "voice": "send_voice",
    "video_note": "send_video_note",
    "sticker": "send_sticker",
}

STATUS_LABELS = {
    "new": "🆕 новая",
    "in_review": "🔎 на рассмотрении",
    "rejected": "❌ отклонена",
    "closed": "🔒 закрыта",
}


def extract_evidence(m: Message) -> dict:
    """Что сохраняем в историю: тип сообщения, текст/подпись и file_id для повторной отправки."""
    kind, file_id = "other", None
    if m.text:
        kind = "text"
    elif m.photo:
        kind, file_id = "photo", m.photo[-1].file_id
    else:
        # animation раньше document: у GIF Telegram заполняет оба поля
        for attr in ("video", "animation", "document", "audio", "voice", "video_note", "sticker"):
            media = getattr(m, attr, None)
            if media:
                kind, file_id = attr, media.file_id
                break
    return {"msg_id": m.message_id, "kind": kind, "text": m.text or m.caption, "file_id": file_id}


async def send_evidence(chat_id: int, items: list[sqlite3.Row]) -> None:
    """Заново отправляет сохранённые доказательства: текст и вложения по file_id."""
    for it in items:
        kind, text, file_id = it["kind"], it["text"], it["file_id"]
        try:
            if kind == "text":
                await bot.send_message(chat_id, text, parse_mode=None)
            elif kind in MEDIA_SENDERS and file_id:
                kwargs = {kind: file_id}
                if text and kind not in ("sticker", "video_note"):
                    kwargs["caption"] = text
                    kwargs["parse_mode"] = None
                await getattr(bot, MEDIA_SENDERS[kind])(chat_id, **kwargs)
            else:
                await bot.send_message(
                    chat_id,
                    "[вложение такого типа в архиве не хранится: геолокация, контакт, опрос и т. п.]",
                )
        except TelegramAPIError:
            await bot.send_message(chat_id, f"[не удалось воспроизвести вложение: {kind}]")


def fmt_time(value: str | None) -> str:
    """Время из базы (UTC) -> строка с учётом UTC_OFFSET_HOURS."""
    if not value:
        return "—"
    local = datetime.fromisoformat(value) + timedelta(hours=UTC_OFFSET_HOURS)
    return local.strftime("%d.%m.%Y %H:%M")


def render_card(r: sqlite3.Row, attachments: int) -> str:
    """Полная карточка жалобы для владельца."""
    text = render_header(r)
    text += f"\n\nСтатус: {STATUS_LABELS[r['status']]}"
    text += f"\nПодана: {fmt_time(r['created_at'])}"
    if r["handled_at"]:
        text += f"\nРассмотрена: {fmt_time(r['handled_at'])}"
    if r["closed_at"]:
        text += f"\nЗакрыта: {fmt_time(r['closed_at'])}"
    text += f"\nВложений: {attachments}\nЧасовой пояс: UTC{UTC_OFFSET_HOURS:+d}"
    return text


def history_page(flt: str, page: int) -> tuple[str, InlineKeyboardMarkup | None]:
    """Страница списка жалоб. flt: 'all' или 'admin' (только жалобы на модераторов)."""
    kind = "admin" if flt == "admin" else None
    title = "Жалобы на модераторов" if kind else "История жалоб"
    _, total = list_reports(kind, 1, 0)
    if total == 0:
        return f"{title}: пока пусто.", None

    pages = -(-total // PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    rows, _ = list_reports(kind, PAGE_SIZE, page * PAGE_SIZE)

    entries = []
    for r in rows:
        icon = "⚠️" if r["kind"] == "admin" else "🚨"
        entry = f"{icon} <b>№{r['id']}</b> · {STATUS_LABELS[r['status']]} · {fmt_time(r['created_at'])}\n"
        entry += f"От: {html.escape(r['reporter_name'])} · {html.escape(r['chat_title'])}"
        if r["handler_name"]:
            entry += f"\nМодератор: {html.escape(r['handler_name'])}"
        entries.append(entry)

    text = (
        f"<b>{title}</b> · стр. {page + 1}/{pages} · всего {total}\n"
        f"Время: UTC{UTC_OFFSET_HOURS:+d}\n\n"
        + "\n\n".join(entries)
        + "\n\nНажмите на номер, чтобы открыть жалобу с содержанием."
    )

    buttons = [
        InlineKeyboardButton(text=f"№{r['id']}", callback_data=f"hist:o:{r['id']}") for r in rows
    ]
    keyboard = [buttons[i : i + 4] for i in range(0, len(buttons), 4)]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️ Новее", callback_data=f"hist:p:{flt}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="Старше ▶️", callback_data=f"hist:p:{flt}:{page + 1}"))
    if nav:
        keyboard.append(nav)
    return text, InlineKeyboardMarkup(inline_keyboard=keyboard)


def parse_id(command: CommandObject) -> int | None:
    arg = (command.args or "").strip()
    return int(arg) if arg.isdigit() else None


async def notify_reporter(report: sqlite3.Row) -> None:
    """Сообщает автору жалобы, что её приняли/отклонили и кто именно."""
    handler = person_html(report["handler_id"], report["handler_name"], report["handler_username"])
    what = "Жалоба на модератора" if report["kind"] == "admin" else "Жалоба"
    title = f"<b>{what} №{report['id']}</b> по чату «{html.escape(report['chat_title'])}»"

    if report["status"] == "in_review":
        text = f"✅ {title} принята на рассмотрение.\nРассматривает: {handler}"
    elif report["status"] == "closed":
        text = f"🔒 {title} закрыта.\nРассматривал: {handler}"
    else:
        text = f"❌ {title} отклонена.\nРассмотрел: {handler}"

    keyboard = None
    # Обжаловать можно действия модератора. Если жалобу рассмотрел сам владелец,
    # выше него никого нет, поэтому кнопку не показываем.
    if report["kind"] == "report" and report["handler_id"] != OWNER_ID:
        text += (
            "\n\nЕсли модератор, по вашему мнению, нарушил правила, вы можете пожаловаться "
            "на него. Такую жалобу увидит только владелец бота."
        )
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="⚠️ Пожаловаться на модератора",
                        callback_data=f"rev:appeal:{report['id']}",
                    )
                ]
            ]
        )

    try:
        await bot.send_message(report["reporter_id"], text, parse_mode="HTML", reply_markup=keyboard)
    except TelegramAPIError:
        # Автор заблокировал бота: предупреждаем модератора, чтобы он знал
        try:
            await bot.send_message(
                report["handler_id"],
                f"Не удалось уведомить автора жалобы №{report['id']}: он заблокировал бота.",
            )
        except TelegramAPIError:
            pass


async def refresh_headers(report: sqlite3.Row) -> None:
    """Обновляет сообщение с жалобой у всех получателей (текст и кнопки под каждого)."""
    text = render_header(report)
    for admin_id, message_id in get_report_messages(report["id"]):
        try:
            await bot.edit_message_text(
                text,
                chat_id=admin_id,
                message_id=message_id,
                parse_mode="HTML",
                reply_markup=admin_keyboard(report, admin_id),
            )
        except TelegramAPIError:
            pass


async def show_report(chat_id: int, report_id: int) -> None:
    """Показывает владельцу карточку жалобы и сохранённые доказательства."""
    report = get_report(report_id)
    if report is None:
        await bot.send_message(chat_id, f"Жалобы №{report_id} нет.")
        return
    evidence = get_evidence(report_id)
    await bot.send_message(chat_id, render_card(report, len(evidence)), parse_mode="HTML")
    if evidence:
        await send_evidence(chat_id, evidence)
    else:
        await bot.send_message(chat_id, "Содержание не сохранено: жалоба создана до появления истории.")


# ---------- /report В ГРУППЕ ----------
@dp.message(Command("report"), F.chat.type.in_({"group", "supergroup"}))
async def report_in_group(message: Message) -> None:
    user, chat = message.from_user, message.chat

    # Сразу удаляем команду (боту нужно право «Удаление сообщений»)
    try:
        await message.delete()
    except TelegramAPIError:
        logging.warning(
            "Не удалось удалить сообщение в чате %s: выдайте боту право удалять сообщения",
            chat.id,
        )

    if user is None:  # анонимный админ — написать в личку некому
        return

    try:
        await begin_report(user.id, chat.id, chat.title or "без названия")
    except TelegramForbiddenError:
        # Telegram не даёт боту писать первым тем, кто его не запускал.
        # Показываем кнопку и через пару секунд убираем сообщение.
        hint = await bot.send_message(
            chat.id,
            "Чтобы подать жалобу, нажмите кнопку и запустите бота.",
            reply_markup=report_button(chat.id),
        )
        asyncio.create_task(delete_later(hint, HINT_LIFETIME))


# ---------- БОТА ДОБАВИЛИ В ЧАТ ----------
@dp.my_chat_member(
    ChatMemberUpdatedFilter(member_status_changed=IS_NOT_MEMBER >> (MEMBER | ADMINISTRATOR)),
    F.chat.type.in_({"group", "supergroup"}),
)
async def bot_added_to_chat(event: ChatMemberUpdated) -> None:
    if ONLY_OWNER_CAN_ADD and event.from_user.id != OWNER_ID:
        await bot.leave_chat(event.chat.id)
        return
    await post_report_panel(event.chat.id)


@dp.message(Command("panel"), F.chat.type.in_({"group", "supergroup"}))
async def panel_command(message: Message) -> None:
    """Повторно публикует сообщение с кнопкой (для админов чата и владельца бота)."""
    try:
        await message.delete()
    except TelegramAPIError:
        pass
    user = message.from_user
    if user is None:
        return
    if user.id != OWNER_ID:
        try:
            member = await bot.get_chat_member(message.chat.id, user.id)
        except TelegramAPIError:
            return
        if member.status not in ("creator", "administrator"):
            return
    await post_report_panel(message.chat.id)


# ---------- ЛИЧНЫЕ СООБЩЕНИЯ: /start, /myid ----------
@dp.message(CommandStart(deep_link=True), F.chat.type == "private")
async def start_with_link(message: Message, command: CommandObject) -> None:
    arg = command.args or ""
    if not arg.startswith("report_"):
        await message.answer(WELCOME)
        return
    try:
        chat_id = int(arg.removeprefix("report_"))
        chat = await bot.get_chat(chat_id)
        member = await bot.get_chat_member(chat_id, message.from_user.id)
    except (ValueError, TelegramAPIError):
        await message.answer("Не удалось найти чат. Напишите /report прямо в чате.")
        return
    if member.status in ("left", "kicked"):
        await message.answer("Вы не состоите в этом чате.")
        return
    await begin_report(message.from_user.id, chat_id, chat.title or "без названия")


@dp.message(CommandStart(), F.chat.type == "private")
async def start(message: Message) -> None:
    await message.answer(WELCOME)


@dp.message(Command("myid"), F.chat.type == "private")
async def my_id(message: Message) -> None:
    await message.answer(f"Ваш ID: {message.from_user.id}")


# ---------- КОМАНДЫ ВЛАДЕЛЬЦА ----------
owner_private = (F.chat.type == "private") & (F.from_user.id == OWNER_ID)


@dp.message(Command("addadmin"), owner_private)
async def cmd_addadmin(message: Message, command: CommandObject) -> None:
    user_id = parse_id(command)
    if user_id is None:
        await message.answer("Использование: /addadmin ID_пользователя")
        return
    add_admin(user_id)
    try:
        await bot.send_message(
            user_id, "Вас назначили модератором жалоб. Новые репорты будут приходить сюда."
        )
        await message.answer(f"Модератор {user_id} добавлен.")
    except TelegramAPIError:
        await message.answer(
            f"Модератор {user_id} добавлен, но написать ему не удалось. "
            "Пусть откроет бота и нажмёт /start, иначе жалобы не дойдут."
        )


@dp.message(Command("removeadmin"), owner_private)
async def cmd_removeadmin(message: Message, command: CommandObject) -> None:
    user_id = parse_id(command)
    if user_id is None:
        await message.answer("Использование: /removeadmin ID_пользователя")
        return
    if remove_admin(user_id):
        await message.answer(f"Модератор {user_id} удалён.")
    else:
        await message.answer("Такого модератора нет в списке.")


@dp.message(Command("admins"), owner_private)
async def cmd_admins(message: Message) -> None:
    admins = get_admins()
    if not admins:
        await message.answer("Модераторов пока нет. Жалобы приходят только вам.")
        return
    await message.answer("Модераторы:\n" + "\n".join(str(a) for a in sorted(admins)))


@dp.message(Command("history"), owner_private)
async def cmd_history(message: Message, command: CommandObject) -> None:
    """/history — список, /history 12 — одна жалоба, /history admins — жалобы на модераторов."""
    arg = (command.args or "").strip().lower()
    if arg.isdigit():
        await show_report(message.chat.id, int(arg))
        return
    flt = "admin" if arg in ("admin", "admins") else "all"
    text, keyboard = history_page(flt, 0)
    await message.answer(text, parse_mode="HTML", reply_markup=keyboard)


@dp.callback_query(F.data.startswith("hist:p:"))
async def history_nav(call: CallbackQuery) -> None:
    if call.from_user.id != OWNER_ID:
        await call.answer("Только для владельца бота.", show_alert=True)
        return
    _, _, flt, page = call.data.split(":")
    text, keyboard = history_page(flt, int(page))
    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
    except TelegramAPIError:
        pass
    await call.answer()


@dp.callback_query(F.data.startswith("hist:o:"))
async def history_open(call: CallbackQuery) -> None:
    if call.from_user.id != OWNER_ID:
        await call.answer("Только для владельца бота.", show_alert=True)
        return
    await call.answer()
    await show_report(call.message.chat.id, int(call.data.split(":")[2]))


# ---------- ОФОРМЛЕНИЕ ЖАЛОБЫ: КНОПКИ «ОТПРАВИТЬ» / «ОТМЕНА» / ТИП ----------
@dp.callback_query(F.data == "report:cancel")
async def cancel_report(call: CallbackQuery) -> None:
    sessions.pop(call.from_user.id, None)
    await call.message.edit_text("Жалоба отменена.")
    await call.answer()


@dp.callback_query(F.data.startswith("report:kind:"))
async def switch_kind(call: CallbackQuery) -> None:
    session = sessions.get(call.from_user.id)
    if not session:
        await call.answer("Жалоба уже закрыта. Начните заново.", show_alert=True)
        return
    if session["ref_id"] is not None:
        await call.answer("Эта жалоба уже оформлена на модератора.", show_alert=True)
        return

    kind = call.data.split(":")[2]
    session["kind"] = "admin" if kind == "admin" else "report"
    if session["kind"] == "admin":
        note = "Теперь это жалоба на модератора. Её увидит только владелец бота. Укажите в тексте, на кого именно."
    else:
        note = "Теперь это обычная жалоба. Её увидят модераторы."
    await call.answer(note, show_alert=True)
    try:
        await call.message.edit_reply_markup(reply_markup=report_keyboard(session["kind"], True))
    except TelegramAPIError:
        pass


@dp.callback_query(F.data == "report:send")
async def send_report(call: CallbackQuery) -> None:
    user = call.from_user
    session = sessions.get(user.id)
    if not session:
        await call.answer("Жалоба уже закрыта. Начните заново.", show_alert=True)
        return
    if not session["items"]:
        await call.answer("Сначала отправьте доказательства.", show_alert=True)
        return

    sessions.pop(user.id, None)  # чтобы повторное нажатие не создало дубль
    await call.answer()

    report_id = create_report(
        session["kind"],
        user,
        session["chat_id"],
        session["chat_title"],
        session["target"],
        session["ref_id"],
    )
    save_evidence(report_id, session["items"])  # архив для /history
    report = get_report(report_id)
    header = render_header(report)

    delivered = 0
    for admin_id in recipients_for(report):
        try:
            sent = await bot.send_message(
                admin_id, header, parse_mode="HTML", reply_markup=review_keyboard(report_id)
            )
            save_report_message(report_id, admin_id, sent.message_id)
            for item in session["items"]:
                await bot.copy_message(admin_id, from_chat_id=user.id, message_id=item["msg_id"])
            delivered += 1
        except TelegramAPIError as e:
            logging.warning("Не доставлено %s: %s", admin_id, e)

    if not delivered:
        await call.message.edit_text(
            f"⚠️ Не удалось доставить жалобу №{report_id}. Сообщите владельцу бота."
        )
    elif session["kind"] == "admin":
        await call.message.edit_text(
            f"✅ Жалоба на модератора №{report_id} отправлена владельцу бота. "
            "Вы получите уведомление, когда её рассмотрят."
        )
    else:
        await call.message.edit_text(
            f"✅ Жалоба №{report_id} отправлена модераторам. "
            "Вы получите уведомление, когда её возьмут в рассмотрение. Спасибо!"
        )


# ---------- КНОПКИ МОДЕРАТОРА: «ПРИНЯТЬ» / «ОТКЛОНИТЬ» ----------
@dp.callback_query(F.data.startswith("rev:accept:") | F.data.startswith("rev:reject:"))
async def review_report(call: CallbackQuery) -> None:
    _, action, raw_id = call.data.split(":")
    report_id = int(raw_id)
    report = get_report(report_id)
    if report is None or call.from_user.id not in recipients_for(report):
        await call.answer("Нет доступа к этой жалобе.", show_alert=True)
        return

    status = "in_review" if action == "accept" else "rejected"
    if not claim_report(report_id, status, call.from_user):
        await call.answer("Эту жалобу уже обработал другой модератор.", show_alert=True)
        return
    await call.answer("Готово.")

    report = get_report(report_id)

    # У всех получателей обновляем сообщение: видно, кто взял жалобу. Кнопка
    # «Закрыть жалобу» остаётся только у принявшего модератора и у владельца.
    await refresh_headers(report)
    await notify_reporter(report)


@dp.callback_query(F.data.startswith("rev:close:"))
async def close_report(call: CallbackQuery) -> None:
    report_id = int(call.data.split(":")[2])
    report = get_report(report_id)
    if report is None:
        await call.answer("Жалоба не найдена.", show_alert=True)
        return
    if call.from_user.id not in (report["handler_id"], OWNER_ID):
        await call.answer("Закрыть жалобу может только модератор, который её принял.", show_alert=True)
        return
    if not close_report_in_db(report_id, call.from_user.id):
        await call.answer("Жалоба уже закрыта или не находится на рассмотрении.", show_alert=True)
        return
    await call.answer("Жалоба закрыта.")

    report = get_report(report_id)
    await refresh_headers(report)
    await notify_reporter(report)


# ---------- ЖАЛОБА НА МОДЕРАТОРА ПОСЛЕ РЕШЕНИЯ ----------
@dp.callback_query(F.data.startswith("rev:appeal:"))
async def appeal_to_owner(call: CallbackQuery) -> None:
    user = call.from_user
    report_id = int(call.data.split(":")[2])
    report = get_report(report_id)
    if (
        report is None
        or report["reporter_id"] != user.id
        or report["kind"] != "report"
        or not report["handler_id"]
    ):
        await call.answer("Недоступно.", show_alert=True)
        return
    if report["handler_id"] == OWNER_ID:
        await call.answer(
            "Жалобу рассмотрел владелец бота: пожаловаться на него здесь нельзя.", show_alert=True
        )
        return

    await call.answer()
    sessions[user.id] = {
        "kind": "admin",
        "chat_id": report["chat_id"],
        "chat_title": report["chat_title"],
        "target": {
            "id": report["handler_id"],
            "name": report["handler_name"],
            "username": report["handler_username"],
        },
        "ref_id": report_id,
        "items": [],
        "last_group": None,
    }
    await bot.send_message(
        user.id,
        f"Жалоба на модератора {report['handler_name']} по вашей жалобе №{report_id}.\n\n"
        "Опишите, что именно было нарушено, и приложите доказательства. "
        "Жалобу увидит только владелец бота. Когда закончите, нажмите «Отправить».",
        reply_markup=report_keyboard("admin", False),
    )


# ---------- СБОР ДОКАЗАТЕЛЬСТВ ----------
@dp.message(F.chat.type == "private", lambda m: m.from_user and m.from_user.id in sessions)
async def collect_evidence(message: Message) -> None:
    session = sessions[message.from_user.id]
    session["items"].append(extract_evidence(message))

    # Альбом приходит как несколько сообщений — отвечаем один раз на весь альбом
    group = message.media_group_id
    if group and group == session["last_group"]:
        return
    session["last_group"] = group
    await message.reply(
        "📎 Принято. Добавьте ещё или нажмите «Отправить».",
        reply_markup=report_keyboard(session["kind"], session["ref_id"] is None),
    )


@dp.message(F.chat.type == "private")
async def fallback(message: Message) -> None:
    await message.answer(WELCOME)


# ---------- ЗАПУСК ----------
async def main() -> None:
    global BOT_USERNAME
    db_init()
    BOT_USERNAME = (await bot.me()).username
    logging.info("Бот запущен: @%s", BOT_USERNAME)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())