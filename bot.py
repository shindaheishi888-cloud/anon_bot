import telebot
from telebot import types
import sqlite3
import os
from datetime import datetime, timedelta
import time
from dotenv import load_dotenv

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
PUBLIC_CHANNEL_ID = os.getenv("PUBLIC_CHANNEL_ID")
# Канал, где сидят админы и управляют ботом (скрытый от всех)
ADMIN_CHANNEL_ID = os.getenv("ADMIN_CHANNEL_ID") 
ADMIN_IDS = [int(x.strip()) for x in os.getenv("ADMIN_IDS").split(",")]

bot = telebot.TeleBot(BOT_TOKEN)
bot.remove_webhook()
time.sleep(1)
conn = sqlite3.connect('anon_bot.db', check_same_thread=False)

def init_db():
    cur = conn.cursor()
    # В таблице users добавляем поля для бана: причина и дата разбана
    cur.execute('''CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY, 
        consent_at TEXT, 
        is_blocked INTEGER, 
        block_until TEXT,
        ban_reason TEXT,
        last_msg REAL
    )''')
    # В таблице messages добавляем ID сообщения в публичном канале, чтобы потом удалять
    cur.execute('''CREATE TABLE IF NOT EXISTS messages (
        admin_msg_id INTEGER PRIMARY KEY, 
        admin_id INTEGER, 
        user_text TEXT, 
        user_id INTEGER, 
        unique_id TEXT,
        public_msg_id INTEGER
    )''')
    conn.commit()
    cur.close()

init_db()

def get_admin_name(user):
    name = user.first_name or "Админ"
    username = f" (@{user.username})" if user.username else ""
    return f'<a href="tg://user?id={user.id}">{name}</a>{username} (<code>{user.id}</code>)'

def delete_all_cards(unique_id):
    cur = conn.cursor()
    cur.execute("SELECT admin_msg_id FROM messages WHERE unique_id = ?", (unique_id,))
    all_cards = cur.fetchall()
    cur.close()
    for (msg_id,) in all_cards:
        try: bot.delete_message(chat_id=ADMIN_CHANNEL_ID, message_id=msg_id)
        except: pass
    cur = conn.cursor()
    cur.execute("DELETE FROM messages WHERE unique_id = ?", (unique_id,))
    conn.commit()
    cur.close()

