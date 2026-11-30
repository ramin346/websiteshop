import io
import logging
import os
import re
import subprocess
import time
from pathlib import Path

import requests

from common import ADMINS, STATUS, db, initialize

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
AGE_RECIPIENT = os.environ["BACKUP_AGE_RECIPIENT"]
BACKUP_ADMIN = int(os.environ["BACKUP_ADMIN_ID"])
CONTROL = Path("/control")
DRAFTS = {}
HTTP = requests.Session()
INTERVAL = 12 * 60 * 60


def telegram(method, data, files=None, timeout=12):
    try:
        response = HTTP.post(f"https://api.telegram.org/bot{TOKEN}/{method}",
                             data=data if files else None, json=None if files else data,
                             files=files, timeout=timeout).json()
    except (requests.RequestException, ValueError):
        raise RuntimeError("ارتباط با تلگرام برقرار نشد.") from None
    if not response.get("ok"):
        raise RuntimeError(f"خطای تلگرام ({response.get('error_code')})")
    return response["result"]


def send(admin, message, rows=None):
    data = {"chat_id": admin, "text": message}
    if rows:
        data["reply_markup"] = {"inline_keyboard": rows}
    return telegram("sendMessage", data)


def button(text, action):
    return {"text": text, "callback_data": action}


def menu_button():
    return button("🏠 منوی مدیریت", "menu:start")


MENU_ACTIONS = {
    "menu:start": "/start",
    "menu:add": "/add",
    "menu:products": "/products",
    "menu:orders": "/orders",
    "menu:backup": "/backup",
    "menu:update": "/update",
    "menu:help": "/help",
    "menu:cancel": "/cancel",
}


def show_menu(admin):
    return send(admin, "مدیریت فروشگاه نوارا\nیکی از گزینه‌ها را انتخاب کن.", [
        [button("🛍 محصولات", "menu:products"), button("➕ افزودن محصول", "menu:add")],
        [button("📦 سفارش‌ها", "menu:orders")],
        [button("💾 دریافت بکاپ", "menu:backup"), button("🔄 به‌روزرسانی", "menu:update")],
        [button("راهنمای دستورها", "menu:help")],
    ])


def show_order(admin, order_id):
    with db() as conn:
        order = conn.execute("SELECT * FROM orders WHERE id=%s", (order_id,)).fetchone()
    if not order:
        return send(admin, "سفارش پیدا نشد.")
    status = order["status"]
    rows = []
    if status == "pending":
        rows.append([button("تأیید پرداخت", f"paid:{order_id}")])
    if status == "processing":
        rows.append([button("تحویل سفارش", f"deliver:{order_id}")])
    if status in ("pending", "processing"):
        rows.append([button("لغو سفارش", f"cancel:{order_id}")])
    rows.append([menu_button()])
    return send(admin, f"سفارش {order_id} · {order['product_name']}\n"
                f"{order['price']:,} تومان · {STATUS[status]}\n"
                f"ایمیل: {order['email']}\nشماره پرداخت: {order['reference']}", rows)


def change_order(admin, order_id, before, after, delivery=None):
    with db() as conn:
        result = conn.execute("""
            UPDATE orders SET status=%s, delivery=%s
            WHERE id=%s AND status=ANY(%s)
        """, (after, delivery, order_id, before))
        changed = result.rowcount > 0
    send(admin, "وضعیت سفارش ثبت شد." if changed else "وضعیت سفارش قبلاً تغییر کرده است.")
    show_order(admin, order_id)


def backup(admin):
    name = time.strftime("navara-%Y%m%d-%H%M%SZ.dump.age", time.gmtime())
    with subprocess.Popen(["pg_dump", "-Fc", "--no-owner", "--no-acl", "--dbname", os.environ["DATABASE_URL"]],
                          stdout=subprocess.PIPE) as dump:
        try:
            encrypted = subprocess.run(["age", "-r", AGE_RECIPIENT], stdin=dump.stdout,
                                       stdout=subprocess.PIPE, check=True, timeout=180).stdout
            if dump.wait(timeout=5):
                raise RuntimeError("ساخت بکاپ ناموفق بود.")
        finally:
            if dump.poll() is None:
                dump.kill()
    telegram("sendDocument", {"chat_id": admin, "caption": "بکاپ رمزنگاری‌شده پایگاه داده"},
             files={"document": (name, io.BytesIO(encrypted))}, timeout=100)


def setting(key):
    with db() as conn:
        result = conn.execute("SELECT value FROM settings WHERE name=%s", (key,)).fetchone()
    return result["value"] if result else None


