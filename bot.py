import io
import json
import logging
import os
import re
import secrets
import subprocess
import time
from pathlib import Path

import requests

from common import ADMINS, STATUS, admin_ids, db, get_setting, initialize, is_admin
from orders import MAX_IMAGE_BYTES, create_order, jpeg_image, payment_options

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
AGE_RECIPIENT = os.environ["BACKUP_AGE_RECIPIENT"]
BACKUP_ADMIN = int(os.environ["BACKUP_ADMIN_ID"])
CONTROL = Path("/control")
DRAFTS = {}
HTTP = requests.Session()
INTERVAL = 12 * 60 * 60
PRODUCT_PROMPTS = {
    "name": "نام محصول را بفرست.",
    "price": "قیمت را به تومان وارد کن. مثال: ۲۵۰۰۰۰",
    "description": "توضیح محصول را بفرست.",
    "photo": "عکس محصول را بفرست یا محصول را بدون عکس منتشر کن.",
}


class TelegramError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(f"خطای تلگرام ({code})")


def telegram(method, data, files=None, timeout=12):
    try:
        response = HTTP.post(f"https://api.telegram.org/bot{TOKEN}/{method}",
                             data=data if files else None, json=None if files else data,
                             files=files, timeout=timeout).json()
    except (requests.RequestException, ValueError):
        raise RuntimeError("ارتباط با تلگرام برقرار نشد.") from None
    if not response.get("ok"):
        raise TelegramError(response.get("error_code"))
    return response["result"]


def send(admin, message, rows=None):
    data = {"chat_id": admin, "text": message}
    if rows:
        data["reply_markup"] = {"inline_keyboard": rows}
    return telegram("sendMessage", data)


def button(text, action):
    return {"text": text, "callback_data": action}


def send_menu(chat_id, text, rows):
    icon = setting("menu_emoji")
    if icon:
        decorated = [[{**item, "icon_custom_emoji_id": icon} for item in rows[0]], *rows[1:]]
        try:
            return send(chat_id, text, decorated)
        except TelegramError as error:
            if error.code != 400:
                raise
    return send(chat_id, text, rows)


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
        [button("📦 سفارش‌ها", "menu:orders"), button("💰 درخواست‌های شارژ", "wallet-requests")],
    ]
    if admin in ADMINS:
        rows.extend([
            [button("⚙️ تنظیمات فروشگاه", "settings")],
            [button("💾 دریافت بکاپ", "menu:backup"), button("🔄 به‌روزرسانی", "menu:update")],
        ])
    rows.append([button("🛒 فروشگاه", "shop:home"), button("راهنمای دستورها", "menu:help")])
    return send_menu(admin, "مدیریت فروشگاه نوارا\nیکی از گزینه‌ها را انتخاب کن.", rows)



def show_order(admin, order_id):
    with db() as conn:
        order = conn.execute("""
            SELECT id,product_name,price,email,reference,status,telegram_id,wallet_paid,receipt IS NOT NULL AS has_receipt
            FROM orders WHERE id=%s
        """, (order_id,)).fetchone()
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
    if order["has_receipt"]:
        rows.append([button("🧾 مشاهده عکس رسید", f"receipt:{order_id}")])
    rows.append([menu_button()])
    contact = f"ایمیل: {order['email']}" if order["email"] else f"شناسه تلگرام: {order['telegram_id']}"
    payment = "پرداخت با کیف پول" if order["wallet_paid"] else f"شناسه پرداخت: {order['reference']}"
    return send(admin, f"سفارش {order_id} · {order['product_name']}\n"
                f"{order['price']:,} تومان · {STATUS[status]}\n{contact}\n{payment}", rows)