@bot.message_handler(commands=['start'])
def start(message):
    user_id = message.from_user.id
    cur = conn.cursor()
    cur.execute("SELECT consent_at, is_blocked, block_until, ban_reason FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    cur.close()
    
    if row and row[1] == 1:
        if row[2] and datetime.fromisoformat(row[2]) < datetime.now():
            cur = conn.cursor()
            cur.execute("UPDATE users SET is_blocked = 0, block_until = NULL, ban_reason = NULL WHERE user_id = ?", (user_id,))
            conn.commit()
            cur.close()
        else:
            time_left = f"до {datetime.fromisoformat(row[2]).strftime('%d.%m.%Y %H:%M')}" if row[2] else "навсегда"
            reason = row[3] if row[3] else "Не указана"
            bot.send_message(message.chat.id, f"🚫 Вы заблокированы ({time_left}).\nПричина: {reason}")
            return

    if row and row[0]:
        bot.send_message(message.chat.id, "👋 Вы уже согласились.\nОтправьте текст, фото или видео.")
        return
        
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.add(types.KeyboardButton("✅ Согласен"))
    rules = ("👋 <b>Добро пожаловать!</b>\n\n<b>Правила:</b>\n• Одно сообщение.\n• Проходит проверку.\n• В канале автор скрыт.\n\nНажмите «✅ Согласен».")
    bot.send_message(message.chat.id, rules, parse_mode='HTML', reply_markup=markup)

@bot.message_handler(func=lambda message: message.text == "✅ Согласен")
def consent(message):
    user_id = message.from_user.id
    cur = conn.cursor()
    cur.execute("INSERT OR REPLACE INTO users (user_id, consent_at, is_blocked) VALUES (?, ?, 0)", (user_id, datetime.now().isoformat()))
    conn.commit()
    cur.close()
    bot.send_message(message.chat.id, "✅ Спасибо! Теперь можете отправить сообщение.", reply_markup=types.ReplyKeyboardRemove())

@bot.message_handler(content_types=['text', 'photo', 'video'])
def handle_message(message):
    user_id = message.from_user.id
    cur = conn.cursor()
    cur.execute("SELECT consent_at, is_blocked, block_until, last_msg FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    
    if not row or not row[0]:
        cur.close()
        bot.send_message(message.chat.id, "Сначала нажмите /start.")
        return
    if row[1] == 1:
        if row[2] and datetime.fromisoformat(row[2]) < datetime.now():
            cur.execute("UPDATE users SET is_blocked = 0, block_until = NULL WHERE user_id = ?", (user_id,))
            conn.commit()
        else:
            cur.close()
            bot.send_message(message.chat.id, "🚫 Вы заблокированы.")
            return
    if row[3] and (time.time() - row[3]) < 30:
        cur.close()
        bot.send_message(message.chat.id, "⏳ Подождите 30 секунд.")
        return
        
    cur.execute("UPDATE users SET last_msg = ? WHERE user_id = ?", (time.time(), user_id))
    conn.commit()
    cur.close()
    
    user_text = message.text if message.text else (message.caption if message.caption else "")
    admin_caption = user_text if user_text else "Без текста"
    unique_id = f"{user_id}_{int(time.time())}"
    
    # Кнопки управления заявкой
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton("✅ Опубликовать", callback_data=f"pub:{user_id}:{unique_id}"),
        types.InlineKeyboardButton("❌ Отклонить", callback_data=f"rej:{user_id}:{unique_id}"),
        types.InlineKeyboardButton("🚫 Заблокировать", callback_data=f"ban:{user_id}:{unique_id}")
    )
    
    profile_link = f'<a href="tg://user?id={user_id}">{message.from_user.first_name}</a>' + (f" (@{message.from_user.username})" if message.from_user.username else "")
    admin_msg_text = f"📩 <b>Новая заявка</b>\n👤 Автор: {profile_link}\n🆔 ID: <code>{user_id}</code>\n\n💬 {user_text}"

    # Отправляем карточку в СКРЫТЫЙ канал управления
    try:
        if message.photo:
            sent_msg = bot.send_photo(ADMIN_CHANNEL_ID, message.photo[-1].file_id, caption=admin_msg_text, parse_mode='HTML', reply_markup=markup)
        elif message.video:
            sent_msg = bot.send_video(ADMIN_CHANNEL_ID, message.video.file_id, caption=admin_msg_text, parse_mode='HTML', reply_markup=markup)
        else:
            sent_msg = bot.send_message(ADMIN_CHANNEL_ID, admin_msg_text, parse_mode='HTML', reply_markup=markup)
        
        cur = conn.cursor()
        cur.execute("INSERT INTO messages (admin_msg_id, admin_id, user_text, user_id, unique_id) VALUES (?, ?, ?, ?, ?)", (sent_msg.message_id, ADMIN_CHANNEL_ID, user_text, user_id, unique_id))
        conn.commit()
        cur.close()
    except Exception as e:
        print(f"Ошибка отправки в канал управления: {e}")
            
    bot.send_message(message.chat.id, "✅ Сообщение отправлено на проверку.")

@bot.callback_query_handler(func=lambda call: call.data.startswith(('pub:', 'rej:', 'ban:')))
def handle_callback(call):
    if call.from_user.id not in ADMIN_IDS:
        bot.answer_callback_query(call.id, "У вас нет прав.")
        return
        
    action, user_id_str, unique_id = call.data.split(':')
    user_id = int(user_id_str)
    admin_link = get_admin_name(call.from_user)
    
    cur = conn.cursor()
    cur.execute("SELECT user_text, user_id FROM messages WHERE admin_msg_id = ?", (call.message.message_id,))
    db_row = cur.fetchone()
    cur.close()
    
    if not db_row:
        bot.answer_callback_query(call.id, "Эта заявка уже обработана!")
        return
        
    pure_text, real_user_id = db_row
    user_link = f'<a href="tg://user?id={real_user_id}">ID: {real_user_id}</a>'

    if action == 'pub':
        try:
            if call.message.photo:
                pub_msg = bot.send_photo(PUBLIC_CHANNEL_ID, call.message.photo[-1].file_id, caption=pure_text)
            elif call.message.video:
                pub_msg = bot.send_video(PUBLIC_CHANNEL_ID, call.message.video.file_id, caption=pure_text)
            else:
                pub_msg = bot.send_message(PUBLIC_CHANNEL_ID, pure_text)
                
            bot.answer_callback_query(call.id, "Опубликовано")
            
            cur = conn.cursor()
            cur.execute("UPDATE messages SET public_msg_id = ? WHERE admin_msg_id = ?", (pub_msg.message_id, call.message.message_id))
            conn.commit()
            cur.close()
            
            log_text = f"✅ <b>Опубликовано</b>\n👤 Отправитель: {user_link}\n👑 Опубликовал: {admin_link}"
            bot.send_message(ADMIN_CHANNEL_ID, log_text, parse_mode='HTML', reply_to_message_id=call.message.message_id)
            
            # Меняем кнопки на "Удалить пост"
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton("🗑 Удалить из канала", callback_data=f"del:{pub_msg.message_id}"))
            bot.edit_message_reply_markup(ADMIN_CHANNEL_ID, call.message.message_id, reply_markup=markup)
            
            try: bot.send_message(real_user_id, "✅ Ваше сообщение опубликовано.")
            except: pass
        except Exception as e:
            bot.answer_callback_query(call.id, "Ошибка публикации", show_alert=True)
            
    elif action == 'rej':
        bot.answer_callback_query(call.id)
        msg = bot.send_message(ADMIN_CHANNEL_ID, "✏️ Напишите причину отклонения (ответом на это сообщение):")
        bot.register_next_step_handler(msg, process_reject, real_user_id, admin_link, unique_id, call.message.message_id)
        return
        
    elif action == 'ban':
        bot.answer_callback_query(call.id)
        msg = bot.send_message(ADMIN_CHANNEL_ID, "✏️ Напишите срок и причину бана (например: `7d Спам` или `1h Мат`):")
        bot.register_next_step_handler(msg, process_ban, real_user_id, admin_link, unique_id, call.message.message_id)
        return

