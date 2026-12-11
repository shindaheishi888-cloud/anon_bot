import telebot
from telebot import types
import sqlite3
import os
from datetime import datetime
import time
from dotenv import load_dotenv

# --- Импорты для мини-сервера (чтобы Render видел открытый порт) ---
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
# ------------------------------------------------------------------

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
PUBLIC_CHANNEL_ID = os.getenv("PUBLIC_CHANNEL_ID")
LOG_CHANNEL_ID = os.getenv("LOG_CHANNEL_ID")
ADMIN_IDS = [int(x.strip()) for x in os.getenv("ADMIN_IDS").split(",")]

bot = telebot.TeleBot(BOT_TOKEN)

# База данных (без глобального курсора)
conn = sqlite3.connect('anon_bot.db', check_same_thread=False)

def init_db():
    cur = conn.cursor()
    cur.execute('''CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, consent_at TEXT, is_blocked INTEGER, last_msg REAL)''')
    cur.execute('''CREATE TABLE IF NOT EXISTS messages (admin_msg_id INTEGER, admin_id INTEGER, user_text TEXT, user_id INTEGER, oas_msg_id INTEGER, PRIMARY KEY (admin_msg_id, admin_id))''')
    conn.commit()
    cur.close()

init_db()

def get_admin_name(user):
    name = user.first_name or "Админ"
    username = f" (@{user.username})" if user.username else ""
    return f'<a href="tg://user?id={user.id}">{name}</a>{username} (<code>{user.id}</code>)'

