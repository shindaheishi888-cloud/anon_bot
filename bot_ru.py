import os
import re
import json
import time
import html
import hashlib
import sqlite3
import logging
import threading
from datetime import datetime, timezone

import telebot
from telebot import types
from flask import Flask, request

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Kyiv")
except Exception:  # tzdata не установлен
    TZ = timezone.utc

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("anonbot")

# ───────────────────────── Настройки (переменные окружения) ─────────────────────────
TOKEN = os.environ["BOT_TOKEN"].strip()
ADMIN_CHAT_ID = int(os.environ["ADMIN_CHAT_ID"])            # скрытая группа (или канал) управления
PUBLIC_CHANNEL_ID = int(os.environ["PUBLIC_CHANNEL_ID"])    # публичный канал
ADMIN_IDS = {int(x) for x in (os.environ.get("ADMIN_IDS") or "").replace(" ", "").split(",") if x}
PORT = int(os.environ.get("PORT") or 10000)
FOOTER = os.environ.get("POST_FOOTER") or ""                # подпись под каждым постом (необязательно)
COOLDOWN_SEC = int(os.environ.get("COOLDOWN_SEC") or 30)

# База данных: если задан DATABASE_URL — используем Postgres (Neon), иначе локальный файл SQLite
DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
DB_PATH = os.environ.get("DB_PATH") or "bot.db"
PG = bool(DATABASE_URL)

# Адрес сервиса для webhook. На Render переменная RENDER_EXTERNAL_URL появляется автоматически.
WEBHOOK_BASE = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
WEBHOOK_SECRET = hashlib.sha256(TOKEN.encode()).hexdigest()[:32]

MAX_TEXT = 3500      # лимит текста для текстовых постов
MAX_CAPTION = 700    # лимит подписи для фото/видео/альбома (лимит Telegram 1024, часть уходит на подпись FOOTER)
ALBUM_WAIT = 1.5     # сколько секунд ждём остальные файлы альбома

DURS = {
    "1h": ("1 час", 3600),
    "1d": ("1 день", 86400),
    "7d": ("7 дней", 7 * 86400),
    "30d": ("30 дней", 30 * 86400),
    "perm": ("Навсегда", None),
}
REASONS = ["Спам / реклама", "Оскорбления", "Недопустимый контент", "Нарушение правил"]

bot = telebot.TeleBot(TOKEN, parse_mode=None, threaded=True)
esc = html.escape

# ───────────────────────── База данных (Postgres или SQLite) ─────────────────────────
if PG:
    import psycopg2
    import psycopg2.extras

    DB_ERRORS = (psycopg2.OperationalError, psycopg2.InterfaceError)

    def _connect():
        c = psycopg2.connect(
            DATABASE_URL,
            cursor_factory=psycopg2.extras.RealDictCursor,
            connect_timeout=20,
        )
        c.autocommit = True
        return c
else:
    DB_ERRORS = ()

    def _connect():
        c = sqlite3.connect(DB_PATH, check_same_thread=False)
        c.row_factory = sqlite3.Row
        return c


_conn = _connect()
_lock = threading.Lock()


def _run(sql, args=(), mode="write"):
    """mode: all | one | write | insert (insert возвращает id новой строки).
    В SQL пишем плейсхолдеры '?', для Postgres они заменяются на '%s'.
    Если соединение с БД оборвалось (Neon засыпает), переподключаемся и повторяем."""
    global _conn
    with _lock:
        for attempt in (1, 2):
            try:
                if PG:
                    q = sql.replace("?", "%s")
                    if mode == "insert":
                        q += " RETURNING id"
                    with _conn.cursor() as cur:
                        cur.execute(q, args)
                        if mode == "all":
                            return cur.fetchall()
                        if mode == "one":
                            return cur.fetchone()
                        if mode == "insert":
                            return cur.fetchone()["id"]
                        return None
                cur = _conn.execute(sql, args)
                if mode == "all":
                    return cur.fetchall()
                if mode == "one":
                    return cur.fetchone()
                _conn.commit()
                return cur.lastrowid if mode == "insert" else None
            except DB_ERRORS:
                if attempt == 2:
                    raise
                log.warning("Соединение с БД потеряно, переподключаюсь")
                try:
                    _conn.close()
                except Exception:
                    pass
                _conn = _connect()