def change_order(admin, order_id, before, after, delivery=None):
    with db() as conn:
        result = conn.execute("""
            UPDATE orders SET status=%s, delivery=%s
            WHERE id=%s AND status=ANY(%s) RETURNING telegram_id,price,wallet_paid
        """, (after, delivery, order_id, before))
        changed = result.fetchone()
        if changed and after == "cancelled" and changed["wallet_paid"]:
            credit_wallet(conn, changed["telegram_id"], changed["price"])
    send(admin, "وضعیت سفارش ثبت شد." if changed else "وضعیت سفارش قبلاً تغییر کرده است.")
    if changed and changed["telegram_id"]:
        try:
            show_customer_order(changed["telegram_id"], order_id)
        except RuntimeError:
            logging.warning("Customer order update could not be sent")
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
        if photo.get("file_size", 0) > MAX_IMAGE_BYTES:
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
                    if len(image) > MAX_IMAGE_BYTES:
                        break
        except requests.RequestException:
            raise RuntimeError("دریافت عکس از تلگرام انجام نشد.") from None
        normalized = jpeg_image(image)
        if normalized:
            return normalized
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
    "settings:support": ("support", "نام کاربری عمومی پشتیبانی را بفرست. مثال: @your_support. برای برداشتن آیدی، «حذف» را بفرست."),
    "settings:emoji": ("emoji", "یک ایموجی پرمیوم را به‌صورت پیام بفرست. برای بازگشت به ایموجی معمولی، «حذف» را بفرست."),
}
DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def shop_settings(admin):
    card = setting("payment_card")
    with db() as conn:
        managers = len(admin_ids(conn))
    return send(admin, f"تنظیمات فروشگاه\nکارت پرداخت: {card or 'در ربات ثبت نشده'}\nتعداد مدیران: {managers}", [
        [button("💳 ثبت یا تغییر شماره کارت", "settings:card")],
        [button("👤 افزودن مدیر", "settings:admin")],
        [button("💬 آیدی پشتیبانی", "settings:support"), button("✨ ایموجی پرمیوم", "settings:emoji")],
        [menu_button()],
    ])


def settings_input(admin, kind, text):
    if admin not in ADMINS:
        DRAFTS.pop(admin, None)
        return
    if kind == "support":
        username = text.removeprefix("@")
        if text != "حذف" and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,31}", username):
            return send(admin, "نام کاربری عمومی تلگرام را مثل @your_support بفرست.")
        save_setting("support_username", "" if text == "حذف" else username)
        DRAFTS.pop(admin, None)
        return send(admin, "تنظیم پشتیبانی ذخیره شد.", [[button("تنظیمات فروشگاه", "settings")]])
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


def show_receipt(admin, order_id):
    with db() as conn:
        order = conn.execute("SELECT receipt FROM orders WHERE id=%s", (order_id,)).fetchone()
    if not order or not order["receipt"]:
        return send(admin, "برای این سفارش عکسی ثبت نشده است.")
    return telegram("sendPhoto", {"chat_id": admin, "caption": f"رسید سفارش {order_id}"},
                    files={"photo": ("receipt.jpg", io.BytesIO(order["receipt"]), "image/jpeg")})


def product_details(admin, product_id):
    with db() as conn:
        product = conn.execute("""
            SELECT id,name,description,price,active,photo IS NOT NULL AS has_photo
            FROM products WHERE id=%s AND NOT deleted
        """, (product_id,)).fetchone()
    if not product:
        return send(admin, "محصول پیدا نشد.", [[button("محصولات", "menu:products")]])
    rows = [
        [button("ویرایش نام", f"edit-name:{product_id}"), button("ویرایش قیمت", f"edit-price:{product_id}")],
        [button("ویرایش توضیح", f"edit-description:{product_id}"), button("تغییر عکس", f"edit-photo:{product_id}")],
    ]
    if product["has_photo"]:
        rows.append([button("برداشتن عکس", f"remove-photo:{product_id}")])
    rows += [
        [button("غیرفعال کردن" if product["active"] else "فعال کردن", f"product-toggle:{product_id}"),
         button("🗑 حذف محصول", f"delete-product:{product_id}")],
        [button("بازگشت به محصولات", "menu:products")],
    ]
    return send(admin, f"{product['name']} · {product['price']:,} تومان\n{product['description']}", rows)


def edit_product(admin, field, product_id, value):
    query = {
        "name": "UPDATE products SET name=%s WHERE id=%s AND NOT deleted",
        "price": "UPDATE products SET price=%s WHERE id=%s AND NOT deleted",
        "description": "UPDATE products SET description=%s WHERE id=%s AND NOT deleted",
        "photo": "UPDATE products SET photo=%s WHERE id=%s AND NOT deleted",
    }[field]
    with db() as conn:
        changed = conn.execute(query, (value, product_id)).rowcount
    DRAFTS.pop(admin, None)
    if changed:
        send(admin, "تغییر محصول ذخیره شد.")
    return product_details(admin, product_id)