def save_setting(key, value):
    with db() as conn:
        conn.execute("""
            INSERT INTO settings VALUES (%s,%s)
            ON CONFLICT (name) DO UPDATE SET value=EXCLUDED.value
        """, (key, str(value)))


def notifications():
    with db() as conn:
        pending = conn.execute("SELECT * FROM notices WHERE NOT sent ORDER BY order_id LIMIT 20").fetchall()
    for item in pending:
        if item["admin_id"] in ADMINS:
            try:
                show_order(item["admin_id"], item["order_id"])
            except RuntimeError:
                logging.warning("Order notification could not be sent to admin %s", item["admin_id"])
                continue
        with db() as conn:
            conn.execute("UPDATE notices SET sent=true WHERE order_id=%s AND admin_id=%s",
                         (item["order_id"], item["admin_id"]))


def callback(admin, action):
    if action in MENU_ACTIONS:
        return message(admin, MENU_ACTIONS[action])
    if action == "update":
        if not (CONTROL / "enabled").exists():
            return send(admin, "سرویس به‌روزرسانی سرور هنوز فعال نشده است.")
        try:
            (CONTROL / "request").touch(exist_ok=False)
        except FileExistsError:
            return send(admin, "درخواست به‌روزرسانی در صف است.")
        return send(admin, "درخواست ثبت شد. نتیجه پس از بررسی سرور ارسال می‌شود.")
    verb, _, raw_id = action.partition(":")
    if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 18:
        return
    order_id = int(raw_id)
    if verb == "open":
        return show_order(admin, order_id)
    if verb == "paid":
        change_order(admin, order_id, ["pending"], "processing")
    elif verb == "cancel":
        change_order(admin, order_id, ["pending", "processing"], "cancelled")
    elif verb == "deliver":
        DRAFTS[admin] = ("delivery", order_id)
        send(admin, "متن تحویل را بفرست. پس از پیش‌نمایش آن را تأیید کن.",
             [[button("انصراف", "menu:cancel")]])
    elif verb == "confirm" and admin in DRAFTS:
        kind, value = DRAFTS[admin]
        if kind == "preview" and value[0] == order_id:
            change_order(admin, order_id, ["processing"], "delivered", value[1])
            DRAFTS.pop(admin, None)


