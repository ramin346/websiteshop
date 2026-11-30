import hashlib
import io
import os
import re
import secrets

from PIL import Image, ImageOps

from common import admin_ids, get_setting

MAX_IMAGE_BYTES = 3 * 1024 * 1024


def jpeg_image(data):
    if not data or len(data) > MAX_IMAGE_BYTES:
        return None
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG")) as image:
            if image.width * image.height > 16_000_000:
                return None
            image = ImageOps.exif_transpose(image)
            image.thumbnail((2000, 2000))
            image = image.convert("RGB")
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=88, optimize=True)
            return buffer.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def payment_options(conn):
    admins = admin_ids(conn)
    card = get_setting(conn, "payment_card") if admins else None
    instructions = os.getenv("PAYMENT_INSTRUCTIONS", "").strip() if admins and not card else ""
    return card, instructions


def valid_email(email):
    return len(email) <= 254 and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)


def valid_reference(reference):
    return re.fullmatch(r"[\w-]{4,80}", reference)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_order(conn, product_id, price, email, reference, receipt, telegram_id=None, wallet_paid=False):
    token = secrets.token_urlsafe(32)
    order = conn.execute("""
        INSERT INTO orders (product_name,price,email,reference,token_hash,receipt,telegram_id,wallet_paid,status)
        SELECT name,price,%s,%s,%s,%s,%s,%s,%s FROM products
        WHERE id=%s AND active AND NOT deleted AND price=%s
        RETURNING id
    """, (email, reference, digest(token), receipt, telegram_id, wallet_paid, "processing" if wallet_paid else "pending", product_id, price)).fetchone()
    if not order:
        return None
    with conn.cursor() as cursor:
        cursor.executemany("INSERT INTO notices (order_id,admin_id) VALUES (%s,%s)",
                           [(order["id"], admin) for admin in admin_ids(conn)])
    return order["id"], token
