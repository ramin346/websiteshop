import io
import logging
import os
import re
import secrets
import subprocess
import time
from pathlib import Path

import requests

from common import ADMINS, STATUS, admin_ids, db, get_setting, initialize, is_admin

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
AGE_RECIPIENT = os.environ["BACKUP_AGE_RECIPIENT"]
BACKUP_ADMIN = int(os.environ["BACKUP_ADMIN_ID"])
CONTROL = Path("/control")
DRAFTS = {}
HTTP = requests.Session()
INTERVAL = 12 * 60 * 60
MAX_PHOTO_BYTES = 1024 * 1024
PRODUCT_PROMPTS = {
    "name": "نام محصول را بفرست.",
    "price": "قیمت را به تومان وارد کن. مثال: ۲۵۰۰۰۰",
    "description": "توضیح محصول را بفرست.",
    "photo": "عکس محصول را بفرست یا محصول را بدون عکس منتشر کن.",
}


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
    rows = [
        [button("🛍 محصولات", "menu:products"), button("➕ افزودن محصول", "menu:add")],
        [button("📦 سفارش‌ها", "menu:orders")],
    ]
    if admin in ADMINS:
        rows.extend([
            [button("⚙️ تنظیمات فروشگاه", "settings")],
            [button("💾 دریافت بکاپ", "menu:backup"), button("🔄 به‌روزرسانی", "menu:update")],
        ])
    rows.append([button("راهنمای دستورها", "menu:help")])
    return send(admin, "مدیریت فروشگاه نوارا\nیکی از گزینه‌ها را انتخاب کن.", rows)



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
        return get_setting(conn, key)


def save_setting(key, value):
    with db() as conn:
        conn.execute("""
            INSERT INTO settings VALUES (%s,%s)
            ON CONFLICT (name) DO UPDATE SET value=EXCLUDED.value
        """, (key, str(value)))


def notifications():
    with db() as conn:
        pending = conn.execute("SELECT * FROM notices WHERE NOT sent ORDER BY order_id LIMIT 20").fetchall()
        admins = admin_ids(conn) if pending else set()
    for item in pending:
        if item["admin_id"] in admins:
            try:
                show_order(item["admin_id"], item["order_id"])
            except RuntimeError:
                logging.warning("Order notification could not be sent to admin %s", item["admin_id"])
                continue
        with db() as conn:
            conn.execute("UPDATE notices SET sent=true WHERE order_id=%s AND admin_id=%s",
                         (item["order_id"], item["admin_id"]))


def product_prompt(admin, stage, draft, error=None):
    keys = [[button("انصراف", "menu:cancel")]]
    if stage == "photo":
        keys.insert(0, [button("انتشار بدون عکس", f"skip-photo:{draft['nonce']}")])
    prompt = PRODUCT_PROMPTS[stage]
    return send(admin, f"{error}\n\n{prompt}" if error else prompt, keys)


def product_text(admin, draft, text):
    stage = draft["stage"]
    if stage == "name" and 1 <= len(text) <= 75 and "\n" not in text:
        draft.update(name=text, stage="price")
    elif stage == "price" and re.fullmatch(r"[0-9۰-۹٠-٩]{1,12}", text) and int(text):
        draft.update(price=int(text), stage="description")
    elif stage == "description" and 1 <= len(text) <= 700:
        draft.update(description=text, stage="photo")
    else:
        errors = {
            "name": "نام محصول باید در یک خط و حداکثر ۷۵ نویسه باشد.",
            "price": "قیمت باید یک عدد مثبت بدون جداکننده باشد.",
            "description": "توضیح باید بین ۱ تا ۷۰۰ نویسه باشد.",
            "photo": "عکس را با گزینهٔ ارسال عکس تلگرام بفرست.",
        }
        return product_prompt(admin, stage, draft, errors[stage])
    return product_prompt(admin, draft["stage"], draft)


def download_photo(photos):
    for photo in reversed(photos):
        if photo.get("file_size", 0) > MAX_PHOTO_BYTES:
            continue
        file_path = telegram("getFile", {"file_id": photo["file_id"]}).get("file_path", "")
        if not re.fullmatch(r"photos/[\w.-]+", file_path, flags=re.ASCII):
            continue
        try:
            with HTTP.get(f"https://api.telegram.org/file/bot{TOKEN}/{file_path}", stream=True,
                          timeout=(5, 10), allow_redirects=False) as response:
                if response.status_code != 200:
                    raise RuntimeError("دریافت عکس از تلگرام انجام نشد.")
                image = bytearray()
                for chunk in response.iter_content(chunk_size=32768):
                    image.extend(chunk)
                    if len(image) > MAX_PHOTO_BYTES:
                        break
        except requests.RequestException:
            raise RuntimeError("دریافت عکس از تلگرام انجام نشد.") from None
        if len(image) <= MAX_PHOTO_BYTES and image.startswith(b"\xff\xd8\xff") and image.endswith(b"\xff\xd9"):
            return bytes(image)
    return None


def publish_product(admin, draft, photo=None):
    with db() as conn:
        product = conn.execute("""
            INSERT INTO products (name,price,description,photo) VALUES (%s,%s,%s,%s) RETURNING id
        """, (draft["name"], draft["price"], draft["description"], photo)).fetchone()
    DRAFTS.pop(admin, None)
    return send(admin, f"محصول منتشر شد. شناسه {product['id']}",
                [[button("مشاهده محصولات", "menu:products")], [menu_button()]])