def edit_product_text(admin, draft, text):
    field, product_id = draft
    if field == "name" and 1 <= len(text) <= 75 and "\n" not in text:
        return edit_product(admin, field, product_id, text)
    if field == "price" and re.fullmatch(r"[0-9۰-۹٠-٩]{1,12}", text) and int(text):
        return edit_product(admin, field, product_id, int(text))
    if field == "description" and 1 <= len(text) <= 700:
        return edit_product(admin, field, product_id, text)
    prompt = "عکس جدید را از گزینهٔ ارسال عکس تلگرام بفرست." if field == "photo" else "ورودی معتبر نیست. دوباره تلاش کن."
    return send(admin, prompt, [[button("انصراف", "menu:cancel")]])


def product_action(admin, verb, product_id):
    if verb == "product":
        return product_details(admin, product_id)
    if verb == "delete-product":
        return send(admin, "محصول از فروشگاه حذف شود؟ سفارش‌های قبلی در دسترس می‌مانند.", [
            [button("تأیید حذف", f"confirm-delete:{product_id}"), button("بازگشت", f"product:{product_id}")],
        ])
    if verb == "remove-photo":
        return edit_product(admin, "photo", product_id, None)
    if verb.startswith("edit-"):
        field = verb.removeprefix("edit-")
        DRAFTS[admin] = ("edit_product", (field, product_id))
        prompt = "عکس جدید را بفرست." if field == "photo" else PRODUCT_PROMPTS[field]
        return send(admin, prompt, [[button("انصراف", "menu:cancel")]])
    with db() as conn:
        if verb == "product-toggle":
            conn.execute("UPDATE products SET active=NOT active WHERE id=%s AND NOT deleted", (product_id,))
        else:
            conn.execute("UPDATE products SET deleted=true, active=false, photo=NULL WHERE id=%s AND NOT deleted", (product_id,))
    if verb == "confirm-delete":
        return message(admin, "/products")
    return product_details(admin, product_id)


def customer_menu(customer):
    return send_menu(customer, "فروشگاه نوارا", [
        [button("🛒 مشاهده محصولات", "shop:catalog")],
        [button("💰 کیف پول", "shop:wallet"), button("📦 خریدهای من", "shop:orders")],
        [button("💬 ارتباط با پشتیبانی", "shop:support")],
    ])


def show_customer_order(customer, order_id):
    with db() as conn:
        order = conn.execute("""
            SELECT id,product_name,status,delivery FROM orders WHERE id=%s AND telegram_id=%s
        """, (order_id, customer)).fetchone()
    if not order:
        return send(customer, "سفارش پیدا نشد.")
    text = f"سفارش {order_id} · {order['product_name']}\n{STATUS[order['status']]}"
    if order["status"] == "delivered":
        text += f"\n\n{order['delivery']}"
    return send(customer, text, [[button("خریدهای من", "shop:orders")]])


def credit_wallet(conn, customer, amount):
    conn.execute("""
        INSERT INTO wallets (telegram_id,balance) VALUES (%s,%s)
        ON CONFLICT (telegram_id) DO UPDATE SET balance=wallets.balance+EXCLUDED.balance
    """, (customer, amount))


def show_wallet(customer):
    with db() as conn:
        account = conn.execute("SELECT balance FROM wallets WHERE telegram_id=%s", (customer,)).fetchone()
        pending = conn.execute("""
            SELECT count(*) AS total FROM wallet_topups WHERE telegram_id=%s AND status='pending'
        """, (customer,)).fetchone()
    balance = account["balance"] if account else 0
    text = f"کیف پول\nموجودی: {balance:,} تومان"
    if pending["total"]:
        text += f"\nدرخواست شارژ در انتظار بررسی: {pending['total']}"
    return send(customer, text, [[button("افزایش موجودی", "shop:topup")], [button("بازگشت", "shop:home")]])


def start_topup(customer):
    with db() as conn:
        card, payment = payment_options(conn)
    if not (card or payment):
        return send(customer, "شارژ کیف پول فعلاً در دسترس نیست.")
    DRAFTS[customer] = ("topup", {"stage": "amount", "instructions": f"شماره کارت: {card}" if card else payment})
    return send(customer, "مبلغ شارژ را به تومان وارد کن.", [[button("انصراف", "shop:cancel")]])


def topup_text(customer, draft, text):
    if draft["stage"] == "amount":
        amount = text.translate(DIGIT_MAP)
        if not re.fullmatch(r"[0-9]{1,12}", amount) or not int(amount):
            return send(customer, "مبلغ را با عدد مثبت و بدون فاصله وارد کن.")
        draft.update(stage="receipt", amount=int(amount))
    return send(customer, f"مبلغ شارژ: {draft['amount']:,} تومان\n{draft['instructions']}\n\nعکس رسید واریز را بفرست.",
                [[button("انصراف", "shop:cancel")]])


