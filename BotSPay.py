import time
import asyncio
import logging
import sqlite3
from uuid import uuid4
import os
from flask import Flask, request
from datetime import date, datetime, timedelta
import hmac
import hashlib
import traceback
import json
from dotenv import load_dotenv
import requests

from aiogram import Bot, Dispatcher, types
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils import executor
from py3xui import Api, Client

load_dotenv()

# === Конфигурация ===
BOT_TOKEN = os.getenv("BOT_TOKEN")
XUI_HOST = os.getenv("XUI_HOST")
XUI_USERNAME = os.getenv("XUI_USERNAME")
XUI_PASSWORD = os.getenv("XUI_PASSWORD")
INBOUND_ID = int(os.getenv("INBOUND_ID", "1"))
CHECK_INTERVAL_HOURS = int(os.getenv("CHECK_INTERVAL_HOURS"))
ADMIN_ID = int(os.getenv("ADMIN_ID"))
PDF_PATH = os.getenv("PDF_PATH")
PAYMENT_SHOP_ID = os.getenv("PAYMENT_SHOP_ID")
PAYMENT_SECRET_KEY = os.getenv("PAYMENT_SECRET_KEY")
HOOK_URL = os.getenv("HOOK_URL")
TEST_MODE = os.getenv("TEST_MODE", "False").lower() == "true"

