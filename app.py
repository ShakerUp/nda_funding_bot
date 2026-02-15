import os
import json
import asyncio
import requests
import logging
import sys
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, MessageHandler, CallbackQueryHandler, filters, ContextTypes

# Загрузка конфигурации
load_dotenv()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
ACCESS_PASSWORD = os.getenv("ACCESS_PASSWORD")
AUTH_FILE = "authorized_users.json"

# Интервалы
CONSOLE_CHECK_INTERVAL = 60    # 1 минута
TELEGRAM_ALERT_INTERVAL = 300  # 5 минут

# API эндпоинты
BINANCE_FAPI_BASE = "https://fapi.binance.com"
GATE_FUTURES_BASE = "https://fx-api.gateio.ws/api/v4"

# Настройка логирования
logging.basicConfig(
    format='%(asctime)s - %(levelname)s - %(message)s',
    level=logging.INFO,
    datefmt='%H:%M:%S'
)

# Хранилище принятых алертов (в памяти): { user_id: { "alert_key": expiry_timestamp } }
accepted_alerts = {}

# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---

def get_time_left(interval_hours):
    """Расчет времени до следующего фандинга"""
    now = datetime.now(timezone.utc)
    current_hour = now.hour
    next_funding_hour = ((current_hour // interval_hours) + 1) * interval_hours
    
    next_funding_time = now.replace(hour=next_funding_hour % 24, minute=0, second=0, microsecond=0)
    if next_funding_time <= now:
        next_funding_time += timedelta(days=1)
    
    diff = next_funding_time - now
    minutes_left = int(diff.total_seconds() // 60)
    return f"{minutes_left // 60}ч {minutes_left % 60}м"

def get_funding_data():
    """Сбор данных с бирж"""
    try:
        # Binance
        b_info = requests.get(f"{BINANCE_FAPI_BASE}/fapi/v1/premiumIndex", timeout=10).json()
        b_intervals = requests.get(f"{BINANCE_FAPI_BASE}/fapi/v1/fundingInfo", timeout=10).json()
        b_int_map = {i['symbol']: int(i['fundingIntervalHours']) for i in b_intervals if 'fundingIntervalHours' in i}
        
        b_data = {item['symbol']: {
            'rate': float(item['lastFundingRate']) * 100, 
            'interval': b_int_map.get(item['symbol'], 8)
        } for item in b_info if 'symbol' in item and item['symbol'].endswith('USDT')}

        # Gate.io
        g_contracts = requests.get(f"{GATE_FUTURES_BASE}/futures/usdt/contracts", timeout=10).json()
        g_data = {}
        for c in g_contracts:
            name = c['name'].replace("_", "")
            val = int(c.get("funding_interval", 28800))
            raw_int = c.get("funding_interval_hours") or (val // 3600 if val > 1000 else val)
            g_data[name] = {'rate': float(c['funding_rate']) * 100, 'interval': int(raw_int)}
        
        return b_data, g_data
    except Exception as e:
        logging.error(f"Ошибка при запросе к API: {e}")
        return None, None

def load_auth():
    if os.path.exists(AUTH_FILE):
        with open(AUTH_FILE, "r") as f:
            try: return set(json.load(f))
            except: return set()
    return set()

authorized_users = load_auth()

# --- ЛОГИКА ПРОВЕРКИ ---

async def run_check(send_telegram: bool, context: ContextTypes.DEFAULT_TYPE = None):
    b_data, g_data = get_funding_data()
    if not b_data or not g_data: return

    found_pairs = []
    for sym, b_info in b_data.items():
        if sym in g_data:
            g_info = g_data[sym]
            # Условие: Gate 8/4h, Binance 1h
            if g_info['interval'] in [4, 8] and b_info['interval'] == 1:
                found_pairs.append({
                    'sym': sym,
                    'b_int': b_info['interval'], 'g_int': g_info['interval'],
                    'b_rate': b_info['rate'], 'g_rate': g_info['rate'],
                    'b_time': get_time_left(b_info['interval']),
                    'g_time': get_time_left(g_info['interval'])
                })

    # Вывод в КОНСОЛЬ (каждую минуту без фильтров)
    if found_pairs:
        print(f"\n[{datetime.now().strftime('%H:%M:%S')}] !!! НАЙДЕНЫ ЦЕЛЕВЫЕ ПАРЫ !!!")
        for p in found_pairs:
            print(f"{p['sym']}: B:{p['b_int']}h ({p['b_rate']:.4f}%) | G:{p['g_int']}h ({p['g_rate']:.4f}%)")
        print("!" * 50)

    # Отправка в TELEGRAM (раз в 5 минут с учетом кнопки принятия)
    if send_telegram and found_pairs and context:
        now = datetime.now(timezone.utc)
        
        for user_id in list(authorized_users):
            user_id = int(user_id)
            if user_id not in accepted_alerts:
                accepted_alerts[user_id] = {}
            
            # Фильтруем пары: исключаем те, что на паузе 4 часа
            pairs_to_send = []
            for p in found_pairs:
                alert_key = f"{p['sym']}_{p['b_int']}_{p['g_int']}"
                expiry = accepted_alerts[user_id].get(alert_key)
                
                if expiry is None or now > expiry:
                    pairs_to_send.append(p)

            if not pairs_to_send:
                continue

            msg = "⚠️ **ALERT: Разница интервалов фандинга**\n\n"
            for p in pairs_to_send:
                msg += (f"🔹 **{p['sym']}**\n"
                        f"└ **Binance**: `{p['b_rate']:.4f}%` ({p['b_int']}h) — {p['b_time']}\n"
                        f"└ **Gate**: `{p['g_rate']:.4f}%` ({p['g_int']}h) — {p['g_time']}\n\n")
            
            keyboard = [[InlineKeyboardButton("✅ ПРИНЯТО (Скрыть на 4 часа)", callback_data="accept_4h")]]
            try:
                await context.bot.send_message(
                    chat_id=user_id, 
                    text=msg, 
                    parse_mode='Markdown', 
                    reply_markup=InlineKeyboardMarkup(keyboard)
                )
            except Exception as e:
                logging.error(f"Ошибка отправки пользователю {user_id}: {e}")

# --- ОБРАБОТЧИКИ ---

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id
    now = datetime.now(timezone.utc)
    pause_until = now + timedelta(hours=4)
    
    if query.data == "accept_4h":
        b_data, g_data = get_funding_data()
        if b_data and g_data:
            if user_id not in accepted_alerts:
                accepted_alerts[user_id] = {}
            
            # Ставим все текущие подходящие пары на паузу для этого юзера
            for sym, b_info in b_data.items():
                if sym in g_data:
                    g_info = g_data[sym]
                    if g_info['interval'] in [4, 8] and b_info['interval'] == 1:
                        alert_key = f"{sym}_{b_info['interval']}_{g_info['interval']}"
                        accepted_alerts[user_id][alert_key] = pause_until

        time_str = pause_until.astimezone().strftime('%H:%M')
        new_text = query.message.text + f"\n\n✅ **АЛЕРТ ПРИНЯТ**\nЭти пары скрыты до **{time_str}**."
        await query.edit_message_text(text=new_text, parse_mode='Markdown', reply_markup=None)
        await query.answer("Уведомления приостановлены на 4 часа")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text.strip()
    
    # Авторизация
    if user_id not in authorized_users:
        if text == ACCESS_PASSWORD:
            authorized_users.add(user_id)
            with open(AUTH_FILE, "w") as f: json.dump(list(authorized_users), f)
            await update.message.reply_text("✅ Пароль принят! Теперь вы будете получать алерты.")
        else:
            await update.message.reply_text("🔐 Введите пароль для доступа к боту:")
        return

    # Команды
    if text.startswith("/"):
        cmd = text.replace("/", "").upper()
        b_data, g_data = get_funding_data()
        if not b_data: 
            await update.message.reply_text("Ошибка получения данных.")
            return

        if cmd == "ALL":
            lines = []
            for s, b in b_data.items():
                if s in g_data and b['interval'] < g_data[s]['interval']:
                    lines.append(f"`{s:<10}` B:{b['interval']}h | G:{g_data[s]['interval']}h")
            
            if lines:
                await update.message.reply_text("📊 **Все пары (B < G):**\n\n" + "\n".join(sorted(lines)), parse_mode='Markdown')
            else:
                await update.message.reply_text("Пар с разницей интервалов не найдено.")
        
        else:
            ticker = cmd if cmd.endswith("USDT") else f"{cmd}USDT"
            if ticker in b_data and ticker in g_data:
                b, g = b_data[ticker], g_data[ticker]
                msg = (f"📊 **{ticker}**\n"
                       f"• Binance: `{b['rate']:.4f}%` ({b['interval']}h) — {get_time_left(b['interval'])}\n"
                       f"• Gate: `{g['rate']:.4f}%` ({g['interval']}h) — {get_time_left(g['interval'])}")
                await update.message.reply_text(msg, parse_mode='Markdown')
            else:
                await update.message.reply_text(f"Пара {ticker} не найдена.")

# --- ЗАПУСК ---

if __name__ == "__main__":
    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
    
    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_handler(MessageHandler(filters.ALL, handle_message))

    # Настройка планировщика
    if app.job_queue:
        # Консоль каждые 60 сек
        app.job_queue.run_repeating(lambda c: run_check(False), interval=CONSOLE_CHECK_INTERVAL, first=5)
        # Телеграм каждые 300 сек
        app.job_queue.run_repeating(lambda c: run_check(True, c), interval=TELEGRAM_ALERT_INTERVAL, first=10)
    else:
        print("Ошибка: JobQueue не активна. Проверьте установку python-telegram-bot[job-queue]")

    print(f"Бот запущен. Проверка в консоли каждые {CONSOLE_CHECK_INTERVAL}с.")
    app.run_polling()