def fetch(sql, args=(), one=False):
    return _run(sql, args, "one" if one else "all")


def execute(sql, args=()):
    return _run(sql, args, "write")


def insert_id(sql, args=()):
    return _run(sql, args, "insert")


def init_db():
    pk = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
    schema = f"""
    CREATE TABLE IF NOT EXISTS posts(
        id {pk},
        user_id BIGINT NOT NULL,
        username TEXT,
        first_name TEXT,
        ctype TEXT NOT NULL,
        file_id TEXT,
        text TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        admin_msg_id BIGINT,
        public_msg_id BIGINT,
        items TEXT,
        public_ids TEXT,
        created_at BIGINT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS bans(
        user_id BIGINT PRIMARY KEY,
        reason TEXT,
        until BIGINT,
        banned_at BIGINT NOT NULL,
        banned_by BIGINT
    );
    """
    with _lock:
        if PG:
            with _conn.cursor() as cur:
                cur.execute(schema)
        else:
            _conn.executescript(schema)
            # для старых файлов bot.db без новых колонок
            for col in ("items TEXT", "public_ids TEXT"):
                try:
                    _conn.execute(f"ALTER TABLE posts ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass
            _conn.commit()


# ───────────────────────── Вспомогательные функции ─────────────────────────
def now():
    return int(time.time())


def fmt_until(ts):
    if ts is None:
        return "навсегда"
    return datetime.fromtimestamp(ts, TZ).strftime("до %d.%m.%Y %H:%M")


def active_ban(uid):
    b = fetch("SELECT * FROM bans WHERE user_id=?", (uid,), one=True)
    if not b:
        return None
    if b["until"] is not None and b["until"] <= now():
        execute("DELETE FROM bans WHERE user_id=?", (uid,))
        return None
    return b


def apply_ban(uid, seconds, reason, by):
    until = None if seconds is None else now() + seconds
    execute(
        """INSERT INTO bans(user_id, reason, until, banned_at, banned_by) VALUES(?,?,?,?,?)
           ON CONFLICT(user_id) DO UPDATE SET
               reason=excluded.reason, until=excluded.until,
               banned_at=excluded.banned_at, banned_by=excluded.banned_by""",
        (uid, reason, until, now(), by),
    )
    notify(uid, f"🚫 Вы заблокированы {fmt_until(until)}.\nПричина: {reason}")


def remove_ban(uid):
    execute("DELETE FROM bans WHERE user_id=?", (uid,))
    notify(uid, "✅ Вы разблокированы. Можете снова отправлять предложения.")


def notify(uid, text):
    try:
        bot.send_message(uid, text)
    except Exception as e:
        log.warning("Не удалось написать пользователю %s: %s", uid, e)


def get_post(pid):
    return fetch("SELECT * FROM posts WHERE id=?", (pid,), one=True)


def is_admin_msg(m):
    return bool(m.from_user and m.from_user.id in ADMIN_IDS)


def parse_dur(s):
    """Возвращает (ok, seconds|None). Форматы: 30m, 2h, 7d, perm."""
    s = s.lower()
    if s in ("perm", "forever", "навсегда"):
        return True, None
    mt = re.fullmatch(r"(\d+)([mhd])", s)
    if not mt:
        return False, None
    n, unit = int(mt.group(1)), mt.group(2)
    return True, n * {"m": 60, "h": 3600, "d": 86400}[unit]


# ───────────────────────── Карточка в чате управления ─────────────────────────
STATUS_LABEL = {
    "pending": "⏳ ожидает",
    "published": "✅ опубликовано",
    "rejected": "❌ отклонено",
    "deleted": "🗑 удалено",
}


def card_text(p):
    author = f'<a href="tg://user?id={p["user_id"]}">{esc(p["first_name"] or "—")}</a>'
    uname = f'@{esc(p["username"])}' if p["username"] else "без username"
    head = (
        f"📨 <b>Предложка #{p['id']}</b> · {STATUS_LABEL.get(p['status'], p['status'])}\n"
        f"👤 {author} ({uname})\n"
        f"🆔 <code>{p['user_id']}</code>\n"
    )
    if p["ctype"] == "album":
        head += f"🖼 Альбом: {len(json.loads(p['items']))} шт.\n"
    b = active_ban(p["user_id"])
    if b:
        head += f"🔨 Автор заблокирован ({fmt_until(b['until'])}): {esc(b['reason'] or '')}\n"
    return head + "\n" + esc(p["text"] or "")


def card_kb(p):
    pid = p["id"]
    kb = types.InlineKeyboardMarkup()
    if p["status"] == "pending":
        kb.row(
            types.InlineKeyboardButton("✅ Опубликовать", callback_data=f"pub:{pid}"),
            types.InlineKeyboardButton("❌ Отклонить", callback_data=f"rej:{pid}"),
        )
    elif p["status"] == "published":
        kb.row(types.InlineKeyboardButton("🗑 Удалить из канала", callback_data=f"del:{pid}"))
    if active_ban(p["user_id"]):
        kb.row(types.InlineKeyboardButton("♻️ Разбанить автора", callback_data=f"ubp:{pid}"))
    else:
        kb.row(types.InlineKeyboardButton("🔨 Бан автора", callback_data=f"banmenu:{pid}"))
    return kb


def album_media(items, caption=None):
    media = []
    for i, (t, fid) in enumerate(items):
        cap = caption if (i == 0 and caption) else None
        if t == "photo":
            media.append(types.InputMediaPhoto(fid, caption=cap))
        else:
            media.append(types.InputMediaVideo(fid, caption=cap))
    return media


def send_card(pid):
    p = get_post(pid)
    kb = card_kb(p)
    txt = card_text(p)
    if p["ctype"] == "text":
        msg = bot.send_message(ADMIN_CHAT_ID, txt, parse_mode="HTML",
                               reply_markup=kb, disable_web_page_preview=True)
    elif p["ctype"] == "photo":
        msg = bot.send_photo(ADMIN_CHAT_ID, p["file_id"], caption=txt, parse_mode="HTML", reply_markup=kb)
    elif p["ctype"] == "video":
        msg = bot.send_video(ADMIN_CHAT_ID, p["file_id"], caption=txt, parse_mode="HTML", reply_markup=kb)
    else:  # album: к альбому нельзя прикрепить кнопки, поэтому файлы + отдельная карточка с кнопками под ними
        bot.send_media_group(ADMIN_CHAT_ID, album_media(json.loads(p["items"])))
        msg = bot.send_message(ADMIN_CHAT_ID, txt, parse_mode="HTML",
                               reply_markup=kb, disable_web_page_preview=True)
    execute("UPDATE posts SET admin_msg_id=? WHERE id=?", (msg.message_id, pid))


def refresh_card(pid):
    p = get_post(pid)
    try:
        if p["ctype"] in ("text", "album"):
            bot.edit_message_text(card_text(p), ADMIN_CHAT_ID, p["admin_msg_id"], parse_mode="HTML",
                                  reply_markup=card_kb(p), disable_web_page_preview=True)
        else:
            bot.edit_message_caption(card_text(p), ADMIN_CHAT_ID, p["admin_msg_id"], parse_mode="HTML",
                                     reply_markup=card_kb(p))
    except telebot.apihelper.ApiTelegramException as e:
        if "not modified" not in str(e):
            log.warning("refresh_card: %s", e)


# ───────────────────────── Публикация / удаление ─────────────────────────
def publish(p):
    text = (p["text"] or "").strip()
    if FOOTER:
        text = (text + "\n\n" + FOOTER).strip()
    # без parse_mode, чтобы пользователь не мог вставить разметку
    if p["ctype"] == "text":
        ids = [bot.send_message(PUBLIC_CHANNEL_ID, text, disable_web_page_preview=True).message_id]
    elif p["ctype"] == "photo":
        ids = [bot.send_photo(PUBLIC_CHANNEL_ID, p["file_id"], caption=text or None).message_id]
    elif p["ctype"] == "video":
        ids = [bot.send_video(PUBLIC_CHANNEL_ID, p["file_id"], caption=text or None).message_id]
    else:
        msgs = bot.send_media_group(PUBLIC_CHANNEL_ID, album_media(json.loads(p["items"]), text or None))
        ids = [x.message_id for x in msgs]
    execute(
        "UPDATE posts SET status='published', public_msg_id=?, public_ids=? WHERE id=?",
        (ids[0], json.dumps(ids), p["id"]),
    )


def public_ids_of(p):
    if p["public_ids"]:
        return json.loads(p["public_ids"])
    return [p["public_msg_id"]] if p["public_msg_id"] else []


def delete_post(pid):
    p = get_post(pid)
    if not p:
        return False, "Пост не найден"
    ids = public_ids_of(p)
    if p["status"] != "published" or not ids:
        return False, "Этот пост не опубликован в канале"
    deleted, last_err = 0, None
    for mid in ids:
        try:
            bot.delete_message(PUBLIC_CHANNEL_ID, mid)
            deleted += 1
        except telebot.apihelper.ApiTelegramException as e:
            last_err = e
    if deleted == 0:
        return False, f"Не удалось удалить: {last_err}"
    execute("UPDATE posts SET status='deleted' WHERE id=?", (pid,))
    refresh_card(pid)
    return True, "Удалено из канала"


# ───────────────────────── Банлист ─────────────────────────
def banlist_view():
    rows = fetch(
        """SELECT b.*,
                  (SELECT username FROM posts
                    WHERE user_id=b.user_id AND username IS NOT NULL
                    ORDER BY id DESC LIMIT 1) AS username
             FROM bans b
            WHERE b.until IS NULL OR b.until>?
            ORDER BY b.banned_at DESC""",
        (now(),),
    )
    if not rows:
        return "Список банов пуст ✅", None
    kb = types.InlineKeyboardMarkup()
    lines = [f"🔨 <b>Активные баны: {len(rows)}</b>\n"]
    for r in rows[:30]:
        uname = f"@{esc(r['username'])}" if r["username"] else "без username"
        lines.append(
            f"• {uname} · <code>{r['user_id']}</code>\n"
            f"   {fmt_until(r['until'])} · {esc(r['reason'] or '')}"
        )
        kb.add(types.InlineKeyboardButton(f"♻️ Разбан {r['user_id']}", callback_data=f"unban:{r['user_id']}"))
    if len(rows) > 30:
        lines.append(f"\n…и ещё {len(rows) - 30}")
    return "\n".join(lines), kb


# ───────────────────────── Команды админов ─────────────────────────
ADMIN_HELP = (
    "<b>Команды администратора</b>\n"
    "/banlist — список банов (username, ID, срок, причина)\n"
    "/unban &lt;ID&gt; — разбан по ID\n"
    "/ban &lt;ID | pНОМЕР&gt; &lt;срок&gt; &lt;причина&gt; — бан. Срок: 30m, 2h, 7d, perm. "
    "Напр.: <code>/ban 123456789 7d Спам</code>\n"
    "/delpost &lt;номер&gt; — удалить пост из канала\n"
    "/id — показать ID этого чата\n\n"
    "Бан, публикация и удаление также доступны кнопками на карточках в чате управления."
)


@bot.message_handler(commands=["id"])
def cmd_id(m):
    if is_admin_msg(m):
        bot.reply_to(m, f"ID этого чата: <code>{m.chat.id}</code>", parse_mode="HTML")


@bot.message_handler(commands=["help"])
def cmd_help(m):
    if is_admin_msg(m):
        bot.reply_to(m, ADMIN_HELP, parse_mode="HTML")
    elif m.chat.type == "private":
        bot.reply_to(m, "Просто отправь текст, фото или видео — всё уйдёт на модерацию анонимно.")


@bot.message_handler(commands=["banlist"])
def cmd_banlist(m):
    if not is_admin_msg(m):
        return
    text, kb = banlist_view()
    bot.send_message(m.chat.id, text, parse_mode="HTML", reply_markup=kb)


@bot.message_handler(commands=["ban"])
def cmd_ban(m):
    if not is_admin_msg(m):
        return
    args = m.text.split(maxsplit=3)
    if len(args) < 4:
        return bot.reply_to(m, "Формат: /ban <ID | pНОМЕР> <срок> <причина>\nНапр.: /ban 123456789 7d Спам")
    target, dur, reason = args[1], args[2], args[3]
    uid = None
    if re.fullmatch(r"p\d+", target.lower()):
        p = get_post(int(target[1:]))
        uid = p["user_id"] if p else None
    elif target.isdigit():
        uid = int(target)
    if uid is None:
        return bot.reply_to(m, "Не нашёл пользователя/пост.")
    ok, seconds = parse_dur(dur)
    if not ok:
        return bot.reply_to(m, "Неверный срок. Примеры: 30m, 2h, 7d, perm")
    apply_ban(uid, seconds, reason, m.from_user.id)
    bot.reply_to(m, f"🔨 {uid} заблокирован {fmt_until(None if seconds is None else now() + seconds)}.")


@bot.message_handler(commands=["unban"])
def cmd_unban(m):
    if not is_admin_msg(m):
        return
    args = m.text.split()
    if len(args) != 2 or not args[1].isdigit():
        return bot.reply_to(m, "Формат: /unban <ID>")
    uid = int(args[1])
    if not active_ban(uid):
        return bot.reply_to(m, "Этот пользователь не в бане.")
    remove_ban(uid)
    bot.reply_to(m, f"♻️ {uid} разблокирован.")


@bot.message_handler(commands=["delpost"])
def cmd_delpost(m):
    if not is_admin_msg(m):
        return
    args = m.text.split()
    if len(args) != 2 or not args[1].isdigit():
        return bot.reply_to(m, "Формат: /delpost <номер>")
    ok, msg = delete_post(int(args[1]))
    bot.reply_to(m, ("🗑 " if ok else "⚠️ ") + msg)


# ───────────────────────── Кнопки (callback) ─────────────────────────
@bot.callback_query_handler(func=lambda c: True)
def on_cb(call):
    if call.from_user.id not in ADMIN_IDS:
        return bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
    parts = call.data.split(":")
    act = parts[0]
    try:
        # разбан из списка банов
        if act == "unban":
            uid = int(parts[1])
            if active_ban(uid):
                remove_ban(uid)
            text, kb = banlist_view()
            try:
                bot.edit_message_text(text, call.message.chat.id, call.message.message_id,
                                      parse_mode="HTML", reply_markup=kb)
            except telebot.apihelper.ApiTelegramException:
                pass
            return bot.answer_callback_query(call.id, "Разбанен")

        pid = int(parts[1])
        p = get_post(pid)
        if not p:
            return bot.answer_callback_query(call.id, "Пост не найден", show_alert=True)

        if act == "pub":
            if p["status"] != "pending":
                return bot.answer_callback_query(call.id, "Уже обработано")
            publish(p)
            refresh_card(pid)
            notify(p["user_id"], "✅ Ваше предложение опубликовано!")
            bot.answer_callback_query(call.id, "Опубликовано")

        elif act == "rej":
            if p["status"] != "pending":
                return bot.answer_callback_query(call.id, "Уже обработано")
            execute("UPDATE posts SET status='rejected' WHERE id=?", (pid,))
            refresh_card(pid)
            notify(p["user_id"], "❌ Ваше предложение отклонено модератором.")
            bot.answer_callback_query(call.id, "Отклонено")

        elif act == "del":
            ok, msg = delete_post(pid)
            bot.answer_callback_query(call.id, msg, show_alert=not ok)

        elif act == "banmenu":
            kb = types.InlineKeyboardMarkup(row_width=3)
            kb.add(*[types.InlineKeyboardButton(label, callback_data=f"bandur:{pid}:{code}")
                     for code, (label, _) in DURS.items()])
            kb.add(types.InlineKeyboardButton("⬅️ Назад", callback_data=f"back:{pid}"))
            bot.edit_message_reply_markup(ADMIN_CHAT_ID, p["admin_msg_id"], reply_markup=kb)
            bot.answer_callback_query(call.id, "Выберите срок")

        elif act == "bandur":
            code = parts[2]
            kb = types.InlineKeyboardMarkup(row_width=1)
            for i, r in enumerate(REASONS):
                kb.add(types.InlineKeyboardButton(r, callback_data=f"banrs:{pid}:{code}:{i}"))
            kb.add(types.InlineKeyboardButton("⬅️ Назад", callback_data=f"banmenu:{pid}"))
            bot.edit_message_reply_markup(ADMIN_CHAT_ID, p["admin_msg_id"], reply_markup=kb)
            bot.answer_callback_query(call.id, "Выберите причину")

        elif act == "banrs":
            code, idx = parts[2], int(parts[3])
            apply_ban(p["user_id"], DURS[code][1], REASONS[idx], call.from_user.id)
            refresh_card(pid)
            bot.answer_callback_query(call.id, "Автор заблокирован")

        elif act == "ubp":
            if active_ban(p["user_id"]):
                remove_ban(p["user_id"])
            refresh_card(pid)
            bot.answer_callback_query(call.id, "Разбанен")

        elif act == "back":
            refresh_card(pid)
            bot.answer_callback_query(call.id)

    except Exception as e:
        log.exception("callback error")
        bot.answer_callback_query(call.id, f"Ошибка: {e}"[:190], show_alert=True)


# ───────────────────────── Сообщения пользователей ─────────────────────────
_albums = {}
_albums_lock = threading.Lock()


@bot.message_handler(commands=["start"], chat_types=["private"])
def cmd_start(m):
    bot.send_message(
        m.chat.id,
        "👋 Привет! Отправь текст, фото или видео (можно сразу несколько — альбомом) — "
        "оно анонимно уйдёт на модерацию, а после одобрения появится в канале.\n\n"
        "Автор никогда не показывается публично.",
    )


def precheck(m):
    """Бан и кулдаун. Возвращает текст ошибки или None."""
    uid = m.from_user.id
    b = active_ban(uid)
    if b:
        return f"🚫 Вы заблокированы {fmt_until(b['until'])}.\nПричина: {b['reason']}"
    last = fetch("SELECT MAX(created_at) AS t FROM posts WHERE user_id=?", (uid,), one=True)
    if last and last["t"] and now() - last["t"] < COOLDOWN_SEC:
        wait = COOLDOWN_SEC - (now() - last["t"])
        return f"⏳ Подождите ещё {wait} с перед следующим предложением."
    return None


def create_post(m, ctype, file_id, text, items=None):
    limit = MAX_TEXT if ctype == "text" else MAX_CAPTION
    if len(text) > limit:
        return bot.reply_to(m, f"Слишком длинно: {len(text)} символов, максимум {limit}.")
    pid = insert_id(
        "INSERT INTO posts(user_id, username, first_name, ctype, file_id, text, items, created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (m.from_user.id, m.from_user.username, m.from_user.first_name, ctype, file_id, text,
         json.dumps(items) if items else None, now()),
    )
    try:
        send_card(pid)
    except Exception:
        log.exception("Не удалось отправить карточку")
        execute("DELETE FROM posts WHERE id=?", (pid,))
        return bot.reply_to(m, "⚠️ Произошла ошибка, попробуйте позже.")
    bot.reply_to(m, "✅ Отправлено на модерацию. Мы сообщим, когда рассмотрим.")