OWNER_PROMPTS = {
    "settings:card": ("card", "شماره ۱۶ رقمی کارت پرداخت را بفرست."),
    "settings:admin": ("admin", "شناسه عددی تلگرام مدیر جدید را بفرست."),
}
DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def shop_settings(admin):
    card = setting("payment_card")
    with db() as conn:
        managers = len(admin_ids(conn))
    return send(admin, f"تنظیمات فروشگاه\nکارت پرداخت: {card or 'در ربات ثبت نشده'}\nتعداد مدیران: {managers}", [
        [button("💳 ثبت یا تغییر شماره کارت", "settings:card")],
        [button("👤 افزودن مدیر", "settings:admin")],
        [menu_button()],
    ])


def settings_input(admin, kind, text):
    if admin not in ADMINS:
        DRAFTS.pop(admin, None)
        return
    text = text.translate(DIGIT_MAP)
    if kind == "card":
        card = re.sub(r"[ -]", "", text)
        if not re.fullmatch(r"[0-9]{16}", card):
            return send(admin, "شماره کارت باید دقیقاً ۱۶ رقم باشد.")
        nonce = secrets.token_hex(8)
        DRAFTS[admin] = ("card_preview", (nonce, card))
        return send(admin, f"این شماره کارت در صفحه خرید نمایش داده شود؟\n{card}", [
            [button("تأیید شماره کارت", f"save-card:{nonce}"), button("انصراف", "menu:cancel")],
        ])
    if not re.fullmatch(r"[0-9]{1,16}", text) or not 0 < int(text) < 2**52:
        return send(admin, "یک شناسه عددی معتبر تلگرام بفرست.")
    new_admin = int(text)
    if new_admin in ADMINS:
        return send(admin, "این شناسه از قبل مدیر اصلی است.")
    with db() as conn:
        row = conn.execute("""
            INSERT INTO telegram_admins (admin_id) VALUES (%s)
            ON CONFLICT DO NOTHING RETURNING admin_id
        """, (new_admin,)).fetchone()
    DRAFTS.pop(admin, None)
    result = "مدیر اضافه شد. برای دریافت اعلان، در چت خصوصی ربات Start بزند." if row else "این شناسه از قبل مدیر است."
    return send(admin, result, [[button("تنظیمات فروشگاه", "settings")]])


def callback(admin, action):
    if action.startswith(("settings", "save-card:")):
        if admin not in ADMINS:
            return
        if action == "settings":
            return shop_settings(admin)
        if action in OWNER_PROMPTS:
            kind, prompt = OWNER_PROMPTS[action]
            DRAFTS[admin] = (kind, None)
            return send(admin, prompt, [[button("انصراف", "menu:cancel")]])
        kind, draft = DRAFTS.get(admin, (None, None))
        if kind == "card_preview" and action == f"save-card:{draft[0]}":
            save_setting("payment_card", draft[1])
            DRAFTS.pop(admin, None)
            return send(admin, "شماره کارت در صفحه خرید ثبت شد.", [[button("تنظیمات فروشگاه", "settings")]])
        return
    if action in MENU_ACTIONS:
        return message(admin, MENU_ACTIONS[action])
    if action.startswith("skip-photo:"):
        kind, draft = DRAFTS.get(admin, (None, None))
        if kind == "product" and draft["stage"] == "photo" and action == f"skip-photo:{draft['nonce']}":
            return publish_product(admin, draft)
        return
    if action == "update":
        if admin not in ADMINS:
            return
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
        commands = (
            "/add افزودن محصول\n/products فهرست محصولات\n"
            "/price شناسه قیمت\n/toggle شناسه\n/orders فهرست سفارش‌ها\n"
            "/order شماره\n/cancel انصراف"
        )
        if admin in ADMINS:
            commands += "\n/backup بکاپ\n/update به‌روزرسانی"
        return send(admin, commands, [[menu_button()]])
    if command == "/cancel":
        DRAFTS.pop(admin, None)
        return send(admin, "عملیات جاری لغو شد.", [[menu_button()]])
    if command in ("/update", "/updaete", "/backup") and admin not in ADMINS:
        return send(admin, "این دستور در دسترس مدیران اصلی است.", [[menu_button()]])
    if command in ("/update", "/updaete"):
        return send(admin, "نسخه جدید از شاخه تنظیم‌شده روی سرور دریافت شود؟",
                    [[button("تأیید به‌روزرسانی", "update")], [menu_button()]])
    if command == "/backup":
        backup(admin)
        return
    if command == "/add":
        draft = {"stage": "name", "nonce": secrets.token_hex(8)}
        DRAFTS[admin] = ("product", draft)
        return product_prompt(admin, "name", draft)
    if command in ("/products", "/orders"):
        with db() as conn:
            if command == "/products":
                rows = conn.execute("SELECT id,name,price,active FROM products ORDER BY id DESC LIMIT 25").fetchall()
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
    if kind in ("card", "card_preview", "admin"):
        return settings_input(admin, "card" if kind == "card_preview" else kind, text)
    if kind == "product":
        return product_text(admin, value, text)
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
    if chat.get("type") != "private" or not isinstance(admin, int) or chat.get("id") != admin or not is_admin(admin):
        return
    if "callback_query" in update:
        telegram("answerCallbackQuery", {"callback_query_id": data["id"]})
        callback(admin, data.get("data", ""))
    elif "text" in data:
        message(admin, data["text"].strip())
    else:
        kind, draft = DRAFTS.get(admin, (None, None))
        if kind != "product":
            return
        stage = draft["stage"]
        if stage != "photo":
            return product_prompt(admin, stage, draft, "در این مرحله پیام متنی بفرست.")
        if data.get("photo"):
            image = download_photo(data["photo"])
            if image:
                return publish_product(admin, draft, image)
        return product_prompt(admin, stage, draft, "یک عکس معمولی تلگرام با حجم کمتر از یک مگابایت بفرست.")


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
                    if isinstance(admin, int) and is_admin(admin):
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