def finish_topup(customer, draft, receipt):
    with db() as conn:
        topup = conn.execute("""
            INSERT INTO wallet_topups (telegram_id,amount,receipt) VALUES (%s,%s,%s) RETURNING id
        """, (customer, draft["amount"], receipt)).fetchone()
        admins = admin_ids(conn)
    DRAFTS.pop(customer, None)
    for admin in admins:
        try:
            send(admin, f"درخواست شارژ کیف پول {topup['id']} · {draft['amount']:,} تومان",
                 [[button("بررسی درخواست", f"wallet-review:{topup['id']}")]])
        except RuntimeError:
            logging.warning("Wallet top-up notification could not be sent")
    return send(customer, "رسید شارژ ثبت شد و در انتظار بررسی پرداخت است.", [[button("کیف پول", "shop:wallet")]])


def wallet_requests(admin):
    with db() as conn:
        rows = conn.execute("SELECT id,amount FROM wallet_topups WHERE status='pending' ORDER BY id LIMIT 20").fetchall()
    buttons = [[button(f"درخواست {row['id']} · {row['amount']:,} تومان", f"wallet-review:{row['id']}")] for row in rows]
    buttons.append([menu_button()])
    return send(admin, "درخواست‌های شارژ در انتظار بررسی" if rows else "درخواست شارژی در انتظار بررسی نیست.", buttons)


def review_topup(admin, topup_id):
    with db() as conn:
        topup = conn.execute("SELECT telegram_id,amount,receipt,status FROM wallet_topups WHERE id=%s", (topup_id,)).fetchone()
    if not topup or topup["status"] != "pending":
        return send(admin, "این درخواست قبلاً بررسی شده یا پیدا نشد.")
    rows = [[button("تأیید شارژ", f"wallet-approve:{topup_id}"), button("رد درخواست", f"wallet-reject:{topup_id}")]]
    return telegram("sendPhoto", {"chat_id": admin,
                                 "caption": f"درخواست شارژ {topup_id} · {topup['amount']:,} تومان\nشناسه مشتری: {topup['telegram_id']}",
                                 "reply_markup": json.dumps({"inline_keyboard": rows}, ensure_ascii=False)},
                    files={"photo": ("receipt.jpg", io.BytesIO(topup["receipt"]), "image/jpeg")})


def resolve_topup(admin, topup_id, approve):
    status = "approved" if approve else "rejected"
    with db() as conn:
        topup = conn.execute("""
            UPDATE wallet_topups SET status=%s WHERE id=%s AND status='pending' RETURNING telegram_id,amount
        """, (status, topup_id)).fetchone()
        if topup and approve:
            credit_wallet(conn, topup["telegram_id"], topup["amount"])
    if not topup:
        return send(admin, "این درخواست قبلاً بررسی شده یا پیدا نشد.")
    note = f"کیف پولت {topup['amount']:,} تومان شارژ شد." if approve else "درخواست شارژ کیف پول رد شد."
    try:
        send(topup["telegram_id"], note, [[button("کیف پول", "shop:wallet")]])
    except RuntimeError:
        logging.warning("Wallet result could not be sent")
    return send(admin, "نتیجه بررسی ثبت شد.", [[button("درخواست‌های شارژ", "wallet-requests")]])


def start_purchase(customer, product_id):
    with db() as conn:
        product = conn.execute("""
            SELECT id,name,description,price FROM products WHERE id=%s AND active AND NOT deleted
        """, (product_id,)).fetchone()
        card, payment = payment_options(conn)
        wallet = conn.execute("SELECT balance FROM wallets WHERE telegram_id=%s", (customer,)).fetchone()
    if not product or not ((card or payment) or (wallet and wallet["balance"] >= product["price"])):
        return send(customer, "این محصول فعلاً برای خرید در دسترس نیست.", [[button("محصولات", "shop:catalog")]])
    nonce = secrets.token_hex(8)
    DRAFTS[customer] = ("purchase", {"id": product_id, "price": product["price"],
                                      "direct": bool(card or payment), "nonce": nonce})
    text = f"{product['name']} · {product['price']:,} تومان\n{product['description']}"
    if card or payment:
        instructions = f"شماره کارت پرداخت: {card}" if card else payment
        text += f"\n\n{instructions[:2300]}\n\nبعد از واریز، عکس رسید را بفرست."
    rows = [[button("پرداخت از کیف پول", f"shop:pay-wallet:{nonce}")],
            [button("انصراف", "shop:cancel")]]
    return send(customer, text, rows)