logging.basicConfig(filename='/root/vpn_bot/vpn_bot.log', level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(bot)
app = Flask(__name__)

def init_db():
    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            tg_id INTEGER PRIMARY KEY,
            uuid TEXT NOT NULL,
            expiration TEXT NOT NULL,
            order_id TEXT,
            amount REAL,
            vpn_status TEXT DEFAULT 'active',
            payment_status TEXT DEFAULT NULL,
            ref_by_tg_id INTEGER DEFAULT NULL,
            FOREIGN KEY (ref_by_tg_id) REFERENCES users(tg_id)
        )
    """)
    
    c.execute("""
        CREATE TABLE IF NOT EXISTS promo_codes (
            code TEXT PRIMARY KEY,
            days INTEGER NOT NULL
        )
    """)
    
    c.execute("""
        CREATE TABLE IF NOT EXISTS promo_usages (
            tg_id INTEGER,
            promo_code TEXT,
            used_at TEXT
        )
    """)
    
    logging.info("Database initialized successfully.")
    conn.commit()
    conn.close()

# === Генерация ссылки для оплаты ===
def generate_payment_link(tg_id: int, amount: float, order_id: str):
    if TEST_MODE:
        return "http://test-payment-success.local"
    data = {
        "shopId": PAYMENT_SHOP_ID,
        "sum": amount,
        "orderId": order_id,
        "hookUrl": HOOK_URL,
        "failUrl": f"https://t.me/FastVpnGuardBot?fail={tg_id}",
        "successUrl": f"https://t.me/FastVpnGuardBot?success={tg_id}",
        "expire": 300,
        "customFields": f"user_{tg_id}",
        "comment": "Оплата подписки CloverVPN",
        "includeService": ["sbp"]
    }
    json_str = json.dumps(data).encode()
    signature = hmac.new(PAYMENT_SECRET_KEY.encode(), json_str, hashlib.sha256).hexdigest()

    headers = {
        'Signature': signature,
        'Accept': 'application/json',
        'Content-Type': 'application/json'
    }
    try:
        response = requests.post("https://api.lava.ru/business/invoice/create", json=data, headers=headers, timeout=10)
        response.raise_for_status()
        result = response.json()
        if result.get("status") == 200 and result.get("status_check"):
            return result["data"]["url"]
        else:
            logging.error(f"Ошибка генерации ссылки: {result}")
            return None
    except requests.exceptions.RequestException as e:
        logging.error(f"Ошибка при запросе оплаты: {e}")
        return None

# === Webhook (обновлённый) ===
@app.route('/webhook', methods=['POST'])
def webhook():
    data = request.json
    logging.info(f"[WEBHOOK] Получен webhook: {data}")

    if not data or data.get('status') != 'paid':
        logging.info("[WEBHOOK] Статус не 'paid', игнорируем.")
        return "Ignored", 200

    order_id = data.get('order_id')
    amount = float(data.get('sum', 0))
    amount_int = int(round(amount))
    logging.info(f"[WEBHOOK] order_id={order_id}, amount={amount}, amount_int={amount_int}")

    
    if not order_id:
        logging.error("[WEBHOOK] ❌ отсутствует order_id")
        return "Bad Request", 400

    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()

    try:
        # 1️⃣ Находим запись по order_id
        c.execute("SELECT tg_id, expiration, vpn_status FROM users WHERE order_id = ?", (order_id,))
        row = c.fetchone()
        logging.info(f"[WEBHOOK] Найден пользователь: {row}")
        if not row:
            logging.warning(f"[WEBHOOK] ❗ Пользователь с order_id {order_id} не найден")
            return "Not Found", 200

        tg_id, exp_str, vpn_status = row
        expiration_old = datetime.fromisoformat(exp_str)

        # 2️⃣ Сколько дней добавляем
        if amount_int == 90:
            days = 30
        elif amount_int == 840:
            days = 365
        else:
            logging.error(f"[WEBHOOK] ❌ Неверная сумма оплаты: {amount}")
            return "Invalid amount", 400

        # 3️⃣ Новая дата истечения
        new_exp = (expiration_old + timedelta(days=days)
                   if vpn_status == 'active'
                   else datetime.utcnow() + timedelta(days=days))

        logging.info(f"[WEBHOOK] Обновляем БД: new_exp={new_exp.isoformat()}, tg_id={tg_id}")
        # 4️⃣ Обновляем БД
        c.execute("""
            UPDATE users
               SET expiration = ?,
                   vpn_status = 'active',
                   payment_status = 'paid',
                   order_id = NULL
             WHERE order_id = ?
        """, (new_exp.isoformat(), order_id))
        conn.commit()
        logging.info(f"[WEBHOOK] БД обновлена для tg_id={tg_id}")

        loop = getattr(bot, "loop", None)
        if loop is None:
            loop = asyncio.get_event_loop()
        logging.info(f"[WEBHOOK] Запускаем update_vpn_expiration для tg_id={tg_id}")

        asyncio.run_coroutine_threadsafe(
            update_vpn_expiration(tg_id, new_exp),
            loop
        )
        logging.info(f"[WEBHOOK] Отправляем сообщение пользователю tg_id={tg_id}")
        asyncio.run_coroutine_threadsafe(
            bot.send_message(
            tg_id,
            f"✅ Оплата прошла! Подписка продлена на {days} дней. До {new_exp.strftime('%d-%m-%Y')}."
            ),
            loop
        )
        logging.info(f"[WEBHOOK] Все действия завершены для tg_id={tg_id}")
      
    except Exception as e:
        logging.exception(f"❌ Ошибка в webhook: {e}")
        return "Internal Server Error", 500

    finally:
        conn.close()

    return "OK", 200

user_notifications = {}

# === Уведомление об окончании ===
async def subscription_checker():
    while True:
        conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
        c = conn.cursor()
        c.execute("SELECT tg_id, expiration, vpn_status FROM users")
        for tg_id, exp_str, vpn_status in c.fetchall():
            expiration = datetime.fromisoformat(exp_str)
            days_left = (expiration - datetime.utcnow()).days
            today = date.today()

            # Уведомление за 3 дня
            if days_left == 3 and vpn_status == 'active':
                if user_notifications.get((tg_id, "warn3")) != today:
                    await bot.send_message(tg_id, "⚠️ Через 3 дня ваша подписка истечет. Не забудьте продлить! \nДля продления жмите 🍀👉 /sub")
                    user_notifications[(tg_id, "warn3")] = today

            # После окончания: до 3 уведомлений
            if days_left < 0 and vpn_status == 'active':
                last_notif_key = (tg_id, "post_expired")
                notif_count = user_notifications.get(last_notif_key, 0)
                if notif_count < 3:
                    await bot.send_message(tg_id, "🍀 Подписка истекла. Вы можете продлить её через 👉 /sub.")
                    user_notifications[last_notif_key] = notif_count + 1
                    if notif_count == 2:  # После третьего уведомления обновляем статус
                        c.execute("UPDATE users SET vpn_status = 'expired' WHERE tg_id = ?", (tg_id,))
                        conn.commit()

            # Обновление статуса после истечения (если не было уведомлений)
            if days_left <= 0 and vpn_status == 'active' and (tg_id, "post_expired") not in user_notifications:
                c.execute("UPDATE users SET vpn_status = 'expired' WHERE tg_id = ?", (tg_id,))
                conn.commit()

        conn.close()
        await asyncio.sleep(CHECK_INTERVAL_HOURS * 3600)

async def update_vpn_expiration(tg_id: int, new_expiration: datetime):
    try:        
        logging.info(f"[XUI] Начинаем update_vpn_expiration для tg_id={tg_id}, new_expiration={new_expiration}")
        
        api = Api(host=XUI_HOST, username=XUI_USERNAME, password=XUI_PASSWORD, use_tls_verify=True)

        api.login()
        logging.info(f"[XUI] Успешный login для tg_id={tg_id}")

        # 🗂 Получаем UUID из локальной базы
        conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
        c = conn.cursor()
        c.execute("SELECT uuid FROM users WHERE tg_id = ?", (tg_id,))
        result = c.fetchone()
        conn.close()

        if not result:
            logging.warning(f"[XUI] Нет пользователя в БД для tg_id={tg_id}")
            return

        uuid_ = result[0]
        logging.info(f"[XUI] UUID из БД: {uuid_} для tg_id={tg_id}")

        # 🔎 Получаем клиента по email (но XUI баг — client.id = None)
        client_by_email = api.client.get_by_email(str(tg_id))

        xui_success = False
        if client_by_email:
            # ⛏ Получаем правильный UUID из inbound
            inbound = api.inbound.get_by_id(INBOUND_ID)
            clients = inbound.settings.clients if hasattr(inbound.settings, "clients") else []
            client_in_inbound = next((c for c in clients if c.email == str(tg_id)), None)

            if client_in_inbound:
                client_by_email.id = client_in_inbound.id  # 🔧 Чиним ID
                client_by_email.expiry_time = int(new_expiration.timestamp() * 1000)

                logging.info(f"[XUI] Обновляем клиента в XUI: id={client_by_email.id}, expiry={client_by_email.expiry_time}")
                api.client.update(client_by_email.id, client_by_email)
                xui_success = True
            else:
                # 😢 Если даже в inbound нет клиента — создаём заново
                logging.warning(f"[XUI] Нет клиента в inbound, создаём заново для tg_id={tg_id}")
                new_client = Client(
                    id=uuid_,
                    email=str(tg_id),
                    enable=True,
                    expiry_time=int(new_expiration.timestamp() * 1000)
                )
                api.client.add(INBOUND_ID, [new_client])
                xui_success = True
        else:
            # 🛠 Полностью пересоздаём клиента, если вообще не найден
            logging.warning(f"[XUI] Нет клиента по email, создаём нового для tg_id={tg_id}")
            new_client = Client(
                id=uuid_,
                email=str(tg_id),
                enable=True,
                expiry_time=int(new_expiration.timestamp() * 1000)
            )
            api.client.add(INBOUND_ID, [new_client])
            xui_success = True
            logging.info(f"New client added for tg_id={tg_id}, ID={new_client.id}")

        # 💾 Обновляем expiration в БД
        if xui_success:
            conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
            c = conn.cursor()
            c.execute("UPDATE users SET expiration = ? WHERE tg_id = ?", (new_expiration.isoformat(), tg_id))
            conn.commit()
            conn.close()
            logging.info(f"[XUI] DB expiration обновлен для tg_id={tg_id}")
        else:
            logging.error(f"[XUI] XUI update failed для tg_id={tg_id}, DB не обновлен.")

    except Exception as e:
        logging.error(f"[XUI] Error in update_vpn_expiration для tg_id={tg_id}: {str(e)}\n{traceback.format_exc()}")
# === Обработчики ===
@dp.message_handler(commands=["start"])
async def send_welcome(msg: types.Message):
    #-------------------------------рефералка------------------------------------------------------
    ref_msg = False
    tg_id = msg.chat.id
    
    try:
        args = msg.get_args()
    except Exception:
        args = ""
        
    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()

    if args.startswith("ref_"):
        referrer_id = int(args[4:])

        c.execute("SELECT ref_by_tg_id FROM users WHERE tg_id = ?", (tg_id,))
        row = c.fetchone()

        if row is None:
            c.execute("INSERT INTO users (tg_id, uuid, expiration, ref_by_tg_id, vpn_status) VALUES (?, ?, ?, ?, ?)",
                      (tg_id, str(uuid4()), datetime.utcnow().isoformat(), referrer_id, "inactive"))
            conn.commit()
            ref_msg = True
        else:
            logging.info(f"Пользователь уже зарегистрирован.")

    conn.close()
    #-------------------------------рефералка------------------------------------------------------
    tg_id = msg.chat.id
    username = f"@{msg.from_user.username}" if msg.from_user.username else f"@User_{tg_id}"
    logging.info(f"🤖 Пользователь {username} запустил бота\nЕго ID: {tg_id}")
    await bot.send_message(ADMIN_ID, f"🤖 Пользователь {username} запустил бота\nЕго ID: {tg_id}")
    user_name = msg.from_user.first_name or "Пользователь"
    welcome_text = (
        f"🍀Привет, {user_name}!\n\n"
        "Добро пожаловать в *CloverVPN* — твой быстрый и безопасный доступ в интернет! 🚀\n\n"
        "🔹 *Скорость до 1 ГБ/с*\n"
        "🔹 *Полная анонимность и защита*\n"
        "🔹 *Установка за 10 секунд*\n"
        "🔹 *Подходит для всей семьи*\n"
        "🔹 *Оплата по СБП*\n"
        "🔹 *Никакой рекламы*\n\n"
        "_👇 Жми кнопку «Получить VPN»!_"
    )
    if ref_msg:
        welcome_text += ("\n\n🎁 +7 дней за использование реферальной ссылки!")
    photo_path = os.path.join(PDF_PATH, "ChatGPTImage.png")
    if os.path.exists(photo_path):
        with open(photo_path, "rb") as photo:
            await bot.send_photo(msg.chat.id, photo, welcome_text, parse_mode="Markdown", reply_markup=get_main_menu())
    else:
        await msg.answer(welcome_text, parse_mode="Markdown", reply_markup=get_main_menu())

@dp.message_handler(commands=["my"])
async def my(msg: types.Message):
    tg_id = msg.chat.id
    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("SELECT uuid, expiration, vpn_status FROM users WHERE tg_id = ?", (tg_id,))
    row = c.fetchone()
    conn.close()

    if not row:
        await bot.send_message(tg_id, "❌ У вас нет подписки.")
        return

    uuid_, exp_str, vpn_status = row
    expiration = datetime.fromisoformat(exp_str)
    delta = expiration - datetime.utcnow()

    human_status = "Активный" if vpn_status == "active" else "Неактивен"
    total_seconds = int(delta.total_seconds())

    # Расчёт дней и часов
    if total_seconds > 0:
        days = total_seconds // 86400
        hours = (total_seconds % 86400) // 3600
        remaining_text = f"⏳ Осталось: *{days} д. {hours} ч.*"
    else:
        remaining_text = "⚠️ Подписка истекла. Жми 👉 /sub"

    status_text = (
        f"🔍 *Статус вашей подписки:*\n\n"
        f"🔑 UUID: `{uuid_}`\n"
        f"📅 Истекает: *{expiration.strftime('%d-%m-%Y %H:%M')}*\n"
        f"📡 Статус: *{human_status}*\n"
        f"{remaining_text}"
    )
    
    status_menu = InlineKeyboardMarkup()
    status_menu.add(InlineKeyboardButton("🌟 Моя реф. ссылка", callback_data="refer"))
    status_menu.add(InlineKeyboardButton("ℹ️ Помощь", callback_data="help"))

    await bot.send_message(
        tg_id,
        status_text,
        parse_mode="Markdown",
        reply_markup=status_menu
    )

@dp.message_handler(commands=["sub"])
async def show_tariffs(msg: types.Message):
    tariffs = (
        "*🍀 Доступные тарифы от CloverVPN*\n\n"
        "_Выберите удобный тариф и подключайтесь к VPN за пару секунд! ⚡_\n\n"
        "*🌟 Тариф \"Месячный\"*\n"
        "💰 *90₽ / месяц*\n"
        "📅 Срок: *1 месяц*\n\n"
        "*🌟 Тариф \"Годовой\"*\n"
        "💰 *70₽ / месяц* (всего *840₽ в год*)\n"
        "📅 Срок: *12 месяцев*\n"
        "🎁 *Экономия 20%*\n\n"
        "💳 *Оплата через СБП — быстро и безопасно*\n\n"
        "_👇 Выберите тариф и нажмите кнопку ниже для формирования ссылки на оплату:_\n"
    )
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("💸 1 месяц (90 руб)", callback_data="pay_90"))
    markup.add(InlineKeyboardButton("💸 1 год (840 руб)", callback_data="pay_840"))
    await bot.send_message(msg.chat.id, tariffs, reply_markup=markup, parse_mode="Markdown")

@dp.callback_query_handler(lambda call: call.data.startswith("pay_"))
async def process_payment(call):
    
    tg_id = call.message.chat.id
    await bot.answer_callback_query(call.id)

    try:
        amount = float(call.data.split("_")[1])
    except ValueError as e:
        await bot.send_message(tg_id, "❌ Некорректные данные тарифа. Свяжитесь с @CloverVPNSupport.")
        return   

    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("SELECT uuid, expiration, payment_status FROM users WHERE tg_id = ?", (tg_id,))
    existing = c.fetchone()
    if existing and existing[2] == 'pending':
        await bot.send_message(
            tg_id,
            "⏳ У вас уже есть неоплаченный заказ.\nПожалуйста, завершите оплату или подождите, пока он истечёт."
        )
        return
    existing_3xui = False
    try:
        api = Api(host=XUI_HOST, username=XUI_USERNAME, password=XUI_PASSWORD, use_tls_verify=True)
        api.login()
        client = api.client.get_by_email(str(tg_id))
        logging.info(f"👤 Клиент с email={tg_id} уже существует в XUI: {client}")
        existing_3xui = True

    except Exception as e:
        logging.info(f"✅ Клиент с email={tg_id} не найден в XUI — будет создан позже.^^^^ {e}")
    
    if existing and existing_3xui:
        order_id = f"order_{uuid4()}_{tg_id}"
        payment_url = generate_payment_link(tg_id, amount, order_id)
        
        if not payment_url:
            await bot.send_message(tg_id, "❌ Ошибка при создании ссылки для оплаты. Свяжитесь с @CloverVPNSupport.")
            logging.error(f"Не удалось сгенерировать payment_url для user_id={tg_id}")
            return
        markup = InlineKeyboardMarkup()
        markup.add(InlineKeyboardButton("🚀 Оплатить сейчас", url=payment_url))
        c.execute("""
            UPDATE users
            SET order_id = ?, amount = ?, vpn_status = 'inactive', payment_status = 'pending'
            WHERE tg_id = ?
        """, (order_id, amount, tg_id))
    else:
        caption = (
            "🍀_Перед оплатой нажмите кнопку «Получить VPN»_!"
        )
        await bot.send_message(tg_id, caption, parse_mode="Markdown")
        return

    conn.commit()
    conn.close()

    caption = (
        f"💰 **Оплата подписки CloverVPN**\n\n"
        f"Вы выбрали тариф на {int(amount/70) if amount == 840 else 1} {'год' if amount == 840 else 'месяц'} за {amount} руб!\n\n"
        "📲 **Шаги оплаты:**\n"
        "1. Нажмите на кнопку ниже и оплатите через СБП.\n"
        "2. После оплаты VPN активируется автоматически.\n"
        "⏳ Срок действия ссылки: 5 часов.\n\n"
        "💡 Если оплата не прошла, напишите @CloverVPNSupport."
    )
    
    try:
        with open(f"{PDF_PATH}ChatGPTImage.png", "rb") as photo:
            await bot.send_photo(tg_id, photo=photo, caption=caption, reply_markup=markup, parse_mode="Markdown")
    except Exception as e:
        logging.warning(f"❗ Ошибка при отправке фото: {e}")
        await bot.send_message(tg_id, caption, reply_markup=markup, parse_mode="Markdown")

async def create_or_link_vless(tg_id: int, days: int) -> str:
    api = Api(host=XUI_HOST, username=XUI_USERNAME, password=XUI_PASSWORD, use_tls_verify=True)
    api.login()
    
    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("SELECT uuid, expiration FROM users WHERE tg_id = ?", (tg_id,))
    row = c.fetchone()

    new_exp = datetime.utcnow() + timedelta(days=days)
    new_uuid = str(uuid4())

    if row:
        uuid_, _ = row
        try:
            client_by_email = api.client.get_by_email(str(tg_id))

            inbound = api.inbound.get_by_id(INBOUND_ID)
            real_client = next((c for c in inbound.settings.clients if c.email == str(tg_id)), None)

            if client_by_email and real_client:
                vpn_link = generate_vless_link(uuid_, inbound, tg_id)
                conn.close()
                # щас в бд я инактив и pending. И мне при нажатии Получить впн еще раз говорит будто я впервые получаю. 
                # Скорее всего работает этот ретурн
                # и код выше не работает
                # я есть и в бд и в клиенте и мне дают ссылку, но проблема в buy_vpn где if на activated
                return vpn_link
        except Exception as e:
            logging.warning(f"❗ Ошибка при проверке XUI: {e}")

    # 🆕 Если нет в БД или в XUI — создаём нового
    new_uuid = str(uuid4())
    new_exp = datetime.utcnow() + timedelta(days=days)
    expiration_ts = int(new_exp.timestamp() * 1000)
    
    if not row:
        # Нет в БД — вставляем
        c.execute("INSERT INTO users (tg_id, uuid, expiration, vpn_status) VALUES (?, ?, ?, ?)",
                  (tg_id, new_uuid, new_exp.isoformat(), 'active'))
        uuid_ = new_uuid
    else:
        # В БД есть, но в XUI нет — обновим expiration
        uuid_ = row[0]
        c.execute("UPDATE users SET expiration = ?, vpn_status = 'active' WHERE tg_id = ?",
                  (new_exp.isoformat(), tg_id))

    conn.commit()
    conn.close()

    # Добавляем клиента в XUI
    new_client = Client(id=uuid_, email=str(tg_id), enable=True, expiry_time=expiration_ts)
    api.client.add(INBOUND_ID, [new_client])

    inbound = api.inbound.get_by_id(INBOUND_ID)
    vpn_link = generate_vless_link(uuid_, inbound, tg_id)
    return vpn_link

def generate_vless_link(uuid_: str, inbound, tg_id: int) -> str:
    public_key = inbound.stream_settings.reality_settings["settings"]["publicKey"]
    sni = inbound.stream_settings.reality_settings["serverNames"][0]
    sid = inbound.stream_settings.reality_settings["shortIds"][0]
    domain = XUI_HOST.replace("https://", "").split(":")[0]

    return (
        f"vless://{uuid_}@{domain}:{inbound.port}"
        f"?type=tcp&security=reality&fp=chrome&pbk={public_key}&sni={sni}&sid={sid}&spx=%2F#VPN-{tg_id}"
    )

@dp.message_handler(commands=["buy_vpn"])
async def buy_vpn(msg: types.Message):
    tg_id = msg.chat.id
    username = f"@{msg.from_user.username}" if msg.from_user.username else f"@User_{tg_id}"
    logging.info(f"🤖 User {username} requested VPN, tg_id={tg_id}")

    # Получаем данные пользователя
    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("SELECT uuid, expiration, ref_by_tg_id, vpn_status FROM users WHERE tg_id = ?", (tg_id,))
    row = c.fetchone()
    conn.close()

    referrer_id = None
    if row and row[2]:
        referrer_id = row[2]
        # Очищаем поле, чтобы не начислять бонус повторно
        conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
        c = conn.cursor()
        c.execute("UPDATE users SET ref_by_tg_id = NULL WHERE tg_id = ?", (tg_id,))
        conn.commit()
        conn.close()

    total_days = 14 if referrer_id else 7

    if not row:
        # Новый пользователь — создаём конфиг
        vpn_link = await create_or_link_vless(tg_id, total_days)
        user_status = "new"
    else:
        uuid, _, _, status = row

        if status == "inactive":
            # Зарегистрирован, но не активировал — создаём конфиг
            vpn_link = await create_or_link_vless(tg_id, total_days)
            user_status = "activated"
        elif status == "expired":
            # Истекла подписка — не даём доступ, предлагаем продлить
            await bot.send_message(tg_id, "🍀 Срок вашей VPN-подписки истёк.\n\nЧтобы продлить — нажмите /sub")
            return
        else:
            api = Api(host=XUI_HOST, username=XUI_USERNAME, password=XUI_PASSWORD, use_tls_verify=True)
            api.login()
            inbound = api.inbound.get_by_id(INBOUND_ID)
            vpn_link = generate_vless_link(uuid, inbound, tg_id)
            user_status = "already_active"

    # Общая клавиатура
    download_menu = InlineKeyboardMarkup()
    download_menu.add(
        InlineKeyboardButton("📱 Android", url="https://play.google.com/store/apps/details?id=com.v2raytun.android"),
        InlineKeyboardButton("🍏 iOS", url="https://apps.apple.com/en/app/v2raytun/id6476628951")
    )
    download_menu.add(
        InlineKeyboardButton("💻 Windows", url="https://v2raytun.com/"),
        InlineKeyboardButton("✅ Готово!", callback_data="done")
    )

    if user_status in ("new", "activated"):
        caption = (
            "**🍀 Поздравляем, вы активировали пробный период CloverVPN!**\n\n"
        )
        if referrer_id:
            caption += "🎉 Вы использовали реферальную ссылку и получили +7 дней бонус! Итоговый срок: 14 дней.\n\n"
        else:
            caption += "Внимание: пробный период на 7 дней. После окончания — продлите через /sub.\n\n"

        caption += (
            "Ваш VPN уже готов. Следуйте этим шагам:\n"
            "1️⃣ Установите приложение **V2RayTun** 👇👇👇\n"
            "2️⃣ Скопируйте vless ссылку ниже.\n"
            "3️⃣ Откройте приложение, нажмите '+', вставьте ссылку и подключитесь.\n\n"
            "🍀 Спасибо, что выбрали нас!"
        )
    else:
        caption = (
            "**🍀 Ваш VPN уже активен!**\n\n"
            "1️⃣ Установите приложение **V2RayTun** 👇👇👇\n"
            "2️⃣ Скопируйте vless ссылку ниже.\n"
            "3️⃣ Откройте приложение, нажмите '+', вставьте ссылку и подключитесь.\n\n"
            "Для продления — /sub\nУзнать статус — /my"
        )

    # Отправка сообщения с ссылкой
    await bot.send_message(
        tg_id,
        f"{caption}\n\n🔗 VLESS-ссылка:\n```{vpn_link}```",
        parse_mode="Markdown",
        reply_markup=download_menu
    )

    # 🎁 Начисляем бонус пригласившему
    if referrer_id:
        conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
        c = conn.cursor()
        c.execute("SELECT expiration FROM users WHERE tg_id = ?", (referrer_id,))
        ref_row = c.fetchone()
        conn.close()

        if ref_row:
            ref_exp = datetime.fromisoformat(ref_row[0])
            new_exp = max(ref_exp, datetime.utcnow()) + timedelta(days=7)
            await update_vpn_expiration(referrer_id, new_exp)
            await bot.send_message(referrer_id, "🎁 +7 дней за приглашение друга!")

@dp.message_handler(commands=["add_promo"])
async def add_promo(msg: types.Message):
    if msg.chat.id != ADMIN_ID:
        await msg.answer("⛔️ Доступ запрещен.")
        return

    parts = msg.get_args().strip().split()
    if len(parts) != 2:
        await msg.answer("❌ Пример использования: /add_promo MYCODE 7")
        return

    code, days_str = parts
    code = code.strip().lower()
    
    try:
        days = int(days_str)
        if days <= 0:
            raise ValueError
    except ValueError:
        await msg.answer("❌ Количество дней должно быть целым числом > 0")
        return

    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()

    try:
        c.execute("INSERT INTO promo_codes (code, days) VALUES (?, ?)", (code, days))
        conn.commit()
        await msg.answer(f"✅ Промокод `{code}` на {days} дней добавлен.", parse_mode="Markdown")
    except sqlite3.IntegrityError:
        await msg.answer("❌ Промокод с таким именем уже существует.")
    finally:
        conn.close()

@dp.message_handler(commands=["promo"])
async def activate_promo(msg: types.Message):
    tg_id = msg.chat.id
    args = msg.get_args().strip().lower()
    if not args:
        await msg.answer("🍀 Введите промокод: /promo MYCODE")
        return

    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()

    # Проверка: существует ли промокод
    c.execute("SELECT days FROM promo_codes WHERE code = ?", (args,))
    promo = c.fetchone()
    if not promo:
        await msg.answer("💤 Неверный или уже использованный промокод.")
        conn.close()
        return

    # Проверка: есть ли пользователь
    c.execute("SELECT expiration FROM users WHERE tg_id = ?", (tg_id,))
    user = c.fetchone()
    if not user:
        await msg.answer("У вас ещё нет vpn. Нажмите '🍀 Получить VPN'.")
        conn.close()
        return

    c.execute("SELECT 1 FROM promo_usages WHERE tg_id = ? AND promo_code = ?", (tg_id, args))
    already_used = c.fetchone()

    if already_used:
        await msg.answer("❌ Вы уже использовали этот промокод.")
        conn.close()
        return

    # ✅ Обновляем подписку в БД
    new_exp = datetime.fromisoformat(user[0]) + timedelta(days=promo[0])
    c.execute("UPDATE users SET expiration = ? WHERE tg_id = ?", (new_exp.isoformat(), tg_id))
    c.execute("INSERT INTO promo_usages (tg_id, promo_code, used_at) VALUES (?, ?, ?)",
          (tg_id, args, datetime.utcnow().isoformat()))
    conn.commit()
    conn.close()

    # 🔁 Продлеваем в XUI (3x-ui)
    await update_vpn_expiration(tg_id, new_exp)
   
    await msg.answer(f"🍀 Поздравляем, промокод активирован! +{promo[0]} дней подписки. \n\n_Жмите 👉 /my чтобы узнать статус!_",
            parse_mode="Markdown")

@dp.message_handler(commands=["renew"])
async def renew_subscription(msg: types.Message):
    tg_id = msg.chat.id
    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("SELECT expiration, vpn_status FROM users WHERE tg_id = ?", (tg_id,))
    result = c.fetchone()
    conn.close()

    if not result:
        await msg.answer("❌ Конфигурация не найдена! Нажмите '🍀 Получить VPN'.")
        return

    exp_str, status = result
    expiration = datetime.fromisoformat(exp_str)
    days_left = (expiration - datetime.utcnow()).days

    if status == 'active' and days_left > 14:
        await msg.answer("❌ Продление доступно за 14 дней до истечения или после истечения.")
        return

    await show_tariffs(msg)  # Предложить тарифы для оплаты

@dp.message_handler(commands=["refer"])
async def show_referral_link(msg: types.Message):
    tg_id = msg.chat.id
    username = f"@{msg.from_user.username}" if msg.from_user.username else f"@User_{tg_id}"
    logging.info(f"🤖 Пользователь {username} запросил реферальную ссылку\nЕго ID: {tg_id}")

    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("SELECT ref_by_tg_id FROM users WHERE tg_id = ?", (tg_id,))
    row = c.fetchone()
    conn.close()

    if row is not None:
        bot_username = (await bot.get_me()).username  # fix await
        referral_link = f"https://t.me/{bot_username}?start=ref_{tg_id}"
        await msg.answer(
            f"📣 Ваша реферальная ссылка:\n`{referral_link}`\n\n"
            "Скопируйте ее и отправьте вашему другу! "
            "Получайте *+7 дней* подписки за каждого!\n"
            "Друг тоже получит *+7 дней* как *бонус*.",
            parse_mode="Markdown"
        )
    else:
        await msg.answer(
            "❌ Вы ещё не зарегистрированы!\n"
            "Начните с команды /start, чтобы активировать пробный период и получить реферальную ссылку."
        )

@dp.message_handler(commands=["stats"])
async def stats(msg: types.Message):
    if msg.chat.id != ADMIN_ID:
        return await msg.answer("⛔️ Нет доступа.")
    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()

    c.execute("SELECT COUNT(*) FROM users")
    total = c.fetchone()[0]

    c.execute("SELECT COUNT(*) FROM users WHERE vpn_status = 'active'")
    active = c.fetchone()[0]

    c.execute("SELECT COUNT(*) FROM users WHERE payment_status = 'paid'")
    paid = c.fetchone()[0]

    conn.close()

    await msg.answer(f"📊 Статистика:\n\n👤 Всего пользователей: {total}\n✅ Активных: {active}\n💰 Оплативших: {paid}")

@dp.message_handler(commands=["top_referrers"])
async def top_referrers(msg: types.Message):
    if msg.chat.id != ADMIN_ID:
        return await msg.answer("⛔️ Нет доступа.")
    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()

    c.execute("""
        SELECT ref_by_tg_id, COUNT(*) as invites
        FROM users
        WHERE ref_by_tg_id IS NOT NULL
        GROUP BY ref_by_tg_id
        ORDER BY invites DESC
        LIMIT 10
    """)
    rows = c.fetchall()
    conn.close()

    if not rows:
        await msg.answer("❌ Пока нет приглашённых пользователей.")
    else:
        text = "🏆 Топ-рефералы:\n"
        for idx, (tg_id, invites) in enumerate(rows, 1):
            text += f"{idx}. `{tg_id}` — {invites} приглашений\n"
        await msg.answer(text, parse_mode="Markdown")

@dp.message_handler(commands=["help"])
async def help_command(msg: types.Message):
    help_text = (
        "📌 *Команды CloverVPN:*\n\n"
        "/start — Главное меню\n"
        "/help — Помощь по командам\n"
        "/buy_vpn — Получить VPN\n"
        "/my — Статус вашей подписки\n"
        "/sub — Тарифы для оплаты\n"
        "/promo код — Ввести промокод\n"
        "/refer — Ваша реферальная ссылка\n\n"
        "💬 _Для получения помощи свяжитесь с нами: @CloverVPNSupport_"
    )
# 📖 Документы и информация:
#         - /refund — Условия возврата и отмены платежа
#         - /privacy — Политика обработки персональных данных
#         - /terms — Договор оферты
#         Для получения помощи свяжитесь с нами: @CloverVPNSupport

    await bot.send_message(msg.chat.id, help_text, parse_mode="Markdown")

# === Вспомогательная функция для меню ===
def get_main_menu():
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("🔑 Получить VPN", callback_data="buy_vpn"))
    # kb.add(InlineKeyboardButton("💫 Мой статус", callback_data="my"))
    kb.add(InlineKeyboardButton("🆎 Ввести промокод", callback_data="promo"))
    kb.add(InlineKeyboardButton("🌟 Моя реф. ссылка", callback_data="refer"))
    # kb.add(InlineKeyboardButton("📖 Инструкция", callback_data="instruction"))
    kb.add(InlineKeyboardButton("📞 Поддержка", callback_data="support"))
    return kb

# === Обработчики callback ===
@dp.callback_query_handler(lambda c: c.data == "buy_vpn")
async def handle_buy_vpn(callback: types.CallbackQuery):
    await buy_vpn(callback.message)
    await update_menu(callback.message)

@dp.callback_query_handler(lambda c: c.data == "help")
async def handle_help(callback: types.CallbackQuery):
    await help_command(callback.message)
    await update_menu(callback.message)
    
@dp.callback_query_handler(lambda c: c.data == "my")
async def handle_my(callback: types.CallbackQuery):
    await my(callback.message)
    await update_menu(callback.message)
    
@dp.callback_query_handler(lambda c: c.data == "promo")
async def handle_promo(callback: types.CallbackQuery):
    await callback.message.answer("Введите промокод в формате: /promo CLOVER100")
    await update_menu(callback.message)
    
@dp.callback_query_handler(lambda c: c.data == "refer")
async def handle_refer(callback: types.CallbackQuery):
    await show_referral_link(callback.message)
    await update_menu(callback.message)    

@dp.callback_query_handler(lambda c: c.data == "done")
async def handle_done(callback: types.CallbackQuery):
    tg_id = callback.message.chat.id
    conn = sqlite3.connect("vpn_users.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("SELECT uuid, expiration, vpn_status FROM users WHERE tg_id = ?", (tg_id,))
    row = c.fetchone()
    conn.close()

    if not row:
        await bot.send_message(tg_id, "❌ У вас нет подписки.")
        return

    uuid_, exp_str, vpn_status = row
    expiration = datetime.fromisoformat(exp_str)
    delta = expiration - datetime.utcnow()

    human_status = "Активный" if vpn_status == "active" else "Неактивен"
    total_seconds = int(delta.total_seconds())

    # Расчёт дней и часов
    if total_seconds > 0:
        days = total_seconds // 86400
        hours = (total_seconds % 86400) // 3600
        remaining_text = f"⏳ Осталось: *{days} д. {hours} ч.*"
    else:
        remaining_text = "⚠️ Подписка истекла. Жми 👉 /sub"

    # Текст сообщения
    status_text = (
        f"🔍 *Статус вашей подписки:*\n\n"
        f"🔑 UUID: `{uuid_}`\n"
        f"📅 Истекает: *{expiration.strftime('%d-%m-%Y %H:%M')}*\n"
        f"📡 Статус: *{human_status}*\n"
        f"{remaining_text}"
    )

    # Инлайн-меню
    status_menu = InlineKeyboardMarkup()
    status_menu.add(InlineKeyboardButton("🌟 Моя реф. ссылка", callback_data="refer"))
    status_menu.add(InlineKeyboardButton("ℹ️ Помощь", callback_data="support"))

    await bot.send_message(
        tg_id,
        status_text,
        parse_mode="Markdown",
        reply_markup=status_menu
    )

@dp.callback_query_handler(lambda c: c.data == "instruction")
async def handle_instruction(callback: types.CallbackQuery):
    await callback.message.answer("""