@bot.message_handler(commands=['start'])
def start(message):
    user_id = message.from_user.id
    cur = conn.cursor()
    cur.execute("SELECT consent_at, is_blocked FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    cur.close()
    
    if row and row[1] == 1:
        bot.send_message(message.chat.id, "🚫 Вы заблокированы.")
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
    cur.execute("SELECT consent_at, is_blocked, last_msg FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    
    if not row or not row[0]:
        cur.close()
        bot.send_message(message.chat.id, "Сначала нажмите /start.")
        return
    if row[1] == 1:
        cur.close()
        bot.send_message(message.chat.id, "🚫 Вы заблокированы.")
        return
    if row[2] and (time.time() - row[2]) < 30:
        cur.close()
        bot.send_message(message.chat.id, "⏳ Подождите 30 секунд.")
        return
        
    cur.execute("UPDATE users SET last_msg = ? WHERE user_id = ?", (time.time(), user_id))
    conn.commit()
    cur.close()
    
    user_text = message.text if message.text else (message.caption if message.caption else "")
    admin_caption = user_text if user_text else "Без текста"
    
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton("✅ Опубликовать", callback_data=f"pub:{user_id}"),
        types.InlineKeyboardButton("❌ Отклонить", callback_data=f"rej:{user_id}"),
        types.InlineKeyboardButton("🚫 Заблокировать", callback_data=f"ban:{user_id}")
    )
    
    # 1. ДУБЛИРУЕМ В ОБЩИЙ АДМИНСКИЙ СЕРВЕР (ОАС) с автором
    profile_link = f'<a href="tg://user?id={user_id}">{message.from_user.first_name}</a>' + (f" (@{message.from_user.username})" if message.from_user.username else "")
    oas_caption = f"📩 <b>Новая заявка</b>\n👤 Автор: {profile_link}\n🆔 ID: <code>{user_id}</code>\n\n💬 {user_text}"
    
    try:
        if message.photo:
            oas_msg = bot.send_photo(LOG_CHANNEL_ID, message.photo[-1].file_id, caption=oas_caption, parse_mode='HTML')
        elif message.video:
            oas_msg = bot.send_video(LOG_CHANNEL_ID, message.video.file_id, caption=oas_caption, parse_mode='HTML')
        else:
            oas_msg = bot.send_message(LOG_CHANNEL_ID, oas_caption, parse_mode='HTML')
        oas_msg_id = oas_msg.message_id
    except Exception as e:
        print(f"Ошибка отправки в ОАС: {e}")
        oas_msg_id = 0

    # 2. ОТПРАВЛЯЕМ В ЛИЧКУ КАЖДОМУ АДМИНУ (без автора)
    for admin_id in ADMIN_IDS:
        try:
            if message.photo:
                sent_msg = bot.send_photo(admin_id, message.photo[-1].file_id, caption=admin_caption, parse_mode='HTML', reply_markup=markup)
            elif message.video:
                sent_msg = bot.send_video(admin_id, message.video.file_id, caption=admin_caption, parse_mode='HTML', reply_markup=markup)
            else:
                sent_msg = bot.send_message(admin_id, admin_caption, parse_mode='HTML', reply_markup=markup)
            
            cur = conn.cursor()
            cur.execute("INSERT OR REPLACE INTO messages (admin_msg_id, admin_id, user_text, user_id, oas_msg_id) VALUES (?, ?, ?, ?, ?)", (sent_msg.message_id, admin_id, user_text, user_id, oas_msg_id))
            conn.commit()
            cur.close()
        except Exception as e:
            print(f"Ошибка отправки админу {admin_id}: {e}")
            
    bot.send_message(message.chat.id, "✅ Сообщение отправлено на проверку.")

@bot.callback_query_handler(func=lambda call: call.data.startswith(('pub:', 'rej:', 'ban:')))
def handle_callback(call):
    if call.from_user.id not in ADMIN_IDS:
        bot.answer_callback_query(call.id, "Действие недоступно")
        return
        
    action, user_id_str = call.data.split(':')
    user_id = int(user_id_str)
    admin_link = get_admin_name(call.from_user)
    
    cur = conn.cursor()
    cur.execute("SELECT user_text, user_id, oas_msg_id FROM messages WHERE admin_msg_id = ? AND admin_id = ?", (call.message.message_id, call.from_user.id))
    db_row = cur.fetchone()
    cur.close()
    
    if not db_row:
        bot.answer_callback_query(call.id, "Ошибка: заявка не найдена")
        return
        
    pure_text, real_user_id, oas_msg_id = db_row
    user_link = f'<a href="tg://user?id={real_user_id}">ID: {real_user_id}</a>'

    if action == 'pub':
        try:
            if call.message.photo:
                bot.send_photo(PUBLIC_CHANNEL_ID, call.message.photo[-1].file_id, caption=pure_text)
            elif call.message.video:
                bot.send_video(PUBLIC_CHANNEL_ID, call.message.video.file_id, caption=pure_text)
            else:
                bot.send_message(PUBLIC_CHANNEL_ID, pure_text)
                
            bot.answer_callback_query(call.id, "Опубликовано")
            
            log_text = f"✅ <b>Опубликовано</b>\n👤 Отправитель: {user_link}\n👑 Опубликовал: {admin_link}"
            if oas_msg_id:
                try: bot.edit_message_reply_markup(LOG_CHANNEL_ID, oas_msg_id, reply_markup=None)
                except: pass
                bot.send_message(LOG_CHANNEL_ID, log_text, parse_mode='HTML', reply_to_message_id=oas_msg_id)
            
            try: bot.send_message(real_user_id, "✅ Ваше сообщение опубликовано.")
            except: pass
        except Exception as e:
            bot.answer_callback_query(call.id, "Ошибка", show_alert=True)
            
    elif action == 'rej':
        bot.answer_callback_query(call.id)
        msg = bot.send_message(call.from_user.id, "✏️ Причина отклонения:")
        bot.register_next_step_handler(msg, process_reject, real_user_id, pure_text, admin_link, oas_msg_id)
        return
        
    elif action == 'ban':
        cur = conn.cursor()
        cur.execute("UPDATE users SET is_blocked = 1 WHERE user_id = ?", (real_user_id,))
        conn.commit()
        cur.close()
        
        bot.answer_callback_query(call.id, "Заблокирован")
        
        log_text = f"🚫 <b>Заблокирован</b>\n👤 Нарушитель: {user_link}\n👑 Заблокировал: {admin_link}"
        if oas_msg_id:
            try: bot.edit_message_reply_markup(LOG_CHANNEL_ID, oas_msg_id, reply_markup=None)
            except: pass
            bot.send_message(LOG_CHANNEL_ID, log_text, parse_mode='HTML', reply_to_message_id=oas_msg_id)

    cur = conn.cursor()
    cur.execute("SELECT admin_msg_id, admin_id FROM messages WHERE user_text = ? AND user_id = ?", (pure_text, real_user_id))
    all_cards = cur.fetchall()
    cur.close()
    
    for msg_id, admin_id in all_cards:
        try: 
            bot.delete_message(chat_id=admin_id, message_id=msg_id)
        except: 
            pass
            
    cur = conn.cursor()
    cur.execute("DELETE FROM messages WHERE user_text = ? AND user_id = ?", (pure_text, real_user_id))
    conn.commit()
    cur.close()

def process_reject(message, real_user_id, pure_text, admin_link, oas_msg_id):
    if message.from_user.id not in ADMIN_IDS: return
    user_link = f'<a href="tg://user?id={real_user_id}">ID: {real_user_id}</a>'
    
    log_text = f"❌ <b>Отклонено</b>\n👤 Отправитель: {user_link}\n👑 Отклонил: {admin_link}\n📝 Причина: {message.text}"
    
    if oas_msg_id:
        try: bot.edit_message_reply_markup(LOG_CHANNEL_ID, oas_msg_id, reply_markup=None)
        except: pass
        bot.send_message(LOG_CHANNEL_ID, log_text, parse_mode='HTML', reply_to_message_id=oas_msg_id)
    
    try: bot.send_message(real_user_id, f"❌ Отклонено. Причина: {message.text}")
    except: pass

# --- Мини-сервер для Render (чтобы сервис не падал) ---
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
# -----------------------------------------------------

print("Бот запущен...")
bot.infinity_polling()