def finish_purchase(customer, draft, receipt=None, wallet_paid=False):
    with db() as conn:
        if wallet_paid:
            account = conn.execute("""
                SELECT balance FROM wallets WHERE telegram_id=%s FOR UPDATE
            """, (customer,)).fetchone()
            if not account or account["balance"] < draft["price"]:
                return send(customer, "موجودی کیف پول کافی نیست. می‌توانی از منوی کیف پول آن را شارژ کنی.",
                            [[button("کیف پول", "shop:wallet")]])
        order = create_order(conn, draft["id"], draft["price"], "", f"TG-{draft['nonce']}", receipt, customer,
                             wallet_paid=wallet_paid)
        if order and wallet_paid:
            conn.execute("UPDATE wallets SET balance=balance-%s WHERE telegram_id=%s", (draft["price"], customer))
    DRAFTS.pop(customer, None)
    if not order:
        return send(customer, "قیمت یا وضعیت محصول تغییر کرده است. اگر واریز کردی، رسید را برای پشتیبانی نگه دار.",
                    [[button("ارتباط با پشتیبانی", "shop:support"), button("محصولات", "shop:catalog")]])
    return show_customer_order(customer, order[0])


def shop_callback(customer, action):
    if action in ("home", "cancel"):
        if DRAFTS.get(customer, (None,))[0] in ("purchase", "topup"):
            DRAFTS.pop(customer)
        return customer_menu(customer)
    if action == "wallet":
        return show_wallet(customer)
    if action == "topup":
        return start_topup(customer)
    if action == "support":
        username = setting("support_username")
        rows = [[button("بازگشت", "shop:home")]]
        if username:
            rows.insert(0, [{"text": "گفت‌وگو با پشتیبانی", "url": f"https://t.me/{username}"}])
        return send(customer, f"پشتیبانی فروشگاه: @{username}" if username else "آیدی پشتیبانی هنوز ثبت نشده است.", rows)
    if action == "catalog":
        with db() as conn:
            products = conn.execute("SELECT id,name,price FROM products WHERE active AND NOT deleted ORDER BY id DESC LIMIT 50").fetchall()
        rows = [[button(f"{row['name']} · {row['price']:,} تومان", f"shop:buy:{row['id']}")] for row in products]
        rows.append([button("بازگشت", "shop:home")])
        return send(customer, "محصول موردنظرت را انتخاب کن." if products else "محصولی برای خرید موجود نیست.", rows)
    if action == "orders":
        with db() as conn:
            orders = conn.execute("""
                SELECT id,product_name FROM orders WHERE telegram_id=%s ORDER BY id DESC LIMIT 15
            """, (customer,)).fetchall()
        rows = [[button(f"{row['id']} · {row['product_name']}", f"shop:order:{row['id']}")] for row in orders]
        rows.append([button("بازگشت", "shop:home")])
        return send(customer, "سفارش‌های اخیر تو" if orders else "هنوز سفارشی ثبت نکرده‌ای.", rows)
    verb, _, value = action.partition(":")
    if verb == "pay-wallet":
        kind, draft = DRAFTS.get(customer, (None, None))
        if kind == "purchase" and value == draft["nonce"]:
            return finish_purchase(customer, draft, wallet_paid=True)
    elif re.fullmatch(r"[0-9]{1,18}", value):
        if verb == "order":
            return show_customer_order(customer, int(value))
        if verb == "buy":
            return start_purchase(customer, int(value))