def message(admin, text):
    command, _, args = text.partition(" ")
    command = command.split("@", 1)[0]
    if command == "/start":
        return show_menu(admin)
    if command == "/help":
        return send(admin, "/add افزودن محصول\n/products فهرست محصولات\n"
                    "/price شناسه قیمت\n/toggle شناسه\n/orders فهرست سفارش‌ها\n"
                    "/order شماره\n/backup بکاپ\n/update به‌روزرسانی\n/cancel انصراف", [[menu_button()]])
    if command == "/cancel":
        DRAFTS.pop(admin, None)
        return send(admin, "عملیات جاری لغو شد.", [[menu_button()]])
    if command in ("/update", "/updaete"):
        return send(admin, "نسخه جدید از شاخه تنظیم‌شده روی سرور دریافت شود؟",
                    [[button("تأیید به‌روزرسانی", "update")], [menu_button()]])
    if command == "/backup":
        backup(admin)
        return
    if command == "/add":
        DRAFTS[admin] = ("product", None)
        return send(admin, "سه خط بفرست\nنام محصول\nقیمت به تومان (عدد)\nتوضیح محصول",
                    [[button("انصراف", "menu:cancel")]])
    if command in ("/products", "/orders"):
        with db() as conn:
            if command == "/products":
                rows = conn.execute("SELECT * FROM products ORDER BY id DESC LIMIT 25").fetchall()
                lines = [f"{r['id']} · {r['name']} · {r['price']:,} · {'فعال' if r['active'] else 'غیرفعال'}" for r in rows]
            else:
                rows = conn.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 25").fetchall()
                lines = [f"{r['id']} · {r['product_name']} · {STATUS[r['status']]}" for r in rows]
        keys = []
        if command == "/products":
            keys.append([button("➕ افزودن محصول", "menu:add")])
        else:
            keys.extend([button(f"باز کردن سفارش {row['id']}", f"open:{row['id']}")] for row in rows[:8])
        keys.append([menu_button()])
        return send(admin, "\n".join(lines) or "فهرست خالی است.", keys)
    if command in ("/price", "/toggle", "/order"):
        parts = args.split()
        count = 2 if command == "/price" else 1
        if len(parts) != count or any(not re.fullmatch(r"[0-9۰-۹٠-٩]{1,12}", part) for part in parts):
            return send(admin, "شناسه و مقدار را به صورت عدد وارد کن.")
        item_id = int(parts[0])
        if command == "/order":
            return show_order(admin, item_id)
        with db() as conn:
            if command == "/toggle":
                result = conn.execute("UPDATE products SET active=NOT active WHERE id=%s", (item_id,))
            else:
                price = int(parts[1])
                if not price:
                    return send(admin, "قیمت باید بیشتر از صفر باشد.")
                result = conn.execute("UPDATE products SET price=%s WHERE id=%s", (price, item_id))
        return send(admin, "محصول به‌روزرسانی شد." if result.rowcount else "محصول پیدا نشد.")
    if text.startswith("/"):
        return send(admin, "دستورها در /help")
    draft = DRAFTS.get(admin)
    if not draft:
        return
    kind, value = draft
    if kind == "product":
        parts = text.split("\n", 2)
        if len(parts) != 3:
            return send(admin, "نام، قیمت و توضیح را در سه خط بفرست.")
        name, price, description = (part.strip() for part in parts)
        if not 1 <= len(name) <= 75 or not 1 <= len(description) <= 700 or not re.fullmatch(r"[0-9۰-۹٠-٩]{1,12}", price) or not int(price):
            return send(admin, "نام حداکثر ۷۵ حرف، توضیح حداکثر ۷۰۰ حرف و قیمت یک عدد مثبت باشد.")
        with db() as conn:
            product = conn.execute("INSERT INTO products (name,price,description) VALUES (%s,%s,%s) RETURNING id",
                                   (name, int(price), description)).fetchone()
        DRAFTS.pop(admin, None)
        return send(admin, f"محصول منتشر شد. شناسه {product['id']}",
                    [[button("مشاهده محصولات", "menu:products")], [menu_button()]])
    if kind in ("delivery", "preview"):
        if not 1 <= len(text) <= 2000:
            return send(admin, "متن تحویل باید بین ۱ تا ۲۰۰۰ نویسه باشد.")
        order_id = value if kind == "delivery" else value[0]
        DRAFTS[admin] = ("preview", (order_id, text))
        return send(admin, f"پیش‌نمایش سفارش {order_id}\n\n{text}",
                    [[button("ثبت تحویل", f"confirm:{order_id}"), button("انصراف", "menu:cancel")]])


def handle(update):
    data = update.get("callback_query") or update.get("message") or {}
    chat = (data.get("message") or data).get("chat", {})
    admin = data.get("from", {}).get("id")
    if chat.get("type") != "private" or admin not in ADMINS or chat.get("id") != admin:
        return
    if "callback_query" in update:
        telegram("answerCallbackQuery", {"callback_query_id": data["id"]})
        callback(admin, data.get("data", ""))
    elif "text" in data:
        message(admin, data["text"].strip())


def main():
    if BACKUP_ADMIN not in ADMINS:
        raise SystemExit("BACKUP_ADMIN_ID must appear in TELEGRAM_ADMIN_IDS")
    initialize()
    offset = int(setting("telegram_offset") or 0)
    retry_backup_after = 0
    while True:
        try:
            notifications()
            result = CONTROL / "result"
            if result.exists():
                for admin in sorted(ADMINS):
                    send(admin, result.read_text().strip())
                result.unlink()
            now = time.time()
            if now >= retry_backup_after and now - float(setting("last_auto_backup") or 0) >= INTERVAL:
                retry_backup_after = now + 300
                try:
                    backup(BACKUP_ADMIN)
                    save_setting("last_auto_backup", int(time.time()))
                except (RuntimeError, OSError, subprocess.SubprocessError):
                    logging.warning("Automatic backup failed; retrying in five minutes")
            updates = telegram("getUpdates", {"offset": offset, "timeout": 8,
                                                "allowed_updates": ["message", "callback_query"]})
            for update in updates:
                try:
                    handle(update)
                except (RuntimeError, OSError, subprocess.SubprocessError):
                    logging.warning("Management command failed")
                    data = update.get("callback_query") or update.get("message") or {}
                    admin = data.get("from", {}).get("id")
                    if admin in ADMINS:
                        try:
                            send(admin, "عملیات انجام نشد. دوباره تلاش کن.")
                        except RuntimeError:
                            pass
                offset = update["update_id"] + 1
                save_setting("telegram_offset", offset)
        except Exception as error:
            logging.warning("Bot loop failed: %s", type(error).__name__)
            time.sleep(5)


if __name__ == "__main__":
    main()