# Обработка удаления из публичного канала
@bot.callback_query_handler(func=lambda call: call.data.startswith('del:'))
def handle_delete(call):
    if call.from_user.id not in ADMIN_IDS:
        bot.answer_callback_query(call.id, "У вас нет прав.")
        return
    msg_id = int(call.data.split(':')[1])
    try:
        bot.delete_message(PUBLIC_CHANNEL_ID, msg_id)
        bot.answer_callback_query(call.id, "Пост удален из канала!")
        bot.edit_message_text("🗑 Пост удален из канала.", ADMIN_CHANNEL_ID, call.message.message_id)
    except Exception as e:
        bot.answer_callback_query(call.id, "Не удалось удалить. Бот админ?", show_alert=True)

def process_reject(message, real_user_id, admin_link, unique_id, admin_msg_id):
    if message.from_user.id not in ADMIN_IDS: return
    user_link = f'<a href="tg://user?id={real_user_id}">ID: {real_user_id}</a>'
    
    log_text = f"❌ <b>Отклонено</b>\n👤 Отправитель: {user_link}\n👑 Отклонил: {admin_link}\n📝 Причина: {message.text}"
    bot.send_message(ADMIN_CHANNEL_ID, log_text, parse_mode='HTML', reply_to_message_id=admin_msg_id)
    try: bot.send_message(real_user_id, f"❌ Отклонено. Причина: {message.text}")
    except: pass
    
    # Удаляем карточку у всех
    delete_all_cards(unique_id)

