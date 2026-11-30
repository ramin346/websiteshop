import hashlib
import os
import re
import secrets

from flask import Flask, Response, abort, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

from common import STATUS, admin_ids, db, get_setting, initialize

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1)
app.config.update(
    SECRET_KEY=os.environ["SECRET_KEY"],
    MAX_CONTENT_LENGTH=8192,
    SESSION_COOKIE_SECURE=os.getenv("HTTPS", "1") == "1",
    SESSION_COOKIE_SAMESITE="Lax",
)
initialize()


@app.template_filter("money")
def money(amount):
    return f"{amount:,}".translate(str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬"))


@app.after_request
def headers(response):
    response.headers.update({
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'self'; style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
    })
    return response


@app.get("/health")
def health():
    with db() as conn:
        conn.execute("SELECT 1")
    return "ok"


@app.get("/")
def home():
    with db() as conn:
        products = conn.execute("SELECT id,name,description,price,photo IS NOT NULL AS has_photo FROM products WHERE active ORDER BY price,id").fetchall()
    return render_template("shop.html", products=products)


@app.get("/products/<int:product_id>/photo")
def product_photo(product_id):
    if not 0 < product_id < 2**63:
        abort(404)
    with db() as conn:
        product = conn.execute("SELECT photo FROM products WHERE id=%s AND active", (product_id,)).fetchone()
    if not product or product["photo"] is None:
        abort(404)
    return Response(product["photo"], mimetype="image/jpeg")


@app.route("/buy/<int:product_id>", methods=["GET", "POST"])
def buy(product_id):
    if not 0 < product_id < 2**63:
        abort(404)
    error = None
    with db() as conn:
        product = conn.execute("SELECT id,name,description,price,photo IS NOT NULL AS has_photo FROM products WHERE id=%s AND active", (product_id,)).fetchone()
        if not product:
            abort(404)
        admins = admin_ids(conn)
        card = get_setting(conn, "payment_card") if admins else None
        payment = os.getenv("PAYMENT_INSTRUCTIONS", "").strip() if admins and not card else ""
        if request.method == "POST":
            if not (card or payment):
                abort(503)
            if not secrets.compare_digest(request.form.get("csrf", "").encode(), session.get("csrf", "!").encode()):
                abort(400)
            email = request.form.get("email", "").strip()
            reference = request.form.get("reference", "").strip()
            if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or len(email) > 254 or not re.fullmatch(r"[\w-]{4,80}", reference):
                error = "ایمیل و شماره پیگیری پرداخت را بررسی کنید."
            elif request.form.get("price") != str(product["price"]):
                error = "قیمت پلن تغییر کرده است. مبلغ جدید را بررسی کنید."
            else:
                token = secrets.token_urlsafe(32)
                order = conn.execute("""
                    INSERT INTO orders (product_name,price,email,reference,token_hash)
                    SELECT name,price,%s,%s,%s FROM products WHERE id=%s AND active AND price=%s
                    RETURNING id
                """, (email, reference, digest(token), product_id, product["price"])).fetchone()
                if order:
                    with conn.cursor() as cursor:
                        cursor.executemany("INSERT INTO notices (order_id,admin_id) VALUES (%s,%s)",
                                           [(order["id"], admin) for admin in admins])
                    return redirect(url_for("track", token=token), code=303)
                error = "پلن تغییر کرده است. صفحه را دوباره باز کنید."
    return render_template("buy.html", product=product, payment=payment, card=card,
                           csrf=session.setdefault("csrf", secrets.token_urlsafe(32)), error=error)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


@app.route("/track", methods=["GET", "POST"])
def lookup():
    if request.method == "POST":
        return redirect(url_for("track", token=request.form.get("token", "").strip()[-43:]), code=303)
    return render_template("track.html")


@app.get("/track/<token>")
def track(token):
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        abort(404)
    with db() as conn:
        order = conn.execute("SELECT * FROM orders WHERE token_hash=%s", (digest(token),)).fetchone()
    if not order:
        return render_template("track.html", error="لینک پیگیری پیدا نشد."), 404
    return render_template("track.html", order=order, status=STATUS[order["status"]], token=token)