def add_to_album(m):
    """Собираем файлы альбома: Telegram присылает их отдельными сообщениями с одним media_group_id."""
    gid = m.media_group_id
    if m.content_type == "photo":
        t, fid = "photo", m.photo[-1].file_id
    else:
        t, fid = "video", m.video.file_id
    with _albums_lock:
        a = _albums.get(gid)
        if a is None:
            a = _albums[gid] = {"items": [], "caption": "", "first": m, "timer": None}
        a["items"].append((m.message_id, t, fid))
        if m.caption and not a["caption"]:
            a["caption"] = m.caption
        if a["timer"]:
            a["timer"].cancel()
        a["timer"] = threading.Timer(ALBUM_WAIT, flush_album, args=(gid,))
        a["timer"].start()


def flush_album(gid):
    with _albums_lock:
        a = _albums.pop(gid, None)
    if not a:
        return
    m = a["first"]
    try:
        err = precheck(m)
        if err:
            return bot.reply_to(m, err)
        items = [(t, fid) for _, t, fid in sorted(a["items"])][:10]
        if len(items) == 1:  # пришёл один файл — обычный пост
            t, fid = items[0]
            return create_post(m, t, fid, a["caption"])
        create_post(m, "album", None, a["caption"], items=items)
    except Exception:
        log.exception("flush_album")