def process_ban(message, real_user_id, admin_link, unique_id, admin_msg_id):
    if message.from_user.id not in ADMIN_IDS: return
    
    parts = message.text.split(maxsplit=1)
    duration = parts[0].lower()
    reason = parts[1] if len(parts) > 1 else "Не указана"
    
    block_until = None
    time_text = "навсегда"
    
    if duration.endswith('d'):
        block_until = (datetime.now() + timedelta(days=int(duration[:-1]))).isoformat()
        time_text = f"на {duration[:-1]} дн."
    elif duration.endswith('h'):
        block_until = (datetime.now() + timedelta(hours=int(duration[:-1]))).isoformat()
        time_text = f"на {duration[:-1]} ч."
        
    cur = conn.cursor()
    cur.execute("UPDATE users SET is_blocked = 1, block_until = ?, ban_reason = ? WHERE user_id = ?", (block_until, reason, real_user_id))
    conn.commit()
    cur.close()
    
    user_link = f'<a href="tg://user?id={real_user_id}">ID: {real_user_id}</a>'
    log_text = f"🚫 <b>Заблокирован {time_text}</b>\n👤 Нарушитель: {user_link}\n👑 Заблокировал: {admin_link}\n📝 Причина: {reason}"
    bot.send_message(ADMIN_CHANNEL_ID, log_text, parse_mode='HTML', reply_to_message_id=admin_msg_id)
    
    try: bot.send_message(real_user_id, f"🚫 Вы заблокированы {time_text}.\nПричина: {reason}")
    except: pass
    
    delete_all_cards(unique_id)

# --- КОМАНДЫ В КАНАЛЕ УПРАВЛЕНИЯ ---

@bot.message_handler(commands=['banlist'], func=lambda message: message.chat.id == int(ADMIN_CHANNEL_ID))
def show_banlist(message):
    if message.from_user.id not in ADMIN_IDS: return
    cur = conn.cursor()
    cur.execute("SELECT user_id, block_until, ban_reason FROM users WHERE is_blocked = 1")
    bans = cur.fetchall()
    cur.close()
    
    if not bans:
        bot.reply_to(message, "✅ Список забаненных пуст.")
        return
        
    text = "🚫 <b>Единый список забаненных:</b>\n\n"
    for uid, until, reason in bans:
        time_left = f"до {datetime.fromisoformat(until).strftime('%d.%m.%Y %H:%M')}" if until else "навсегда"
        text += f"👤 <a href='tg://user?id={uid}'>{uid}</a> | {time_left} | {reason}\n"
    
    bot.reply_to(message, text, parse_mode='HTML')

@bot.message_handler(commands=['unban'], func=lambda message: message.chat.id == int(ADMIN_CHANNEL_ID))
def unban_user(message):
    if message.from_user.id not in ADMIN_IDS: return
    try:
        target_id = int(message.text.split()[1])
        cur = conn.cursor()
        cur.execute("UPDATE users SET is_blocked = 0, block_until = NULL, ban_reason = NULL WHERE user_id = ?", (target_id,))
        conn.commit()
        cur.close()
        admin_link = get_admin_name(message.from_user)
        log_text = f"✅ <b>Разбанен</b>\n👤 Пользователь: <a href='tg://user?id={target_id}'>{target_id}</a>\n👑 Разбанил: {admin_link}"
        bot.reply_to(message, log_text, parse_mode='HTML')
    except:
        bot.reply_to(message, "Ошибка. Используйте: /unban 123456789")

# --- МИНИ-СЕРВЕР ДЛЯ RENDER ---
class SimpleHTTPRequestHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is running")

def run_dummy_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(('0.0.0.0', port), SimpleHTTPRequestHandler)
    server.serve_forever()

threading.Thread(target=run_dummy_server, daemon=True).start()

print("Бот запущен...")
bot.infinity_polling()