def callback(admin, action):
    if action == "wallet-requests":
        return wallet_requests(admin)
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
    if verb in {"product", "product-toggle", "delete-product", "confirm-delete", "remove-photo",
                "edit-name", "edit-price", "edit-description", "edit-photo"}:
        return product_action(admin, verb, order_id)
    if verb == "wallet-review":
        return review_topup(admin, order_id)
    if verb in ("wallet-approve", "wallet-reject"):
        return resolve_topup(admin, order_id, verb == "wallet-approve")
    if verb == "receipt":
        return show_receipt(admin, order_id)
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
                rows = conn.execute("SELECT id,name,price,active FROM products WHERE NOT deleted ORDER BY id DESC LIMIT 25").fetchall()
                lines = [f"{r['id']} · {r['name']} · {r['price']:,} · {'فعال' if r['active'] else 'غیرفعال'}" for r in rows]
            else:
                rows = conn.execute("SELECT id,product_name,status FROM orders ORDER BY id DESC LIMIT 25").fetchall()
                lines = [f"{r['id']} · {r['product_name']} · {STATUS[r['status']]}" for r in rows]
        keys = []
        if command == "/products":
            keys.extend([button(f"مدیریت {row['name']}", f"product:{row['id']}")] for row in rows)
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
                result = conn.execute("UPDATE products SET active=NOT active WHERE id=%s AND NOT deleted", (item_id,))
            else:
                price = int(parts[1])
                if not price:
                    return send(admin, "قیمت باید بیشتر از صفر باشد.")
                result = conn.execute("UPDATE products SET price=%s WHERE id=%s AND NOT deleted", (price, item_id))
        return send(admin, "محصول به‌روزرسانی شد." if result.rowcount else "محصول پیدا نشد.")
    if text.startswith("/"):
        return send(admin, "دستورها در /help")
    draft = DRAFTS.get(admin)
    if not draft:
        return
    kind, value = draft
    if kind in ("card", "card_preview", "admin", "support"):
        return settings_input(admin, "card" if kind == "card_preview" else kind, text)
    if kind == "product":
        return product_text(admin, value, text)
    if kind == "edit_product":
        return edit_product_text(admin, value, text)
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
    user = data.get("from", {}).get("id")
    if chat.get("type") != "private" or not isinstance(user, int) or chat.get("id") != user:
        return
    if "callback_query" in update:
        telegram("answerCallbackQuery", {"callback_query_id": data["id"]})
        action = data.get("data", "")
        if action.startswith("shop:"):
            return shop_callback(user, action.removeprefix("shop:"))
        if is_admin(user):
            return callback(user, action)
        return
    text = data.get("text", "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0] if text else ""
    manager = is_admin(user)
    kind, draft = DRAFTS.get(user, (None, None))
    if command == "/shop" or (command == "/start" and not manager):
        return shop_callback(user, "home")
    if command == "/myorders":
        return shop_callback(user, "orders")
    if kind in ("purchase", "topup"):
        if command == "/cancel":
            return shop_callback(user, "cancel")
        if command.startswith("/"):
            return send(user, "برای انصراف /cancel را بزن.")
        if kind == "topup" and text:
            return topup_text(user, draft, text)
        needs_receipt = draft["direct"] if kind == "purchase" else draft["stage"] == "receipt"
        if needs_receipt and data.get("photo"):
            receipt = download_photo(data["photo"])
            if receipt:
                return finish_purchase(user, draft, receipt) if kind == "purchase" else finish_topup(user, draft, receipt)
        if needs_receipt:
            return send(user, "عکس رسید واریز را با گزینهٔ ارسال عکس تلگرام بفرست.")
        if kind == "purchase":
            return send(user, "برای این خرید از دکمه پرداخت کیف پول استفاده کن.")
        return send(user, "مبلغ شارژ را به تومان وارد کن.")
    if not manager:
        return customer_menu(user) if command.startswith("/") else None
    if kind == "emoji" and user in ADMINS and text and not command.startswith("/"):
        emoji = next((entity.get("custom_emoji_id") for entity in data.get("entities", [])
                      if entity.get("type") == "custom_emoji"), None)
        if text == "حذف" or (emoji and re.fullmatch(r"[0-9]{1,24}", emoji)):
            save_setting("menu_emoji", "" if text == "حذف" else emoji)
            DRAFTS.pop(user, None)
            return show_menu(user)
        return send(user, "یک ایموجی پرمیوم را مستقیماً از صفحه ایموجی تلگرام بفرست.")
    if "text" in data:
        return message(user, text)
    if kind == "edit_product" and draft[0] == "photo" and data.get("photo"):
        image = download_photo(data["photo"])
        if image:
            return edit_product(user, "photo", draft[1], image)
        return send(user, "عکس معتبر دریافت نشد. یک عکس دیگر بفرست.")
    if kind == "product":
        stage = draft["stage"]
        if stage != "photo":
            return product_prompt(user, stage, draft, "در این مرحله پیام متنی بفرست.")
        if data.get("photo"):
            image = download_photo(data["photo"])
            if image:
                return publish_product(user, draft, image)
        return product_prompt(user, stage, draft, "یک عکس معمولی تلگرام با حجم حداکثر ۳ مگابایت بفرست.")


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
                    if isinstance(admin, int):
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