@bot.message_handler(content_types=["text", "photo", "video"], chat_types=["private"])
def on_content(m):
    if m.content_type == "text" and m.text.startswith("/"):
        return

    if m.media_group_id and m.content_type in ("photo", "video"):
        return add_to_album(m)

    err = precheck(m)
    if err:
        return bot.reply_to(m, err)

    if m.content_type == "text":
        if not (m.text or "").strip():
            return
        create_post(m, "text", None, m.text)
    elif m.content_type == "photo":
        create_post(m, "photo", m.photo[-1].file_id, m.caption or "")
    else:
        create_post(m, "video", m.video.file_id, m.caption or "")


# ───────────────────────── Веб-сервер (Render) + запуск ─────────────────────────
app = Flask(__name__)


@app.route("/")
def index():
    return "ok"


@app.route(f"/webhook/{WEBHOOK_SECRET}", methods=["POST"])
def webhook():
    update = telebot.types.Update.de_json(request.get_data().decode("utf-8"))
    bot.process_new_updates([update])
    return "", 200


def run_web():
    app.run(host="0.0.0.0", port=PORT, threaded=True)


if __name__ == "__main__":
    init_db()
    log.info("База данных: %s", "Postgres" if PG else f"SQLite ({DB_PATH})")
    if WEBHOOK_BASE:
        # Режим webhook: Telegram сам присылает обновления на наш адрес.
        # Это нужно для бесплатного Render: пришло сообщение -> сервис проснулся.
        web = threading.Thread(target=run_web)
        web.start()
        time.sleep(2)
        bot.remove_webhook()
        bot.set_webhook(
            url=f"{WEBHOOK_BASE}/webhook/{WEBHOOK_SECRET}",
            allowed_updates=["message", "callback_query"],
        )
        log.info("Бот запущен (webhook)")
        web.join()
    else:
        # Режим polling — для локального запуска
        threading.Thread(target=run_web, daemon=True).start()
        bot.remove_webhook()
        log.info("Бот запущен (polling)")
        bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