📖 **🍀Инструкция по подключению:**
"1️⃣ Установите приложение **V2RayTun** или любое другое для Vless протокола\n"
        "[Android](https://play.google.com/store/apps/details?id=com.v2raytun.android) | "
        "[iOS](https://apps.apple.com/en/app/v2raytun/id6476628951) | [Windows](https://v2raytun.com/)\n"
"2️⃣ Скопируйте vless, полученную после создания вашего VPN.\n"
"3️⃣ Откройте приложение, нажмите '+' и вставьте вашу ссылку из буфера обмена. Подключитесь и наслаждайтесь!\n\n"
        """, parse_mode="Markdown")
    await update_menu(callback.message)

@dp.callback_query_handler(lambda c: c.data == "support")
async def handle_support(callback: types.CallbackQuery):
    await callback.message.answer("📞 Свяжитесь с поддержкой: @CloverVPNSupport или жмите /help")
    await update_menu(callback.message)

# === Вспомогательная функция для обновления меню ===
async def update_menu(message: types.Message):
    current_markup = message.reply_markup
    new_markup = get_main_menu()
    if not current_markup or current_markup.inline_keyboard != new_markup.inline_keyboard:
        await message.edit_reply_markup(reply_markup=new_markup)

# === Запуск ===
if __name__ == "__main__":
    init_db()
    import threading
    threading.Thread(target=lambda: app.run(
        host='0.0.0.0',
        port=5000,
        ssl_context=('/etc/letsencrypt/live/webhook.4505495-pd17603.twc1.net/fullchain.pem', 
                     '/etc/letsencrypt/live/webhook.4505495-pd17603.twc1.net/privkey.pem')
    )).start()
    loop = asyncio.get_event_loop()
    loop.create_task(subscription_checker())
    executor.start_polling(dp, skip_updates=True)
