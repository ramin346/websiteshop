import os

import psycopg
from psycopg.rows import dict_row

DATABASE_URL = os.environ["DATABASE_URL"]


def db():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def initialize():
    with db() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(4582101)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                name text NOT NULL, description text NOT NULL,
                price bigint NOT NULL CHECK (price > 0), active boolean NOT NULL DEFAULT true
            );
            ALTER TABLE products ADD COLUMN IF NOT EXISTS photo bytea;
            ALTER TABLE products ADD COLUMN IF NOT EXISTS deleted boolean NOT NULL DEFAULT false;
            CREATE TABLE IF NOT EXISTS orders (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                product_name text NOT NULL, price bigint NOT NULL, email text NOT NULL,
                reference text NOT NULL, token_hash text NOT NULL UNIQUE,
                status text NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending','processing','delivered','cancelled')),
                delivery text, created_at timestamptz NOT NULL DEFAULT now()
            );
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS receipt bytea;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS telegram_id bigint;
            CREATE INDEX IF NOT EXISTS orders_telegram_id_idx ON orders (telegram_id, id DESC)
                WHERE telegram_id IS NOT NULL;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS wallet_paid boolean NOT NULL DEFAULT false;
            CREATE TABLE IF NOT EXISTS wallets (
                telegram_id bigint PRIMARY KEY CHECK (telegram_id > 0),
                balance bigint NOT NULL CHECK (balance >= 0)
            );
            CREATE TABLE IF NOT EXISTS wallet_topups (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                telegram_id bigint NOT NULL CHECK (telegram_id > 0),
                amount bigint NOT NULL CHECK (amount > 0),
                receipt bytea NOT NULL,
                status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected'))
            );
            CREATE INDEX IF NOT EXISTS wallet_topups_pending_idx ON wallet_topups (id)
                WHERE status='pending';
            CREATE TABLE IF NOT EXISTS notices (
                order_id bigint NOT NULL REFERENCES orders(id),
                admin_id bigint NOT NULL, sent boolean NOT NULL DEFAULT false,
                PRIMARY KEY (order_id, admin_id)
            );
            CREATE TABLE IF NOT EXISTS telegram_admins (
                admin_id bigint PRIMARY KEY CHECK (admin_id > 0)
            );
            CREATE TABLE IF NOT EXISTS settings (
                name text PRIMARY KEY, value text NOT NULL
            );
        """)


STATUS = {
    "pending": "در انتظار بررسی پرداخت",
    "processing": "پرداخت تأیید شد · در حال انجام",
    "delivered": "تحویل شد",
    "cancelled": "لغو شد",
}
ADMINS = {int(value) for value in os.getenv("TELEGRAM_ADMIN_IDS", "").split(",") if value.strip()}


def admin_ids(conn):
    return ADMINS | {row["admin_id"] for row in conn.execute("SELECT admin_id FROM telegram_admins")}


def is_admin(admin_id):
    if admin_id in ADMINS:
        return True
    with db() as conn:
        return conn.execute("SELECT 1 FROM telegram_admins WHERE admin_id=%s", (admin_id,)).fetchone() is not None


def get_setting(conn, key):
    result = conn.execute("SELECT value FROM settings WHERE name=%s", (key,)).fetchone()
    return result["value"] if result else None
