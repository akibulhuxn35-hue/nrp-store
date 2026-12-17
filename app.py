from pathlib import Path
import os, sqlite3, secrets, hashlib, hmac, smtplib, io, csv, math, zipfile, posixpath, uuid
import json, urllib.request, urllib.error, urllib.parse
import requests
import cloudinary.uploader
from pypdf import PdfReader
import psycopg
from psycopg.rows import dict_row
from functools import wraps
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from flask import Flask, render_template, request, redirect, url_for, session, flash, g, abort, Response, jsonify, send_file
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

app = Flask(__name__)

APP_ENV = os.environ.get("APP_ENV", "development").lower()
IS_PRODUCTION = APP_ENV == "production" or bool(os.environ.get("RENDER"))
SECRET_KEY = os.environ.get("SECRET_KEY")
DATABASE_URL = os.environ.get("DATABASE_URL")

if IS_PRODUCTION and not SECRET_KEY:
    raise RuntimeError("SECRET_KEY must be configured in production.")

if IS_PRODUCTION and not DATABASE_URL:
    raise RuntimeError("DATABASE_URL must be configured in production.")

app.config["SECRET_KEY"] = SECRET_KEY or "local-development-only-secret"
app.config["DATABASE"] = os.path.join(app.root_path, "online_sale.db")
app.config["DATABASE_URL"] = DATABASE_URL


app.config["MAX_CONTENT_LENGTH"] = 400 * 1024 * 1024

def upload_product_images(files):
    selected = [f for f in files if f and f.filename]

    if len(selected) > 7:
        raise ValueError("Maximum 7 product photos are allowed.")

    if selected and not os.environ.get("CLOUDINARY_URL"):
        raise RuntimeError("Cloudinary storage is not configured.")

    uploaded = []
    for photo in selected:
        if not photo.mimetype or not photo.mimetype.startswith("image/"):
            raise ValueError("Please select image files only.")

        result = cloudinary.uploader.upload(
            photo,
            folder="nrp-store/products",
            resource_type="image"
        )
        uploaded.append(result["secure_url"])

    return uploaded


def upload_app_icon(icon_file):
    if not icon_file or not icon_file.filename:
        return None

    ext = Path(icon_file.filename).suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise ValueError("Logo must be PNG, JPG or WEBP.")

    data = icon_file.stream.read(5 * 1024 * 1024 + 1)
    if not data or len(data) > 5 * 1024 * 1024:
        raise ValueError("Logo must be between 1 byte and 5 MB.")

    valid_image = (
        (ext == ".png" and data.startswith(bytes.fromhex("89504E470D0A1A0A"))) or
        (ext in {".jpg", ".jpeg"} and data.startswith(bytes.fromhex("FFD8FF"))) or
        (ext == ".webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP")
    )
    if not valid_image:
        raise ValueError("Invalid logo image.")

    if not os.environ.get("CLOUDINARY_URL"):
        raise RuntimeError("Cloudinary storage is not configured.")

    result = cloudinary.uploader.upload(
        io.BytesIO(data),
        folder="nrp-store/app_icons",
        resource_type="image"
    )

    secure_url = result.get("secure_url", "")
    if not secure_url.startswith("https://"):
        raise RuntimeError("Cloudinary did not return a secure image URL.")

    return secure_url


def upload_termux_document(document):
    if not document or not document.filename:
        return None

    ext = Path(document.filename).suffix.lower()
    if ext != ".pdf":
        raise ValueError("Only PDF documentation is allowed.")

    data = document.stream.read(10 * 1024 * 1024 + 1)
    if not data or len(data) > 10 * 1024 * 1024:
        raise ValueError("PDF must be smaller than 10 MB.")

    if not data.startswith(b"%PDF-"):
        raise ValueError("Invalid PDF file.")

    if not os.environ.get("CLOUDINARY_URL"):
        raise RuntimeError("Cloudinary storage is not configured.")

    result = cloudinary.uploader.upload(
        io.BytesIO(data),
        folder="nrp-store/termux_docs",
        resource_type="raw"
    )

    url = result.get("secure_url", "")
    if not url.startswith("https://"):
        raise RuntimeError("Secure PDF URL unavailable.")

    return url



def process_nrp_ai_pdf(document):
    if not document or not document.filename:
        raise ValueError("Please select a PDF book.")

    if Path(document.filename).suffix.lower() != ".pdf":
        raise ValueError("Only PDF books are allowed.")

    data = document.stream.read(10 * 1024 * 1024 + 1)

    if not data or len(data) > 10 * 1024 * 1024:
        raise ValueError("PDF must be smaller than 10 MB.")

    if not data.startswith(b"%PDF-"):
        raise ValueError("Invalid PDF file.")

    if not os.environ.get("CLOUDINARY_URL"):
        raise RuntimeError("Cloudinary storage is not configured.")

    try:
        reader = PdfReader(io.BytesIO(data), strict=False)

        if reader.is_encrypted:
            raise ValueError("Password-protected PDFs are not supported.")

        if len(reader.pages) > 500:
            raise ValueError("PDF must have 500 pages or fewer.")

        chunks = []
        total_chars = 0

        for page_number, page in enumerate(reader.pages, start=1):
            page_text = (page.extract_text() or "").strip()

            for start in range(0, len(page_text), 2750):
                chunk = page_text[start:start + 3000].strip()
                if chunk:
                    total_chars += len(chunk)
                    if total_chars > 1500000:
                        raise ValueError("Extracted PDF text is too large.")
                    chunks.append((f"Page {page_number}", chunk))

        if not chunks:
            raise ValueError(
                "No selectable text found. This may be a scanned PDF."
            )

    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Could not read this PDF file.") from exc

    result = cloudinary.uploader.upload(
        io.BytesIO(data),
        folder="nrp-store/nrp_ai_books",
        resource_type="raw"
    )

    url = result.get("secure_url", "")
    if not url.startswith("https://"):
        raise RuntimeError("Secure PDF URL unavailable.")

    return url, chunks


class PostgresDB:
    def __init__(self, url):
        self.conn = psycopg.connect(url, row_factory=dict_row)

    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("?", "%s"), params)

    def executemany(self, sql, params):
        cur = self.conn.cursor()
        cur.executemany(sql.replace("?", "%s"), params)
        return cur

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        self.conn.close()


def db():
    if "db" not in g:
        if app.config["DATABASE_URL"]:
            g.db = PostgresDB(app.config["DATABASE_URL"])
        else:
            g.db = sqlite3.connect(app.config["DATABASE"])
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
    return g.db

@app.teardown_appcontext
def close_db(error=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()

def init_db():
    if app.config["DATABASE_URL"]:
        conn = psycopg.connect(
            app.config["DATABASE_URL"],
            row_factory=dict_row
        )
        try:
            statements = [
                """CREATE TABLE IF NOT EXISTS users (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    name TEXT NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    password TEXT NOT NULL,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    phone TEXT,
                    phone_verified INTEGER NOT NULL DEFAULT 0
                )""",
                """CREATE TABLE IF NOT EXISTS products (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    price DOUBLE PRECISION NOT NULL,
                    category TEXT NOT NULL DEFAULT 'General',
                    image TEXT NOT NULL DEFAULT '',
                    stock INTEGER NOT NULL DEFAULT 10,
                    featured INTEGER NOT NULL DEFAULT 0,
                    owner_id BIGINT
                )""",
                """CREATE TABLE IF NOT EXISTS orders (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES users(id),
                    customer_name TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    address TEXT NOT NULL,
                    total DOUBLE PRECISION NOT NULL,
                    status TEXT NOT NULL DEFAULT 'Pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )""",
                """CREATE TABLE IF NOT EXISTS order_items (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    order_id BIGINT NOT NULL REFERENCES orders(id),
                    product_id BIGINT NOT NULL,
                    product_name TEXT NOT NULL,
                    price DOUBLE PRECISION NOT NULL,
                    quantity INTEGER NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS password_reset_otps (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            email TEXT NOT NULL,
            otp_hash TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            used INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS addresses (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES users(id),
                    full_name TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    pincode TEXT NOT NULL,
                    house TEXT NOT NULL,
                    area TEXT NOT NULL,
                    landmark TEXT DEFAULT '',
                    city TEXT NOT NULL,
                    state TEXT NOT NULL,
                    address_type TEXT NOT NULL DEFAULT 'Home',
                    is_default INTEGER NOT NULL DEFAULT 0
                )""",
                """CREATE TABLE IF NOT EXISTS wishlist (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    product_id BIGINT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, product_id)
                )""",
                """CREATE TABLE IF NOT EXISTS apps (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'Tools',
                    version TEXT NOT NULL DEFAULT '1.0',
                    package_name TEXT NOT NULL DEFAULT '',
                    icon_url TEXT NOT NULL DEFAULT '',
                    screenshots TEXT NOT NULL DEFAULT '[]',
                    download_url TEXT NOT NULL DEFAULT '',
                    file_size TEXT NOT NULL DEFAULT '',
                    featured INTEGER NOT NULL DEFAULT 0,
                    owner_admin_id BIGINT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )""",
                """CREATE TABLE IF NOT EXISTS product_reviews (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    product_id BIGINT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5),
                    review TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, product_id)
                )"""
            ]

            for statement in statements:
                conn.execute(statement)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS termux_tools (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'General',
                    price DOUBLE PRECISION NOT NULL DEFAULT 0,
                    command TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("ALTER TABLE termux_tools ADD COLUMN IF NOT EXISTS document_url TEXT")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS termux_payments (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    tool_id BIGINT NOT NULL REFERENCES termux_tools(id),
                    user_id BIGINT NOT NULL REFERENCES users(id),
                    utr TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'Pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS termux_guest_payments (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    tool_id BIGINT NOT NULL REFERENCES termux_tools(id),
                    order_code TEXT NOT NULL UNIQUE,
                    access_token_hash TEXT NOT NULL,
                    utr TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'Pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)


            conn.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone TEXT"
            )
            conn.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone_verified INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute("""
                CREATE TABLE IF NOT EXISTS phone_login_otps (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    phone TEXT NOT NULL,
                    provider_session_id TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    user_id BIGINT REFERENCES users(id),
                    expires_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    used INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
            """)
            conn.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_delivery INTEGER NOT NULL DEFAULT 0"
            )

            conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS admin_owner_id BIGINT")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS delivery_assignments (
                    order_id BIGINT PRIMARY KEY REFERENCES orders(id) ON DELETE CASCADE,
                    delivery_user_id BIGINT NOT NULL REFERENCES users(id),
                    assigned_by BIGINT NOT NULL REFERENCES users(id),
                    assigned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute(
                "ALTER TABLE products ADD COLUMN IF NOT EXISTS owner_id BIGINT"
            )
            conn.execute(
                "ALTER TABLE apps ADD COLUMN IF NOT EXISTS owner_admin_id BIGINT"
            )
            conn.execute(
                "ALTER TABLE products ADD COLUMN IF NOT EXISTS images TEXT NOT NULL DEFAULT '[]'"
            )
            conn.execute(
                "ALTER TABLE orders ADD COLUMN IF NOT EXISTS qr_token TEXT"
            )
            conn.execute(
                "ALTER TABLE orders ADD COLUMN IF NOT EXISTS cancel_reason TEXT"
            )
            conn.execute(
                "ALTER TABLE orders ADD COLUMN IF NOT EXISTS cancel_note TEXT"
            )
            conn.execute(
                "ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivered_at TIMESTAMP"
            )

            conn.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS owner_admin_id BIGINT")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_qr_token ON orders(qr_token)"
            )
            old_orders = conn.execute(
                "SELECT id FROM orders WHERE qr_token IS NULL OR qr_token=''"
            ).fetchall()
            for order in old_orders:
                conn.execute(
                    "UPDATE orders SET qr_token=? WHERE id=?",
                    (secrets.token_urlsafe(32), order["id"])
                )

            # Create the production admin once, using Render environment variables.
            admin_email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
            admin_password = os.environ.get("ADMIN_PASSWORD", "")

            if bool(admin_email) != bool(admin_password):
                raise RuntimeError(
                    "Both ADMIN_EMAIL and ADMIN_PASSWORD must be configured together."
                )

            if admin_email and admin_password:
                existing_admin = conn.execute(
                    "SELECT id, is_admin FROM users WHERE LOWER(email)=%s",
                    (admin_email,)
                ).fetchone()

                if existing_admin is None:
                    admin_name = os.environ.get("ADMIN_NAME", "NRP Store Admin").strip()
                    password_hash = generate_password_hash(admin_password)

                    conn.execute(
                        """INSERT INTO users
                           (name, email, password, is_admin, is_delivery)
                           VALUES (%s, %s, %s, 1, 0)""",
                        (admin_name or "NRP Store Admin", admin_email, password_hash)
                    )
                    print("Configured admin account created.")
                elif not bool(existing_admin["is_admin"]):
                    raise RuntimeError(
                        "ADMIN_EMAIL already belongs to a non-admin account. "
                        "Choose a different ADMIN_EMAIL."
                    )

            admin_count = conn.execute(
                "SELECT COUNT(*) AS admin_count FROM users WHERE is_admin=1"
            ).fetchone()["admin_count"]

            if admin_count == 1:
                admin_row = conn.execute(
                    "SELECT id FROM users WHERE is_admin=1 LIMIT 1"
                ).fetchone()
                admin_id = admin_row["id"]

                conn.execute(
                    "UPDATE products SET owner_id=? WHERE owner_id IS NULL",
                    (admin_id,)
                )
                conn.execute(
                    "UPDATE users SET admin_owner_id=? WHERE is_delivery=1 AND admin_owner_id IS NULL",
                    (admin_id,)
                )

            conn.execute("""
                UPDATE orders
                SET owner_admin_id = (
                    SELECT MIN(p.owner_id)
                    FROM order_items oi
                    JOIN products p ON p.id=oi.product_id
                    WHERE oi.order_id=orders.id
                )
                WHERE owner_admin_id IS NULL
                AND (
                    SELECT COUNT(DISTINCT p.owner_id)
                    FROM order_items oi
                    JOIN products p ON p.id=oi.product_id
                    WHERE oi.order_id=orders.id AND p.owner_id IS NOT NULL
                )=1
                AND NOT EXISTS (
                    SELECT 1
                    FROM order_items oi
                    LEFT JOIN products p ON p.id=oi.product_id
                    WHERE oi.order_id=orders.id
                    AND (p.id IS NULL OR p.owner_id IS NULL)
                )
            """)


            conn.execute("""
                CREATE TABLE IF NOT EXISTS nrp_ai_documents (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    title TEXT NOT NULL,
                    source_type TEXT NOT NULL DEFAULT 'text',
                    file_url TEXT NOT NULL DEFAULT '',
                    source_url TEXT NOT NULL DEFAULT '',
                    language TEXT NOT NULL DEFAULT 'English',
                    category TEXT NOT NULL DEFAULT 'General',
                    status TEXT NOT NULL DEFAULT 'active',
                    owner_admin_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS nrp_ai_knowledge (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    document_id BIGINT REFERENCES nrp_ai_documents(id) ON DELETE CASCADE,
                    title TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    language TEXT NOT NULL DEFAULT 'English',
                    category TEXT NOT NULL DEFAULT 'General',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS nrp_ai_chats (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    question TEXT NOT NULL,
                    answer TEXT NOT NULL DEFAULT '',
                    language TEXT NOT NULL DEFAULT 'English',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                ALTER TABLE nrp_ai_chats
                ADD COLUMN IF NOT EXISTS source_type TEXT NOT NULL DEFAULT 'Unknown'
            """)
            conn.execute("""
                ALTER TABLE nrp_ai_chats
                ADD COLUMN IF NOT EXISTS conversation_id TEXT
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS nrp_ai_feedback (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    chat_id BIGINT REFERENCES nrp_ai_chats(id) ON DELETE CASCADE,
                    user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
                    rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5),
                    feedback TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            conn.commit()
            print("Neon database initialized safely.")

        finally:
            conn.close()

        return

    conn = sqlite3.connect(app.config["DATABASE"])
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS users (
      id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
      email TEXT UNIQUE NOT NULL, password TEXT NOT NULL,
      is_admin INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS products (
      id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
      description TEXT NOT NULL DEFAULT '', price REAL NOT NULL,
      category TEXT NOT NULL DEFAULT 'General', image TEXT NOT NULL DEFAULT '',
      stock INTEGER NOT NULL DEFAULT 10, featured INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS orders (
      id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
      customer_name TEXT NOT NULL, phone TEXT NOT NULL, address TEXT NOT NULL,
      total REAL NOT NULL, status TEXT NOT NULL DEFAULT 'Pending',
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
      FOREIGN KEY(user_id) REFERENCES users(id)
    );
    CREATE TABLE IF NOT EXISTS order_items (
      id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL,
      product_id INTEGER NOT NULL, product_name TEXT NOT NULL,
      price REAL NOT NULL, quantity INTEGER NOT NULL,
      FOREIGN KEY(order_id) REFERENCES orders(id)
    );
    """)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS password_reset_otps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT NOT NULL,
        otp_hash TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        used INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS addresses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        full_name TEXT NOT NULL,
        phone TEXT NOT NULL,
        pincode TEXT NOT NULL,
        house TEXT NOT NULL,
        area TEXT NOT NULL,
        landmark TEXT DEFAULT '',
        city TEXT NOT NULL,
        state TEXT NOT NULL,
        address_type TEXT NOT NULL DEFAULT 'Home',
        is_default INTEGER NOT NULL DEFAULT 0,
        FOREIGN KEY(user_id) REFERENCES users(id)
    )
    """)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS wishlist (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, product_id),
        FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE
    )
    """)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS product_reviews (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5),
        review TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, product_id),
        FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE,
        FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
    )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS apps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'Tools',
            version TEXT NOT NULL DEFAULT '1.0',
            package_name TEXT NOT NULL DEFAULT '',
            icon_url TEXT NOT NULL DEFAULT '',
            screenshots TEXT NOT NULL DEFAULT '[]',
            download_url TEXT NOT NULL DEFAULT '',
            file_size TEXT NOT NULL DEFAULT '',
            featured INTEGER NOT NULL DEFAULT 0,
            owner_admin_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS termux_tools (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT 'General',
        price REAL NOT NULL DEFAULT 0,
        command TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS termux_payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tool_id INTEGER NOT NULL REFERENCES termux_tools(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        utr TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'Pending',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS termux_guest_payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tool_id INTEGER NOT NULL REFERENCES termux_tools(id),
        order_code TEXT NOT NULL UNIQUE,
        access_token_hash TEXT NOT NULL,
        utr TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'Pending',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)

    termux_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(termux_tools)")
    }
    if "document_url" not in termux_columns:
        conn.execute("ALTER TABLE termux_tools ADD COLUMN document_url TEXT")

    columns = {row[1] for row in conn.execute("PRAGMA table_info(products)")}
    if "owner_id" not in columns:
        conn.execute("ALTER TABLE products ADD COLUMN owner_id INTEGER")
    if "images" not in columns:
        conn.execute("ALTER TABLE products ADD COLUMN images TEXT NOT NULL DEFAULT '[]'")
    user_columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    if "phone" not in user_columns:
        conn.execute("ALTER TABLE users ADD COLUMN phone TEXT")
    if "phone_verified" not in user_columns:
        conn.execute("ALTER TABLE users ADD COLUMN phone_verified INTEGER NOT NULL DEFAULT 0")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS phone_login_otps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT NOT NULL,
            provider_session_id TEXT NOT NULL,
            purpose TEXT NOT NULL,
            user_id INTEGER REFERENCES users(id),
            expires_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            used INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """)
    if "is_delivery" not in user_columns:
        conn.execute("ALTER TABLE users ADD COLUMN is_delivery INTEGER NOT NULL DEFAULT 0")


    if "admin_owner_id" not in user_columns:
        conn.execute("ALTER TABLE users ADD COLUMN admin_owner_id INTEGER")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS delivery_assignments (
            order_id INTEGER PRIMARY KEY REFERENCES orders(id) ON DELETE CASCADE,
            delivery_user_id INTEGER NOT NULL REFERENCES users(id),
            assigned_by INTEGER NOT NULL REFERENCES users(id),
            assigned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    order_columns = {row[1] for row in conn.execute("PRAGMA table_info(orders)")}
    if "qr_token" not in order_columns:
        conn.execute("ALTER TABLE orders ADD COLUMN qr_token TEXT")
    if "cancel_reason" not in order_columns:
        conn.execute("ALTER TABLE orders ADD COLUMN cancel_reason TEXT")
    if "cancel_note" not in order_columns:
        conn.execute("ALTER TABLE orders ADD COLUMN cancel_note TEXT")
    if "delivered_at" not in order_columns:
        conn.execute("ALTER TABLE orders ADD COLUMN delivered_at TEXT")

    if "owner_admin_id" not in order_columns:
        conn.execute("ALTER TABLE orders ADD COLUMN owner_admin_id INTEGER")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_qr_token ON orders(qr_token)")
    old_orders = conn.execute(
        "SELECT id FROM orders WHERE qr_token IS NULL OR qr_token=''"
    ).fetchall()
    for order in old_orders:
        conn.execute(
            "UPDATE orders SET qr_token=? WHERE id=?",
            (secrets.token_urlsafe(32), order[0])
        )

    count = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    if count == 0:
        samples = [
          ("Aurora Headphones","Immersive sound, soft cushions and long battery life.",2499,"Electronics","https://images.unsplash.com/photo-1505740420928-5e560c06d30e?w=900",18,1),
          ("Minimal Watch","A clean everyday timepiece with a premium finish.",3199,"Fashion","https://images.unsplash.com/photo-1524805444758-089113d48a6d?w=900",12,1),
          ("Urban Backpack","A versatile backpack for work, travel and daily use.",1899,"Accessories","https://images.unsplash.com/photo-1553062407-98eeb64c6a62?w=900",20,1),
          ("Studio Speaker","Compact wireless speaker with rich, balanced audio.",2799,"Electronics","https://images.unsplash.com/photo-1608043152269-423dbba4e7e1?w=900",9,0),
          ("Classic Sneakers","Comfortable streetwear sneakers for everyday style.",2299,"Fashion","https://images.unsplash.com/photo-1542291026-7eec264c27ff?w=900",15,0),
          ("Desk Lamp","Modern ambient lighting for a focused workspace.",1499,"Home","https://images.unsplash.com/photo-150 પ્રકાશ?w=900",7,0)
        ]
        # Replace any malformed sample image with a valid remote image.
        samples[-1] = ("Desk Lamp","Modern ambient lighting for a focused workspace.",1499,"Home","https://images.unsplash.com/photo-1507473885765-e6ed057f782c?w=900",7,0)
        conn.executemany("INSERT INTO products(name,description,price,category,image,stock,featured) VALUES(?,?,?,?,?,?,?)", samples)
    admin_email = os.environ.get("ADMIN_EMAIL", "admin@onlinesale.local")
    admin_password = os.environ.get("ADMIN_PASSWORD", "Admin@12345")
    existing = conn.execute("SELECT id FROM users WHERE email=?", (admin_email,)).fetchone()
    if not existing:
        conn.execute("INSERT INTO users(name,email,password,is_admin) VALUES(?,?,?,1)",
                     ("Store Admin", admin_email, generate_password_hash(admin_password)))
    admin_row = conn.execute("SELECT id FROM users WHERE email=?", (admin_email,)).fetchone()
    admin_count = conn.execute(
        "SELECT COUNT(*) FROM users WHERE is_admin=1"
    ).fetchone()[0]
    if admin_count == 1 and admin_row:
        conn.execute(
            "UPDATE products SET owner_id=? WHERE owner_id IS NULL",
            (admin_row[0],)
        )
        conn.execute(
            "UPDATE users SET admin_owner_id=? WHERE is_delivery=1 AND admin_owner_id IS NULL",
            (admin_row[0],)
        )

    conn.execute("""
        UPDATE orders
        SET owner_admin_id = (
            SELECT MIN(p.owner_id)
            FROM order_items oi
            JOIN products p ON p.id=oi.product_id
            WHERE oi.order_id=orders.id
        )
        WHERE owner_admin_id IS NULL
        AND (
            SELECT COUNT(DISTINCT p.owner_id)
            FROM order_items oi
            JOIN products p ON p.id=oi.product_id
            WHERE oi.order_id=orders.id AND p.owner_id IS NOT NULL
        )=1
        AND NOT EXISTS (
            SELECT 1
            FROM order_items oi
            LEFT JOIN products p ON p.id=oi.product_id
            WHERE oi.order_id=orders.id
            AND (p.id IS NULL OR p.owner_id IS NULL)
        )
    """)


    conn.execute("""
        CREATE TABLE IF NOT EXISTS nrp_ai_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            source_type TEXT NOT NULL DEFAULT 'text',
            file_url TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL DEFAULT '',
            language TEXT NOT NULL DEFAULT 'English',
            category TEXT NOT NULL DEFAULT 'General',
            status TEXT NOT NULL DEFAULT 'active',
            owner_admin_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS nrp_ai_knowledge (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            document_id INTEGER REFERENCES nrp_ai_documents(id) ON DELETE CASCADE,
            title TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            language TEXT NOT NULL DEFAULT 'English',
            category TEXT NOT NULL DEFAULT 'General',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS nrp_ai_chats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            question TEXT NOT NULL,
            answer TEXT NOT NULL DEFAULT '',
            language TEXT NOT NULL DEFAULT 'English',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(nrp_ai_chats)")
    }
    if "source_type" not in columns:
        conn.execute("""
            ALTER TABLE nrp_ai_chats
            ADD COLUMN source_type TEXT NOT NULL DEFAULT 'Unknown'
        """)
    if "conversation_id" not in columns:
        conn.execute("""
            ALTER TABLE nrp_ai_chats
            ADD COLUMN conversation_id TEXT
        """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS nrp_ai_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER REFERENCES nrp_ai_chats(id) ON DELETE CASCADE,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5),
            feedback TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    conn.commit()
    conn.close()

@app.context_processor
def common():
    cart = session.get("cart", {})
    return {"cart_count": sum(int(q) for q in cart.values()),
            "current_user": session.get("user")}

def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("user"):
            flash("Please sign in to continue.", "warning")
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper

def ai_login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("user"):
            return redirect(url_for("nrp_ai_login"))
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("user") or not session["user"].get("is_admin"):
            abort(403)
        return fn(*args, **kwargs)
    return wrapper


def delivery_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("user"):
            return redirect(url_for("login"))
        if not session["user"].get("is_delivery"):
            abort(403)
        return fn(*args, **kwargs)
    return wrapper

@app.route("/")
def index():
    return redirect(url_for("apps_home"))

@app.route("/privacy")
def privacy_policy():
    return render_template("privacy_policy.html")


@app.route("/terms")
def terms_of_service():
    return render_template("terms.html")


@app.route("/product/<int:product_id>")
def product_detail(product_id):
    product = db().execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
    if not product:
        abort(404)

    try:
        gallery_images = json.loads(product["images"] or "[]")
    except (TypeError, ValueError):
        gallery_images = []

    if not isinstance(gallery_images, list):
        gallery_images = []

    if not gallery_images and product["image"]:
        gallery_images = [product["image"]]

    conn = db()

    stats = conn.execute(
        """SELECT AVG(rating) AS average_rating, COUNT(*) AS review_count
           FROM product_reviews WHERE product_id=?""",
        (product_id,)
    ).fetchone()

    average_rating = round(float(stats["average_rating"] or 0), 1)
    review_count = stats["review_count"]

    reviews = conn.execute(
        """SELECT product_reviews.rating, product_reviews.review,
                  product_reviews.created_at, users.name
           FROM product_reviews
           JOIN users ON users.id=product_reviews.user_id
           WHERE product_reviews.product_id=?
           ORDER BY product_reviews.created_at DESC""",
        (product_id,)
    ).fetchall()

    can_review = False
    existing_review = None

    if session.get("user"):
        user_id = session["user"]["id"]

        purchase = conn.execute(
            """SELECT 1 FROM orders
               JOIN order_items ON order_items.order_id=orders.id
               WHERE orders.user_id=?
               AND order_items.product_id=?
               AND orders.status='Delivered'
               LIMIT 1""",
            (user_id, product_id)
        ).fetchone()

        can_review = bool(purchase)

        existing_review = conn.execute(
            """SELECT rating, review FROM product_reviews
               WHERE user_id=? AND product_id=?""",
            (user_id, product_id)
        ).fetchone()

    review_csrf_token = session.setdefault(
        "review_csrf_token", secrets.token_urlsafe(32)
    )

    return render_template(
        "product.html",
        product=product,
        gallery_images=gallery_images,
        average_rating=average_rating,
        review_count=review_count,
        reviews=reviews,
        can_review=can_review,
        existing_review=existing_review,
        review_csrf_token=review_csrf_token
    )



@app.route("/product/<int:product_id>/review", methods=["POST"])
@login_required
def submit_product_review(product_id):
    conn = db()
    product = conn.execute(
        "SELECT id FROM products WHERE id=?",
        (product_id,)
    ).fetchone()

    if not product:
        abort(404)

    submitted_token = request.form.get("csrf_token", "")
    expected_token = session.get("review_csrf_token", "")

    if (
        not expected_token
        or not submitted_token
        or not hmac.compare_digest(expected_token, submitted_token)
    ):
        abort(400)

    user_id = session["user"]["id"]

    purchase = conn.execute(
        """SELECT 1 FROM orders
           JOIN order_items ON order_items.order_id=orders.id
           WHERE orders.user_id=?
           AND order_items.product_id=?
           AND orders.status='Delivered'
           LIMIT 1""",
        (user_id, product_id)
    ).fetchone()

    if not purchase:
        flash("Only customers with a delivered order can review this product.", "warning")
        return redirect(url_for("product_detail", product_id=product_id))

    try:
        rating = int(request.form.get("rating", ""))
    except (TypeError, ValueError):
        rating = 0

    review_text = request.form.get("review", "").strip()

    if rating not in range(1, 6):
        flash("Please select a rating from 1 to 5 stars.", "warning")
        return redirect(url_for("product_detail", product_id=product_id))

    if not review_text or len(review_text) > 1000:
        flash("Please write a review of up to 1000 characters.", "warning")
        return redirect(url_for("product_detail", product_id=product_id))

    existing = conn.execute(
        "SELECT id FROM product_reviews WHERE product_id=? AND user_id=?",
        (product_id, user_id)
    ).fetchone()

    if existing:
        conn.execute(
            """UPDATE product_reviews
               SET rating=?, review=?, updated_at=CURRENT_TIMESTAMP
               WHERE id=?""",
            (rating, review_text, existing["id"])
        )
        message = "Your review has been updated."
    else:
        conn.execute(
            """INSERT INTO product_reviews
               (product_id, user_id, rating, review)
               VALUES(?,?,?,?)""",
            (product_id, user_id, rating, review_text)
        )
        message = "Thank you! Your product review has been submitted."

    conn.commit()
    flash(message, "success")
    return redirect(url_for("product_detail", product_id=product_id))


@app.route("/sitemap.xml")
def sitemap():
    apps_list = db().execute(
        "SELECT id FROM apps ORDER BY id DESC"
    ).fetchall()

    urls = [url_for("apps_home", _external=True)]
    urls.extend(
        url_for("app_details", app_id=row["id"], _external=True)
        for row in apps_list
    )

    xml_urls = "".join(
        f"<url><loc>{u}</loc></url>" for u in urls
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + xml_urls + '</urlset>'
    )
    return Response(xml, mimetype="application/xml")


@app.route("/robots.txt")
def robots_txt():
    content = (
        "User-agent: *\n"
        "Allow: /\n"
        "Sitemap: " + url_for("sitemap", _external=True) + "\n"
    )
    return Response(content, mimetype="text/plain")


def otp_hash(email, otp):
    message = (email + ":" + otp).encode()
    return hmac.new(
        app.config["SECRET_KEY"].encode(),
        message,
        hashlib.sha256
    ).hexdigest()


def send_reset_email(email, otp):
    api_key = os.environ.get("RESEND_API_KEY")
    if not api_key:
        raise RuntimeError("RESEND_API_KEY is not configured")

    payload = {
        "from": "NRP STORE <onboarding@resend.dev>",
        "to": [email],
        "subject": "NRP STORE - Password Reset OTP",
        "text": (
            f"Your NRP STORE password reset OTP is: {otp}\n\n"
            "This OTP expires in 5 minutes. Do not share it with anyone."
        )
    }

    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "NRP-STORE/1.0"
        },
        method="POST"
    )

    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            result = response.read().decode("utf-8")
            app.logger.info("Resend email accepted: %s", result)
    except urllib.error.HTTPError as exc:
        error = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Resend API error {exc.code}: {error}"
        ) from exc


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        generic = "If this email is registered, a reset OTP will be sent."

        user = db().execute(
            "SELECT id FROM users WHERE email=?", (email,)
        ).fetchone()

        if user:
            last = db().execute(
                "SELECT created_at FROM password_reset_otps "
                "WHERE email=? ORDER BY id DESC LIMIT 1",
                (email,)
            ).fetchone()

            now = datetime.now(timezone.utc)

            if last:
                previous = datetime.fromisoformat(last["created_at"])
                if now - previous < timedelta(seconds=60):
                    flash("Please wait 60 seconds before requesting another OTP.", "warning")
                    return redirect(url_for("forgot_password"))

            otp = f"{secrets.randbelow(1000000):06d}"
            created = now.isoformat()
            expires = (now + timedelta(minutes=5)).isoformat()

            db().execute(
                "UPDATE password_reset_otps SET used=1 WHERE email=? AND used=0",
                (email,)
            )
            db().execute(
                "INSERT INTO password_reset_otps "
                "(email, otp_hash, expires_at, attempts, used, created_at) "
                "VALUES (?, ?, ?, 0, 0, ?)",
                (email, otp_hash(email, otp), expires, created)
            )
            db().commit()

            try:
                send_reset_email(email, otp)
            except Exception:
                app.logger.exception("Password reset email send failed")
                db().execute(
                    "UPDATE password_reset_otps SET used=1 "
                    "WHERE email=? AND created_at=?",
                    (email, created)
                )
                db().commit()
                flash("If this email is registered, a reset OTP will be sent. Please try again shortly.", "success")
                return redirect(url_for("forgot_password"))

        flash(generic, "success")
        return redirect(url_for("verify_otp"))

    return render_template("forgot_password.html")


@app.route("/verify-otp", methods=["GET", "POST"])
def verify_otp():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        otp = request.form.get("otp", "").strip()

        row = db().execute(
            "SELECT * FROM password_reset_otps "
            "WHERE email=? AND used=0 ORDER BY id DESC LIMIT 1",
            (email,)
        ).fetchone()

        if not row:
            flash("OTP invalid or expired. Request a new OTP.", "danger")
            return redirect(url_for("forgot_password"))

        now = datetime.now(timezone.utc)
        expiry = datetime.fromisoformat(row["expires_at"])

        if now >= expiry or row["attempts"] >= 5:
            db().execute(
                "UPDATE password_reset_otps SET used=1 WHERE id=?",
                (row["id"],)
            )
            db().commit()
            flash("OTP expired. Request a new OTP.", "danger")
            return redirect(url_for("forgot_password"))

        if not hmac.compare_digest(row["otp_hash"], otp_hash(email, otp)):
            attempts = row["attempts"] + 1
            db().execute(
                "UPDATE password_reset_otps SET attempts=?, used=? WHERE id=?",
                (attempts, 1 if attempts >= 5 else 0, row["id"])
            )
            db().commit()
            flash("Incorrect OTP. Please try again.", "danger")
            return redirect(url_for("verify_otp"))

        db().execute(
            "UPDATE password_reset_otps SET used=2 WHERE id=?",
            (row["id"],)
        )
        db().commit()
        session["reset_otp_id"] = row["id"]
        session["reset_email"] = email
        return redirect(url_for("reset_password"))

    return render_template("verify_otp.html")


@app.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    otp_id = session.get("reset_otp_id")
    email = session.get("reset_email")

    if not otp_id or not email:
        return redirect(url_for("forgot_password"))

    row = db().execute(
        "SELECT * FROM password_reset_otps WHERE id=? AND email=? AND used=2",
        (otp_id, email)
    ).fetchone()

    if not row or datetime.now(timezone.utc) >= datetime.fromisoformat(row["expires_at"]):
        session.pop("reset_otp_id", None)
        session.pop("reset_email", None)
        flash("Reset session expired. Please request a new OTP.", "danger")
        return redirect(url_for("forgot_password"))

    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")

        if len(password) < 8:
            flash("Password must be at least 8 characters.", "danger")
        elif password != confirm:
            flash("Passwords do not match.", "danger")
        else:
            db().execute(
                "UPDATE users SET password=? WHERE email=?",
                (generate_password_hash(password), email)
            )
            db().execute(
                "UPDATE password_reset_otps SET used=1 WHERE id=?",
                (otp_id,)
            )
            db().commit()
            session.pop("reset_otp_id", None)
            session.pop("reset_email", None)
            flash("Password changed successfully. Please log in.", "success")
            return redirect(url_for("login"))

    return render_template("reset_password.html")



@app.route("/register", methods=["GET", "POST"])
def register():
    return redirect(url_for("apps_home"))


@app.route("/login", methods=["GET", "POST"])
def login():
    return redirect(url_for("apps_home"))


@app.route("/control-room", methods=["GET", "POST"])
def admin_login():
    if session.get("user") and session["user"].get("is_admin"):
        return redirect(url_for("admin_apps"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        user = db().execute(
            "SELECT * FROM users WHERE email=?",
            (email,)
        ).fetchone()

        if user and bool(user["is_admin"]) and check_password_hash(
            user["password"], password
        ):
            session.clear()
            session["user"] = {
                "id": user["id"],
                "name": user["name"],
                "email": user["email"],
                "is_admin": True,
                "is_delivery": bool(user["is_delivery"])
            }
            flash("Admin login successful.", "success")
            return redirect(url_for("admin_apps"))

        flash("Invalid admin credentials.", "danger")

    return render_template(
        "auth.html",
        mode="admin_login",
        google_client_id=""
    )


@app.route("/google/callback", methods=["POST"])
def google_callback():
    token = (request.json or {}).get("credential", "")
    client_id = os.environ.get("GOOGLE_CLIENT_ID", "")

    if not token or not client_id:
        return jsonify({"success": False, "message": "Google login is not configured."}), 400

    try:
        response = requests.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"id_token": token},
            timeout=10
        )
        if response.status_code != 200:
            return jsonify({"success": False, "message": "Google token verification failed."}), 401

        info = response.json()
        if info.get("aud") != client_id:
            return jsonify({"success": False, "message": "Invalid Google client."}), 401
        if info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
            return jsonify({"success": False, "message": "Invalid token issuer."}), 401
        if str(info.get("email_verified", "")).lower() != "true":
            return jsonify({"success": False, "message": "Google email is not verified."}), 401

        email = (info.get("email") or "").strip().lower()
        name = (info.get("name") or email.split("@")[0]).strip()
        if not email:
            return jsonify({"success": False, "message": "Google account email is missing."}), 400

        conn = db()
        user = conn.execute("SELECT * FROM users WHERE lower(email)=?", (email,)).fetchone()

        if not user:
            password_hash = generate_password_hash(secrets.token_urlsafe(32))
            conn.execute(
                "INSERT INTO users(name,email,password,is_admin) VALUES(?,?,?,0)",
                (name, email, password_hash)
            )
            conn.commit()
            user = conn.execute("SELECT * FROM users WHERE lower(email)=?", (email,)).fetchone()

        session.clear()
        session["user"] = {
            "id": user["id"],
            "name": user["name"],
            "email": user["email"],
            "is_admin": bool(user["is_admin"]),
            "is_delivery": bool(user["is_delivery"]) if "is_delivery" in user.keys() else False
        }
        return jsonify({"success": True, "redirect": url_for("nrp_ai_search")})

    except requests.RequestException:
        return jsonify({"success": False, "message": "Google verification service is unavailable."}), 503
    except Exception:
        app.logger.exception("NRP AI Google login failed")
        return jsonify({"success": False, "message": "Google login could not be completed."}), 500


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been signed out.", "success")
    return redirect(url_for("index"))

@app.route("/cart")
def cart():
    items, total = [], 0
    for pid, qty in session.get("cart", {}).items():
        p = db().execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        if p:
            subtotal = p["price"] * int(qty)
            items.append({"product":p,"quantity":int(qty),"subtotal":subtotal})
            total += subtotal
    return render_template("cart.html", items=items, total=total)

@app.route("/cart/add/<int:product_id>", methods=["POST"])
def add_to_cart(product_id):
    p = db().execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
    if not p: abort(404)
    cart = session.get("cart", {})
    cart[str(product_id)] = min(int(cart.get(str(product_id),0))+1, p["stock"])
    session["cart"] = cart
    flash("Added to your cart.", "success")
    return redirect(request.referrer or url_for("index"))

@app.route("/buy-now/<int:product_id>", methods=["POST"])
@login_required
def buy_now(product_id):
    product = db().execute(
        "SELECT id, stock FROM products WHERE id=?",
        (product_id,)
    ).fetchone()

    if not product:
        abort(404)

    if product["stock"] <= 0:
        flash("This product is out of stock.", "warning")
        return redirect(url_for("product_detail", product_id=product_id))

    session["buy_now"] = {"product_id": product_id, "quantity": 1}
    return redirect(url_for("checkout", direct="1"))


@app.route("/cart/update", methods=["POST"])
def update_cart():
    cart = session.get("cart", {})
    for pid in list(cart):
        try:
            qty = int(request.form.get(pid, 0))
        except ValueError:
            qty = 0
        p = db().execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()
        if not p or qty <= 0: cart.pop(pid, None)
        else: cart[pid] = min(qty, p["stock"])
    session["cart"] = cart
    flash("Cart updated.", "success")
    return redirect(url_for("cart"))

@app.route("/addresses", methods=["GET", "POST"])
@login_required
def addresses():
    uid = session["user"]["id"]
    conn = db()

    if request.method == "POST":
        name = request.form.get("full_name", "").strip()
        phone = request.form.get("phone", "").strip()
        pincode = request.form.get("pincode", "").strip()
        house = request.form.get("house", "").strip()
        area = request.form.get("area", "").strip()
        landmark = request.form.get("landmark", "").strip()
        city = request.form.get("city", "").strip()
        state = request.form.get("state", "").strip()
        address_type = request.form.get("address_type", "Home")
        if (not all([name, phone, pincode, house, area, city, state])
                or not phone.isdigit() or len(phone) != 10
                or not pincode.isdigit() or len(pincode) != 6
                or address_type not in ("Home", "Work")):
            flash("Please enter valid delivery details.", "danger")
        else:
            is_default = 1 if not conn.execute(
                "SELECT id FROM addresses WHERE user_id=?", (uid,)
            ).fetchone() else 0
            conn.execute(
                """INSERT INTO addresses
                (user_id,full_name,phone,pincode,house,area,landmark,city,state,address_type,is_default)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (uid,name,phone,pincode,house,area,landmark,city,state,address_type,is_default)
            )
            conn.commit()
            flash("Delivery address saved.", "success")
            return redirect(url_for("addresses"))

    saved = conn.execute(
        "SELECT * FROM addresses WHERE user_id=? ORDER BY is_default DESC,id DESC",
        (uid,)
    ).fetchall()
    return render_template("addresses.html", addresses=saved)



@app.route("/addresses/<int:address_id>/edit", methods=["GET", "POST"])
@login_required
def edit_address(address_id):
    uid = session["user"]["id"]
    conn = db()
    address = conn.execute(
        "SELECT * FROM addresses WHERE id=? AND user_id=?",
        (address_id, uid)
    ).fetchone()
    if not address:
        abort(404)

    if request.method == "POST":
        fields = {
            key: request.form.get(key, "").strip()
            for key in ("full_name", "phone", "pincode", "house",
                        "area", "landmark", "city", "state")
        }
        address_type = request.form.get("address_type", "Home")
        if (not all(fields[k] for k in
                    ("full_name", "phone", "pincode", "house",
                     "area", "city", "state"))
                or not fields["phone"].isdigit()
                or len(fields["phone"]) != 10
                or not fields["pincode"].isdigit()
                or len(fields["pincode"]) != 6
                or address_type not in ("Home", "Work")):
            flash("Please enter valid delivery details.", "danger")
        else:
            conn.execute("""
                UPDATE addresses SET full_name=?, phone=?, pincode=?,
                house=?, area=?, landmark=?, city=?, state=?, address_type=?
                WHERE id=? AND user_id=?
            """, (*fields.values(), address_type, address_id, uid))
            conn.commit()
            flash("Address updated.", "success")
            return redirect(url_for("addresses"))

    return render_template("edit_address.html", address=address)


@app.route("/addresses/<int:address_id>/delete", methods=["POST"])
@login_required
def delete_address(address_id):
    uid = session["user"]["id"]
    conn = db()
    conn.execute(
        "DELETE FROM addresses WHERE id=? AND user_id=?",
        (address_id, uid)
    )
    conn.commit()
    flash("Address deleted if it existed.", "success")
    return redirect(url_for("addresses"))


@app.route("/addresses/<int:address_id>/default", methods=["POST"])
@login_required
def default_address(address_id):
    uid = session["user"]["id"]
    conn = db()
    address = conn.execute(
        "SELECT id FROM addresses WHERE id=? AND user_id=?",
        (address_id, uid)
    ).fetchone()
    if not address:
        abort(404)

    conn.execute("UPDATE addresses SET is_default=0 WHERE user_id=?", (uid,))
    conn.execute(
        "UPDATE addresses SET is_default=1 WHERE id=? AND user_id=?",
        (address_id, uid)
    )
    conn.commit()
    flash("Default address updated.", "success")
    return redirect(url_for("addresses"))


@app.route("/checkout", methods=["GET", "POST"])
@login_required
def checkout():
    uid = session["user"]["id"]
    conn = db()

    direct_order = (
        request.args.get("direct") == "1"
        or request.form.get("direct") == "1"
    )

    if direct_order:
        buy_data = session.get("buy_now")
        if not buy_data:
            flash("Please select a product first.", "warning")
            return redirect(url_for("index"))

        pid = str(buy_data["product_id"])
        qty = int(buy_data.get("quantity", 1))
        cart_items = {pid: qty}
    else:
        cart_items = session.get("cart", {})

    products, total = [], 0

    for pid, qty in cart_items.items():
        p = conn.execute(
            "SELECT * FROM products WHERE id=?", (pid,)
        ).fetchone()
        if p and int(qty) > 0:
            products.append((p, int(qty)))
            total += p["price"] * int(qty)

    if not products:
        flash("No products available for checkout.", "warning")
        return redirect(url_for("index"))

    owner_ids = {product["owner_id"] for product, qty in products}
    if len(owner_ids) != 1 or None in owner_ids:
        flash("Please place separate orders for products from different stores.", "warning")
        return redirect(url_for("cart"))
    owner_admin_id = next(iter(owner_ids))

    if request.method == "POST":
        choice = request.form.get("delivery_choice", "new")
        name = phone = address = ""
        valid_address = True

        if choice != "new":
            saved = conn.execute(
                "SELECT * FROM addresses WHERE id=? AND user_id=?",
                (choice, uid)
            ).fetchone()

            if saved:
                name = saved["full_name"]
                phone = saved["phone"]
                address = (
                    f'{saved["house"]}, {saved["area"]}, {saved["landmark"]}\n'
                    f'{saved["city"]}, {saved["state"]} - {saved["pincode"]}'
                )
            else:
                flash("Please select a valid saved address.", "danger")
                valid_address = False
        else:
            name = request.form.get("full_name", "").strip()
            phone = request.form.get("phone", "").strip()
            pincode = request.form.get("pincode", "").strip()
            house = request.form.get("house", "").strip()
            area = request.form.get("area", "").strip()
            landmark = request.form.get("landmark", "").strip()
            city = request.form.get("city", "").strip()
            state = request.form.get("state", "").strip()
            address_type = request.form.get("address_type", "Home")

            if (
                not all([name, phone, pincode, house, area, city, state])
                or not phone.isdigit() or len(phone) != 10
                or not pincode.isdigit() or len(pincode) != 6
                or address_type not in ("Home", "Work")
            ):
                flash("Please enter valid delivery details.", "danger")
                valid_address = False
            else:
                address = (
                    f"{house}, {area}, {landmark}\n"
                    f"{city}, {state} - {pincode}"
                )

        if valid_address:
            for product, qty in products:
                current = conn.execute(
                    "SELECT stock FROM products WHERE id=?",
                    (product["id"],)
                ).fetchone()
                if not current or qty > current["stock"]:
                    flash(
                        f'{product["name"]} is no longer available in the requested quantity.',
                        "danger"
                    )
                    valid_address = False
                    break

        if valid_address:
            if choice == "new" and request.form.get("save_address") == "yes":
                is_default = 1 if not conn.execute(
                    "SELECT id FROM addresses WHERE user_id=?", (uid,)
                ).fetchone() else 0

                conn.execute(
                    """INSERT INTO addresses
                    (user_id,full_name,phone,pincode,house,area,landmark,
                     city,state,address_type,is_default)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (uid, name, phone, pincode, house, area, landmark,
                     city, state, address_type, is_default)
                )

            qr_token = secrets.token_urlsafe(32)

            if app.config["DATABASE_URL"]:
                cur = conn.execute(
                    """INSERT INTO orders
                    (user_id,customer_name,phone,address,total,qr_token,status,owner_admin_id)
                    VALUES(?,?,?,?,?,?,?,?) RETURNING id""",
                    (uid, name, phone, address, total, qr_token, 'Confirmed', owner_admin_id)
                )
                oid = cur.fetchone()["id"]
            else:
                cur = conn.execute(
                    """INSERT INTO orders
                    (user_id,customer_name,phone,address,total,qr_token,status,owner_admin_id)
                    VALUES(?,?,?,?,?,?,?,?)""",
                    (uid, name, phone, address, total, qr_token, 'Confirmed', owner_admin_id)
                )
                oid = cur.lastrowid

            for product, qty in products:
                conn.execute(
                    """INSERT INTO order_items
                    (order_id,product_id,product_name,price,quantity)
                    VALUES(?,?,?,?,?)""",
                    (oid, product["id"], product["name"],
                     product["price"], qty)
                )
                conn.execute(
                    "UPDATE products SET stock=stock-? WHERE id=?",
                    (qty, product["id"])
                )

            conn.commit()

            if direct_order:
                session.pop("buy_now", None)
            else:
                session["cart"] = {}

            return redirect(url_for("order_success", order_id=oid))

    saved_addresses = conn.execute(
        "SELECT * FROM addresses WHERE user_id=? ORDER BY is_default DESC,id DESC",
        (uid,)
    ).fetchall()

    return render_template(
        "checkout.html",
        products=products,
        total=total,
        addresses=saved_addresses,
        direct_order=direct_order
    )

@app.route("/order-success/<int:order_id>")
@login_required
def order_success(order_id):
    conn = db()
    order = conn.execute(
        "SELECT id, total, status FROM orders WHERE id=? AND user_id=?",
        (order_id, session["user"]["id"])
    ).fetchone()

    if not order:
        abort(404)

    return render_template("order_success.html", order=order)



@app.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        current = request.form.get("current_password", "")
        new = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")

        conn = db()
        user = conn.execute(
            "SELECT password FROM users WHERE id=?",
            (session["user"]["id"],)
        ).fetchone()

        if not user or not check_password_hash(user["password"], current):
            flash("Current password is incorrect.", "danger")
        elif len(new) < 8:
            flash("New password must be at least 8 characters.", "danger")
        elif new != confirm:
            flash("New passwords do not match.", "danger")
        elif check_password_hash(user["password"], new):
            flash("Choose a different password.", "warning")
        else:
            conn.execute(
                "UPDATE users SET password=? WHERE id=?",
                (generate_password_hash(new), session["user"]["id"])
            )
            conn.commit()
            flash("Password changed successfully.", "success")
            return redirect(url_for("change_password"))

    return render_template("change_password.html")


@app.route("/account")
@login_required
def account():
    uid = session["user"]["id"]
    conn = db()

    user = conn.execute(
        "SELECT id, name, email, phone FROM users WHERE id=?",
        (uid,)
    ).fetchone()

    if not user:
        session.clear()
        flash("Please sign in again.", "warning")
        return redirect(url_for("login"))

    orders_count = conn.execute(
        "SELECT COUNT(*) AS total FROM orders WHERE user_id=?",
        (uid,)
    ).fetchone()["total"]

    addresses_count = conn.execute(
        "SELECT COUNT(*) AS total FROM addresses WHERE user_id=?",
        (uid,)
    ).fetchone()["total"]

    wishlist_count = conn.execute(
        "SELECT COUNT(*) AS total FROM wishlist WHERE user_id=?",
        (uid,)
    ).fetchone()["total"]

    return render_template(
        "account.html",
        user=user,
        orders_count=orders_count,
        addresses_count=addresses_count,
        wishlist_count=wishlist_count
    )


@app.route("/wishlist/toggle/<int:product_id>", methods=["POST"])
@login_required
def wishlist_toggle(product_id):
    uid = session["user"]["id"]
    conn = db()

    product = conn.execute(
        "SELECT id FROM products WHERE id=?",
        (product_id,)
    ).fetchone()

    if not product:
        abort(404)

    existing = conn.execute(
        "SELECT id FROM wishlist WHERE user_id=? AND product_id=?",
        (uid, product_id)
    ).fetchone()

    if existing:
        conn.execute(
            "DELETE FROM wishlist WHERE user_id=? AND product_id=?",
            (uid, product_id)
        )
        flash("Removed from wishlist.", "success")
    else:
        conn.execute(
            "INSERT INTO wishlist (user_id, product_id) VALUES (?, ?)",
            (uid, product_id)
        )
        flash("Added to wishlist.", "success")

    conn.commit()
    return redirect(request.referrer or url_for("index"))


@app.route("/wishlist")
@login_required
def wishlist():
    uid = session["user"]["id"]
    products = db().execute(
        """SELECT p.* FROM wishlist w
           JOIN products p ON p.id = w.product_id
           WHERE w.user_id=?
           ORDER BY w.id DESC""",
        (uid,)
    ).fetchall()

    return render_template("wishlist.html", products=products)



def update_automatic_order_status(conn, order):
    """Calculate order status from its creation date."""
    if order["status"] in ("Delivered", "Cancelled"):
        return order["status"]

    created = order["created_at"]
    if isinstance(created, str):
        created = datetime.fromisoformat(created.replace("Z", "+00:00"))

    if created.tzinfo is not None:
        now = datetime.now(timezone.utc)
        created = created.astimezone(timezone.utc)
    else:
        now = datetime.now()

    days = max(0, (now - created).total_seconds() / 86400)

    if days >= 10:
        new_status = "Out for Delivery"
    elif days >= 6:
        new_status = "Shipped"
    elif days >= 3:
        new_status = "Packed"
    else:
        new_status = "Confirmed"

    if order["status"] != new_status:
        conn.execute(
            "UPDATE orders SET status=? WHERE id=?",
            (new_status, order["id"])
        )
        conn.commit()

    return new_status


@app.route("/orders")
@login_required
def my_orders():
    conn = db()
    rows = conn.execute(
        "SELECT * FROM orders WHERE user_id=? ORDER BY id DESC",
        (session["user"]["id"],)
    ).fetchall()

    orders = [dict(order) for order in rows]

    for order in orders:
        order["status"] = update_automatic_order_status(conn, order)
        created = order["created_at"]
        if isinstance(created, str):
            created = datetime.fromisoformat(created.replace("Z", "+00:00"))
        order["expected_delivery"] = created + timedelta(days=12)

    return render_template("orders.html", orders=orders)


@app.route("/order/<int:order_id>/cancel", methods=["POST"])
@login_required
def cancel_order(order_id):
    conn = db()

    reasons = (
        "Ordered by mistake",
        "Found a better price",
        "Delivery taking too long",
        "Want to change address",
        "Payment issue",
        "Other"
    )

    reason = request.form.get("cancel_reason", "").strip()
    note = request.form.get("cancel_note", "").strip()

    if reason not in reasons:
        flash("Please select a valid cancellation reason.", "danger")
        return redirect(url_for("my_orders"))

    if reason == "Other" and not note:
        flash("Please tell us your cancellation reason.", "danger")
        return redirect(url_for("my_orders"))

    if len(note) > 300:
        flash("Cancellation note is too long.", "danger")
        return redirect(url_for("my_orders"))

    allowed = ("Pending", "Processing", "Confirmed", "Packed")

    result = conn.execute(
        """UPDATE orders
           SET status='Cancelled', cancel_reason=?, cancel_note=?
           WHERE id=? AND user_id=? AND status IN (?,?,?,?)""",
        (reason, note if reason == "Other" else None,
         order_id, session["user"]["id"], *allowed)
    )

    if result.rowcount == 1:
        items = conn.execute(
            "SELECT product_id, quantity FROM order_items WHERE order_id=?",
            (order_id,)
        ).fetchall()

        for item in items:
            conn.execute(
                "UPDATE products SET stock=stock+? WHERE id=?",
                (item["quantity"], item["product_id"])
            )

        conn.commit()
        flash("Your order has been cancelled successfully.", "success")
    else:
        conn.rollback()
        flash("This order can no longer be cancelled.", "danger")

    return redirect(url_for("my_orders"))


@app.route("/order-qr/<int:order_id>")
@login_required
def order_qr(order_id):
    order = db().execute(
        "SELECT qr_token FROM orders WHERE id=? AND user_id=?",
        (order_id, session["user"]["id"])
    ).fetchone()

    if not order or not order["qr_token"]:
        abort(404)

    import qrcode
    from qrcode.image.svg import SvgPathImage

    qr = qrcode.make(
        order["qr_token"],
        image_factory=SvgPathImage,
        box_size=8,
        border=4
    )
    output = io.BytesIO()
    qr.save(output)

    return Response(output.getvalue(), mimetype="image/svg+xml")



@app.route("/admin/scan")
@admin_required
def admin_scan():
    return render_template("admin_scan.html")


@app.route("/admin/scan-delivery")
@admin_required
def admin_scan_delivery():
    return render_template("admin_delivery_scan.html")


@app.route("/admin/api/scan", methods=["POST"])
@admin_required
def admin_scan_order():
    data = request.get_json(silent=True) or {}
    token = str(data.get("token", "")).strip()
    order_id = str(data.get("order_id", "")).strip()

    if order_id:
        if not order_id.isdigit():
            return jsonify({"error": "Invalid Order ID."}), 400
        lookup_sql = """SELECT orders.id, orders.customer_name, orders.phone,
                               orders.address, orders.total, orders.status,
                               orders.created_at, users.email
                        FROM orders
                        JOIN users ON users.id=orders.user_id
                        WHERE orders.id=? AND orders.owner_admin_id=?"""
        lookup_value = int(order_id)
    elif token and len(token) <= 200:
        lookup_sql = """SELECT orders.id, orders.customer_name, orders.phone,
                               orders.address, orders.total, orders.status,
                               orders.created_at, users.email
                        FROM orders
                        JOIN users ON users.id=orders.user_id
                        WHERE orders.qr_token=? AND orders.owner_admin_id=?"""
        lookup_value = token
    else:
        return jsonify({"error": "Enter a valid Order ID or QR token."}), 400

    conn = db()
    found = conn.execute(lookup_sql, (lookup_value, session["user"]["id"])).fetchone()

    if not found:
        return jsonify({"error": "Order not found."}), 404

    order = dict(found)
    order["status"] = update_automatic_order_status(conn, order)

    items = conn.execute(
        """SELECT product_name, price, quantity
           FROM order_items WHERE order_id=?""",
        (order["id"],)
    ).fetchall()

    return jsonify({
        "order": order,
        "items": [dict(item) for item in items]
    })


@app.route("/delivery/api/scan", methods=["POST"])
@delivery_required
def delivery_scan_order():
    data = request.get_json(silent=True) or {}
    token = str(data.get("token", "")).strip()

    if not token or len(token) > 200:
        return jsonify({"error": "Valid customer Order QR is required."}), 400

    conn = db()
    found = conn.execute(
        """SELECT orders.id, orders.customer_name, orders.phone,
                  orders.address, orders.total, orders.status,
                  orders.created_at, users.email
           FROM delivery_assignments
           JOIN orders ON orders.id=delivery_assignments.order_id
           JOIN users ON users.id=orders.user_id
           JOIN users AS delivery_user ON delivery_user.id=delivery_assignments.delivery_user_id
           WHERE orders.qr_token=? AND delivery_assignments.delivery_user_id=?
           AND orders.owner_admin_id=delivery_user.admin_owner_id
           AND delivery_user.admin_owner_id IS NOT NULL""",
        (token, session["user"]["id"])
    ).fetchone()

    if not found:
        return jsonify({"error": "This parcel is not assigned to your account."}), 403

    order = dict(found)
    order["status"] = update_automatic_order_status(conn, order)
    items = conn.execute(
        "SELECT product_name,price,quantity FROM order_items WHERE order_id=?",
        (order["id"],)
    ).fetchall()

    return jsonify({"order": order, "items": [dict(item) for item in items]})


@app.route("/delivery/api/confirm", methods=["POST"])
@delivery_required
def delivery_confirm_order():
    data = request.get_json(silent=True) or {}
    token = str(data.get("token", "")).strip()

    if not token or len(token) > 200:
        return jsonify({"error": "Valid customer Order QR is required."}), 400

    conn = db()
    order = conn.execute(
        """SELECT orders.id, orders.status, orders.owner_admin_id
           FROM delivery_assignments
           JOIN orders ON orders.id=delivery_assignments.order_id
             JOIN users AS delivery_user ON delivery_user.id=delivery_assignments.delivery_user_id
           WHERE orders.qr_token=? AND delivery_assignments.delivery_user_id=?
           AND orders.owner_admin_id=delivery_user.admin_owner_id
           AND delivery_user.admin_owner_id IS NOT NULL""",
        (token, session["user"]["id"])
    ).fetchone()

    if not order:
        return jsonify({"error": "This parcel is not assigned to your account."}), 403

    if order["status"] == "Delivered":
        return jsonify({"error": "This order is already delivered."}), 400

    if order["status"] == "Cancelled":
        return jsonify({"error": "Cancelled order cannot be delivered."}), 400

    if order["status"] != "Out for Delivery":
        return jsonify({"error": "Order must be Out for Delivery first."}), 400

    result = conn.execute(
        """UPDATE orders SET status='Delivered', delivered_at=CURRENT_TIMESTAMP
           WHERE id=? AND status='Out for Delivery' AND owner_admin_id=?""",
        (order["id"], order["owner_admin_id"])
    )
    if result.rowcount != 1:
        conn.rollback()
        return jsonify({"error": "Order status changed. Please scan again."}), 409

    conn.commit()
    return jsonify({"success": True, "order_id": order["id"]})


@app.route("/admin/api/confirm-delivery", methods=["POST"])
@admin_required
def admin_confirm_delivery():
    data = request.get_json(silent=True) or {}
    token = str(data.get("token", "")).strip()

    if not token or len(token) > 200:
        return jsonify({"error": "Valid customer Order QR is required."}), 400

    conn = db()
    order = conn.execute(
        "SELECT id, status FROM orders WHERE qr_token=? AND owner_admin_id=?",
        (token, session["user"]["id"])
    ).fetchone()

    if not order:
        return jsonify({"error": "Order QR not found."}), 404

    if order["status"] == "Delivered":
        return jsonify({"error": "This order is already Delivered."}), 409

    if order["status"] == "Cancelled":
        return jsonify({"error": "Cancelled order cannot be delivered."}), 409

    if order["status"] != "Out for Delivery":
        return jsonify({
            "error": "Order must be Out for Delivery before confirmation."
        }), 409

    result = conn.execute(
        """UPDATE orders
           SET status='Delivered', delivered_at=CURRENT_TIMESTAMP
           WHERE id=? AND status='Out for Delivery' AND owner_admin_id=?""",
          (order["id"], session["user"]["id"])
    )
    conn.commit()

    if result.rowcount != 1:
        return jsonify({"error": "Delivery status changed. Please scan again."}), 409

    return jsonify({
        "success": True,
        "message": "Delivery confirmed successfully.",
        "order_id": order["id"],
        "status": "Delivered"
    })


@app.route("/admin/order/<int:oid>/print")
@admin_required
def admin_print_order(oid):
    conn = db()
    row = conn.execute(
        """SELECT orders.*, users.email
           FROM orders JOIN users ON users.id=orders.user_id
           WHERE orders.id=? AND orders.owner_admin_id=?""",
        (oid, session["user"]["id"])
    ).fetchone()

    if not row:
        abort(404)

    order = dict(row)
    items = conn.execute(
        """SELECT oi.*, p.image AS current_image, p.images AS current_images
           FROM order_items oi
           LEFT JOIN products p ON p.id=oi.product_id
           WHERE oi.order_id=? ORDER BY oi.id""",
        (oid,)
    ).fetchall()

    order_items = []
    for row in items:
        item = dict(row)
        try:
            photos = json.loads(item.get("current_images") or "[]")
        except (TypeError, ValueError):
            photos = []
        if not isinstance(photos, list):
            photos = []
        item["photo"] = next(
            (x for x in photos if isinstance(x, str) and x.strip()),
            item.get("current_image") or ""
        )
        order_items.append(item)

    return render_template(
        "packing_slip.html",
        order=order,
        items=order_items
    )


@app.route("/admin/order/<int:oid>/qr")
@admin_required
def admin_order_qr(oid):
    row = db().execute(
        "SELECT qr_token FROM orders WHERE id=? AND owner_admin_id=?",
        (oid, session["user"]["id"])
    ).fetchone()

    if not row or not row["qr_token"]:
        abort(404)

    import qrcode
    from qrcode.image.svg import SvgPathImage

    qr = qrcode.make(
        row["qr_token"],
        image_factory=SvgPathImage,
        box_size=8,
        border=4
    )
    output = io.BytesIO()
    qr.save(output)
    return Response(output.getvalue(), mimetype="image/svg+xml")


@app.route("/admin/delivery/create", methods=["POST"])
@admin_required
def admin_create_delivery():
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")

    if not name or not email or len(password) < 8:
        flash("Enter name, email and a password of at least 8 characters.", "danger")
        return redirect(url_for("admin"))

    conn = db()
    existing = conn.execute(
        "SELECT id FROM users WHERE email=?", (email,)
    ).fetchone()

    if existing:
        flash("This email is already registered.", "danger")
        return redirect(url_for("admin"))

    conn.execute(
        """INSERT INTO users(name,email,password,is_admin,is_delivery,admin_owner_id)
           VALUES(?,?,?,0,1,?)""",
        (name, email, generate_password_hash(password), session["user"]["id"])
    )
    conn.commit()
    flash("Delivery boy account created successfully.", "success")
    return redirect(url_for("admin"))


@app.route("/admin")
@admin_required
def admin():
    return redirect(url_for("admin_apps"))


@app.route("/delivery")
@delivery_required
def delivery_dashboard():
    conn = db()
    rows = conn.execute(
        """SELECT orders.*, users.name AS customer_name, users.email
           FROM delivery_assignments
           JOIN orders ON orders.id=delivery_assignments.order_id
             JOIN users AS delivery_user ON delivery_user.id=delivery_assignments.delivery_user_id
           JOIN users ON users.id=orders.user_id
           WHERE delivery_assignments.delivery_user_id=?
             AND orders.owner_admin_id=delivery_user.admin_owner_id
             AND delivery_user.admin_owner_id IS NOT NULL
           ORDER BY orders.id DESC""",
        (session["user"]["id"],)
    ).fetchall()

    orders = []
    for row in rows:
        order = dict(row)
        order["status"] = update_automatic_order_status(conn, order)
        order["items"] = conn.execute(
            "SELECT * FROM order_items WHERE order_id=? ORDER BY id",
            (order["id"],)
        ).fetchall()
        orders.append(order)

    return render_template("delivery_dashboard.html", orders=orders)


@app.route("/delivery/scan")
@delivery_required
def delivery_scan():
    return render_template("delivery_scan.html")


@app.route("/admin/order/<int:oid>/assign-delivery", methods=["POST"])
@admin_required
def admin_assign_delivery(oid):
    delivery_user_id = request.form.get("delivery_user_id", "").strip()

    try:
        delivery_user_id = int(delivery_user_id)
    except (TypeError, ValueError):
        flash("Please select a delivery boy.", "danger")
        return redirect(url_for("admin"))

    conn = db()
    delivery_user = conn.execute(
        "SELECT id FROM users WHERE id=? AND is_delivery=1 AND admin_owner_id=?",
        (delivery_user_id, session["user"]["id"])
    ).fetchone()
    order = conn.execute(
        "SELECT id,status FROM orders WHERE id=? AND owner_admin_id=?",
        (oid, session["user"]["id"])
    ).fetchone()

    if not delivery_user or not order:
        abort(404)

    if order["status"] in ("Delivered", "Cancelled"):
        flash("This order cannot be assigned.", "danger")
        return redirect(url_for("admin"))

    conn.execute(
        """INSERT INTO delivery_assignments
           (order_id,delivery_user_id,assigned_by)
           VALUES(?,?,?)
           ON CONFLICT(order_id) DO UPDATE SET
           delivery_user_id=excluded.delivery_user_id,
           assigned_by=excluded.assigned_by,
           assigned_at=CURRENT_TIMESTAMP""",
        (oid, delivery_user_id, session["user"]["id"])
    )
    conn.commit()
    flash("Delivery boy assigned successfully.", "success")
    return redirect(url_for("admin"))


@app.route("/admin/products/import", methods=["POST"])
@admin_required
def admin_import_products():
    uploaded = request.files.get("csv_file")
    if not uploaded or not uploaded.filename.lower().endswith(".csv"):
        flash("Please select a CSV file.", "danger")
        return redirect(url_for("admin"))

    raw = uploaded.stream.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        flash("CSV file must be smaller than 2 MB.", "danger")
        return redirect(url_for("admin"))

    conn = db()
    owner_id = session["user"]["id"]

    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
        headers = {str(h).strip().lower() for h in (reader.fieldnames or [])}

        if not {"name", "price"}.issubset(headers):
            flash("CSV needs name and price columns.", "danger")
            return redirect(url_for("admin"))

        imported = 0
        skipped = 0
        seen = set()

        for number, row in enumerate(reader, start=2):
            if number > 501:
                skipped += 1
                break

            row = {
                str(k).strip().lower(): (v or "").strip()
                for k, v in row.items() if k is not None
            }

            name = row.get("name", "")
            if not name or name.casefold() in seen:
                skipped += 1
                continue

            try:
                price = float(row.get("price", ""))
                stock = int(row.get("stock") or 10)
                if not math.isfinite(price) or price < 0 or stock < 0:
                    raise ValueError
            except (ValueError, TypeError):
                skipped += 1
                continue

            image = row.get("image_url") or row.get("image") or ""
            if image:
                parsed = urllib.parse.urlparse(image)
                if parsed.scheme not in ("http", "https") or not parsed.netloc:
                    skipped += 1
                    continue

            exists = conn.execute(
                "SELECT id FROM products WHERE owner_id=? AND LOWER(name)=LOWER(?)",
                (owner_id, name)
            ).fetchone()

            seen.add(name.casefold())
            if exists:
                skipped += 1
                continue

            conn.execute(
                """INSERT INTO products
                (name,description,price,category,image,images,stock,featured,owner_id)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    name, row.get("description", ""), price,
                    row.get("category") or "General", image,
                    json.dumps([image] if image else []), stock,
                    1 if row.get("featured", "").lower() in ("1", "yes", "true") else 0,
                    owner_id
                )
            )
            imported += 1

        conn.commit()
        flash(f"Imported {imported} products. Skipped {skipped} rows.", "success")

    except Exception:
        conn.rollback()
        app.logger.exception("CSV product import failed")
        flash("CSV import failed. Please check your file.", "danger")

    return redirect(url_for("admin"))


@app.route("/admin/products/import-zip", methods=["POST"])
@admin_required
def admin_import_products_zip():
    uploaded = request.files.get("zip_file")
    if not uploaded or not uploaded.filename.lower().endswith(".zip"):
        flash("Please select a ZIP file.", "danger")
        return redirect(url_for("admin"))

    raw = uploaded.stream.read(40 * 1024 * 1024 + 1)
    if len(raw) > 40 * 1024 * 1024:
        flash("ZIP file must be 40 MB or smaller.", "danger")
        return redirect(url_for("admin"))

    if not os.environ.get("CLOUDINARY_URL"):
        flash("Cloudinary storage is not configured.", "danger")
        return redirect(url_for("admin"))

    conn = db()
    owner_id = session["user"]["id"]

    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
        if len(archive.infolist()) > 5000:
            raise ValueError("ZIP contains too many files (maximum 5000).")
        members = {}
        total_size = 0

        for info in archive.infolist():
            name = info.filename
            if "\\" in name or name.startswith("/"):
                raise ValueError("Unsafe ZIP path.")

            normalized = posixpath.normpath(name)
            if normalized.startswith("../") or normalized == "..":
                raise ValueError("Unsafe ZIP path.")

            if normalized.casefold() != "products.csv" and not normalized.casefold().startswith("images/"):
                raise ValueError("ZIP may contain only products.csv and images/ files.")

            if info.flag_bits & 1:
                raise ValueError("Encrypted ZIP files are not supported.")

            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise ValueError("ZIP symbolic links are not allowed.")

            if info.is_dir():
                continue

            key = normalized.casefold()
            if key in members:
                raise ValueError("Duplicate filenames in ZIP.")

            total_size += info.file_size
            if total_size > 120 * 1024 * 1024:
                raise ValueError("ZIP expanded size exceeds 120 MB.")

            members[key] = info

        csv_info = members.get("products.csv")
        if not csv_info or csv_info.file_size > 2 * 1024 * 1024:
            raise ValueError("ZIP needs a root products.csv under 2 MB.")

        csv_raw = archive.read(csv_info)
        reader = csv.DictReader(io.StringIO(csv_raw.decode("utf-8-sig")))
        headers = {str(h).strip().lower() for h in (reader.fieldnames or [])}

        if not {"name", "price", "image_folder"}.issubset(headers):
            raise ValueError("CSV needs name, price and image_folder columns.")

        rows = list(reader)
        if len(rows) > 500:
            raise ValueError("Maximum 500 products per ZIP.")

        imported = 0
        skipped = 0
        seen = set()
        allowed = (".jpg", ".jpeg", ".png", ".webp", ".gif")

        for original_row in rows:
            row = {
                str(k).strip().lower(): (v or "").strip()
                for k, v in original_row.items() if k is not None
            }
            name = row.get("name", "")
            folder = row.get("image_folder", "")

            if (not name or name.casefold() in seen or
                (folder and (
                    folder in (".", "..") or "/" in folder or
                    "\\" in folder or
                    not all(c.isalnum() or c in "_- " for c in folder)
                ))):
                skipped += 1
                continue

            try:
                price = float(row.get("price", ""))
                stock = int(row.get("stock") or 10)
                if not math.isfinite(price) or price < 0 or stock < 0:
                    raise ValueError
            except (ValueError, TypeError):
                skipped += 1
                continue

            exists = conn.execute(
                "SELECT id FROM products WHERE owner_id=? AND LOWER(name)=LOWER(?)",
                (owner_id, name)
            ).fetchone()
            seen.add(name.casefold())

            if exists:
                skipped += 1
                continue

            photo_infos = []
            if folder:
                prefix = ("images/" + folder + "/").casefold()
                photo_infos = [
                    info for key, info in members.items()
                    if key.startswith(prefix)
                    and "/" not in key[len(prefix):]
                    and key.endswith(allowed)
                ]

            if len(photo_infos) > 7:
                skipped += 1
                continue

            photo_urls = []
            try:
                for info in sorted(photo_infos, key=lambda x: x.filename.casefold()):
                    if info.file_size > 8 * 1024 * 1024:
                        raise ValueError("Photo exceeds 8 MB.")

                    data = archive.read(info)
                    ext = posixpath.splitext(info.filename.lower())[1]
                    valid = (
                        (ext in (".jpg", ".jpeg") and data.startswith(b"\xff\xd8\xff")) or
                        (ext == ".png" and data.startswith(b"\x89PNG\r\n\x1a\n")) or
                        (ext == ".gif" and data.startswith((b"GIF87a", b"GIF89a"))) or
                        (ext == ".webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP")
                    )
                    if not valid:
                        raise ValueError("Invalid image file.")

                    result = cloudinary.uploader.upload(
                        io.BytesIO(data),
                        folder="nrp-store/products",
                        resource_type="image"
                    )
                    photo_urls.append(result["secure_url"])

            except Exception:
                app.logger.exception("ZIP photo upload failed")
                skipped += 1
                continue

            main_image = photo_urls[0] if photo_urls else ""
            conn.execute(
                """INSERT INTO products
                (name,description,price,category,image,images,stock,featured,owner_id)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    name, row.get("description", ""), price,
                    row.get("category") or "General", main_image,
                    json.dumps(photo_urls), stock,
                    1 if row.get("featured", "").lower() in ("1", "yes", "true") else 0,
                    owner_id
                )
            )
            imported += 1

        conn.commit()
        flash(f"ZIP import complete: {imported} imported, {skipped} skipped.", "success")

    except Exception:
        conn.rollback()
        app.logger.exception("ZIP product import failed")
        flash("ZIP import failed. Check ZIP structure and CSV columns.", "danger")

    return redirect(url_for("admin"))


@app.route("/admin/product", methods=["POST"])
@admin_required
def admin_add_product():
    name = request.form.get("name", "").strip()
    try:
        price = float(request.form.get("price", 0))
        stock = int(request.form.get("stock", 0))
    except ValueError:
        flash("Price and stock must be numbers.", "danger")
        return redirect(url_for("admin"))

    if not name or price < 0 or stock < 0:
        flash("Please enter valid product details.", "danger")
        return redirect(url_for("admin"))

    try:
        photos = upload_product_images(request.files.getlist("images"))
        main_image = photos[0] if photos else request.form.get("image", "")
        db().execute(
            """INSERT INTO products
               (name,description,price,category,image,images,stock,featured,owner_id)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (name, request.form.get("description", ""), price,
             request.form.get("category", "General"), main_image,
             json.dumps(photos), stock,
             1 if request.form.get("featured") else 0,
             session["user"]["id"])
        )
        db().commit()
        flash("Product added successfully.", "success")
    except Exception as e:
        db().rollback()
        app.logger.exception("Product photo upload failed")
        flash("Product could not be added. Check photo storage settings and try again.", "danger")

    return redirect(url_for("admin"))

@app.route("/admin/product/<int:pid>/edit", methods=["GET", "POST"])
@admin_required
def admin_edit_product(pid):
    product = db().execute(
        "SELECT * FROM products WHERE id=? AND owner_id=?",
        (pid, session["user"]["id"])
    ).fetchone()

    if product is None:
        abort(404)

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        try:
            price = float(request.form.get("price", 0))
            stock = int(request.form.get("stock", 0))
        except ValueError:
            flash("Price and stock must be numbers.", "danger")
            return render_template("edit_product.html", product=product)

        if not name or price < 0 or stock < 0:
            flash("Please enter valid product details.", "danger")
            return render_template("edit_product.html", product=product)

        try:
            photos = upload_product_images(request.files.getlist("images"))

            if photos:
                gallery_images = photos
                main_image = photos[0]
            else:
                try:
                    gallery_images = json.loads(product["images"] or "[]")
                except (TypeError, ValueError):
                    gallery_images = []
                if not gallery_images and product["image"]:
                    gallery_images = [product["image"]]
                main_image = product["image"]

            db().execute(
                """UPDATE products SET name=?, description=?, price=?, category=?,
                   image=?, images=?, stock=?, featured=?
                   WHERE id=? AND owner_id=?""",
                (name, request.form.get("description", ""), price,
                 request.form.get("category", "General"), main_image,
                 json.dumps(gallery_images), stock,
                 1 if request.form.get("featured") else 0,
                 pid, session["user"]["id"])
            )
            db().commit()
            flash("Your product has been updated.", "success")
            return redirect(url_for("admin"))

        except Exception:
            db().rollback()
            app.logger.exception("Product update/photo upload failed")
            flash("Product could not be updated. Check photo storage settings.", "danger")

    return render_template("edit_product.html", product=product)

@app.route("/admin/product/<int:pid>/delete", methods=["POST"])
@admin_required
def admin_delete_product(pid):
    result = db().execute(
        "DELETE FROM products WHERE id=? AND owner_id=?",
        (pid, session["user"]["id"])
    )
    if result.rowcount == 0:
        abort(404)
    db().commit()
    flash("Your product has been deleted.", "success")
    return redirect(url_for("admin"))

@app.route("/admin/order/<int:oid>", methods=["POST"])
@admin_required
def admin_order_status(oid):
    status = request.form.get("status", "Pending")
    allowed_statuses = (
        "Pending", "Processing", "Confirmed", "Packed",
        "Shipped", "Out for Delivery", "Delivered", "Cancelled"
    )

    if status not in allowed_statuses:
        abort(400)

    conn = db()
    result = conn.execute(
        "UPDATE orders SET status=? WHERE id=? AND owner_admin_id=?",
        (status, oid, session["user"]["id"])
    )
    conn.commit()

    flash("Order status updated.", "success")
    return redirect(request.referrer or url_for("admin"))


@app.route("/apps")
def apps_home():
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    sql = "SELECT * FROM apps WHERE 1=1"
    params = []

    if q:
        sql += " AND (name LIKE ? OR description LIKE ?)"
        params.extend([f"%{q}%", f"%{q}%"])

    if category:
        sql += " AND category=?"
        params.append(category)

    sql += " ORDER BY featured DESC, id DESC"
    apps_list = db().execute(sql, params).fetchall()
    categories = db().execute(
        "SELECT DISTINCT category FROM apps ORDER BY category"
    ).fetchall()

    return render_template("apps.html", apps=apps_list,
                           categories=categories, q=q, category=category)


@app.route("/apps/<int:app_id>")
def app_details(app_id):
    app_item = db().execute(
        "SELECT * FROM apps WHERE id=?", (app_id,)
    ).fetchone()
    if not app_item:
        abort(404)
    return render_template("app_details.html", app_item=app_item)


@app.route("/admin/apps")
@admin_required
def admin_apps():
    apps_list = db().execute(
        "SELECT * FROM apps ORDER BY id DESC"
    ).fetchall()
    return render_template("admin_apps.html", apps=apps_list)



@app.route("/admin/apps/add", methods=["GET", "POST"])
@admin_required
def admin_add_app():
    if request.method == "POST":
        verify_termux_csrf()
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "Tools").strip()
        version = request.form.get("version", "1.0").strip()
        package_name = request.form.get("package_name", "").strip()
        icon_url = request.form.get("icon_url", "").strip()
        icon_file = request.files.get("icon_file")
        download_url = request.form.get("download_url", "").strip()
        apk = request.files.get("apk_file")

        saved_path = None
        file_size = ""

        if not name:
            flash("App name is required.", "warning")
            return redirect(url_for("admin_add_app"))

        if apk and apk.filename:
            if not apk.filename.lower().endswith(".apk"):
                flash("Please upload an APK file only.", "warning")
                return redirect(url_for("admin_add_app"))

            folder = os.path.join(app.instance_path, "app_uploads")
            os.makedirs(folder, exist_ok=True)

            filename = secrets.token_hex(20) + ".apk"
            saved_path = os.path.join(folder, filename)
            apk.save(saved_path)

            size = os.path.getsize(saved_path)

            if size == 0 or size > 200 * 1024 * 1024:
                os.remove(saved_path)
                flash("APK must be between 1 byte and 200 MB.", "warning")
                return redirect(url_for("admin_add_app"))

            try:
                with zipfile.ZipFile(saved_path, "r") as archive:
                    if "AndroidManifest.xml" not in archive.namelist():
                        raise ValueError("AndroidManifest.xml missing")
            except (zipfile.BadZipFile, ValueError):
                os.remove(saved_path)
                flash("Invalid APK file. Please select a valid Android APK.", "warning")
                return redirect(url_for("admin_add_app"))

            download_url = "local_apk:" + filename
            file_size = f"{size / (1024 * 1024):.2f} MB"

        elif download_url and not download_url.startswith("https://"):
            flash("Download URL must start with https://", "warning")
            return redirect(url_for("admin_add_app"))

        if icon_file and icon_file.filename:
            try:
                icon_url = upload_app_icon(icon_file)
            except ValueError as error:
                if saved_path and os.path.exists(saved_path):
                    os.remove(saved_path)
                flash(str(error), "warning")
                return redirect(url_for("admin_add_app"))
            except Exception:
                if saved_path and os.path.exists(saved_path):
                    os.remove(saved_path)
                app.logger.exception("App logo upload failed")
                flash("Logo upload failed. Please try again.", "warning")
                return redirect(url_for("admin_add_app"))

        try:
            conn = db()
            conn.execute(
                """INSERT INTO apps
                (name, description, category, version, package_name,
                 icon_url, download_url, file_size, owner_admin_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (name, description, category, version, package_name,
                 icon_url, download_url, file_size,
                 session["user"]["id"])
            )
            conn.commit()
        except Exception:
            for cleanup_path in (saved_path,):
                if cleanup_path and os.path.exists(cleanup_path):
                    os.remove(cleanup_path)
            app.logger.exception("App upload failed")
            flash("App could not be saved. Please try again.", "warning")
            return redirect(url_for("admin_add_app"))

        flash("App added successfully.", "success")
        return redirect(url_for("admin_apps"))

    return render_template("admin_add_app.html", csrf_token=get_termux_csrf_token())




@app.route("/admin/apps/<int:app_id>/edit", methods=["GET", "POST"])
@admin_required
def admin_edit_app(app_id):
    item = db().execute(
        "SELECT * FROM apps WHERE id=?",
        (app_id,)
    ).fetchone()

    if item is None:
        abort(404)

    if request.method == "POST":
        verify_termux_csrf()
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "Tools").strip()
        version = request.form.get("version", "1.0").strip()
        package_name = request.form.get("package_name", "").strip()
        icon_url = item["icon_url"] or ""
        download_url = item["download_url"] or ""
        file_size = item["file_size"] or ""

        apk = request.files.get("apk_file")
        icon_file = request.files.get("icon_file")
        new_files = []

        if not name:
            flash("App name is required.", "warning")
            return render_template("admin_edit_app.html", app_item=item, csrf_token=get_termux_csrf_token())

        try:
            new_download_url = request.form.get("download_url", "").strip()

            if new_download_url:
                if not new_download_url.startswith("https://"):
                    raise ValueError("Download URL must start with https://")
                download_url = new_download_url
                file_size = ""

            if apk and apk.filename:
                if not apk.filename.lower().endswith(".apk"):
                    raise ValueError("Please upload an APK file only.")

                folder = os.path.join(app.instance_path, "app_uploads")
                os.makedirs(folder, exist_ok=True)
                filename = secrets.token_hex(20) + ".apk"
                saved_path = os.path.join(folder, filename)
                apk.save(saved_path)
                new_files.append(saved_path)

                size = os.path.getsize(saved_path)
                if size == 0 or size > 200 * 1024 * 1024:
                    raise ValueError("APK must be between 1 byte and 200 MB.")

                try:
                    with zipfile.ZipFile(saved_path, "r") as archive:
                        if "AndroidManifest.xml" not in archive.namelist():
                            raise ValueError("Invalid APK file.")
                except zipfile.BadZipFile:
                    raise ValueError("Invalid APK file.")

                download_url = "local_apk:" + filename
                file_size = f"{size / (1024 * 1024):.2f} MB"

            if icon_file and icon_file.filename:
                icon_url = upload_app_icon(icon_file)
            else:
                new_icon_url = request.form.get("icon_url", "").strip()
                if new_icon_url:
                    if not new_icon_url.startswith("https://"):
                        raise ValueError("Icon URL must start with https://")
                    icon_url = new_icon_url

            db().execute(
                """UPDATE apps
                   SET name=?, description=?, category=?, version=?,
                       package_name=?, icon_url=?, download_url=?, file_size=?
                   WHERE id=?""",
                (name, description, category, version, package_name,
                 icon_url, download_url, file_size, app_id)
            )
            db().commit()

            flash("App updated successfully.", "success")
            return redirect(url_for("admin_apps"))

        except ValueError as error:
            db().rollback()
            for path in new_files:
                if os.path.exists(path):
                    os.remove(path)
            flash(str(error), "warning")
        except Exception:
            db().rollback()
            for path in new_files:
                if os.path.exists(path):
                    os.remove(path)
            app.logger.exception("App update failed")
            flash("App could not be updated. Please try again.", "warning")

        item = db().execute(
            "SELECT * FROM apps WHERE id=?",
            (app_id,)
        ).fetchone()

    return render_template("admin_edit_app.html", app_item=item, csrf_token=get_termux_csrf_token())




def get_termux_csrf_token():
    token = session.get("termux_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["termux_csrf_token"] = token
    return token


def verify_termux_csrf():
    submitted = request.form.get("csrf_token", "")
    expected = session.get("termux_csrf_token", "")
    if not expected or not submitted or not hmac.compare_digest(expected, submitted):
        abort(400)


@app.route("/admin/termux-tools")
@admin_required
def admin_termux_tools():
    tools = db().execute(
        "SELECT * FROM termux_tools ORDER BY id DESC"
    ).fetchall()
    return render_template("admin_termux_tools.html", tools=tools, csrf_token=get_termux_csrf_token())


@app.route("/admin/termux-tools/add", methods=["GET", "POST"])
@admin_required
def admin_add_termux_tool():
    if request.method == "POST":
        verify_termux_csrf()
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "General").strip()
        command = request.form.get("command", "").strip()

        try:
            price = float(request.form.get("price", "0"))
        except ValueError:
            price = -1

        if not name or not command or price < 0:
            flash("Enter valid tool details and price.", "warning")
            return redirect(url_for("admin_add_termux_tool"))

        document_link = request.form.get("document_link", "").strip()
        parsed_link = urllib.parse.urlparse(document_link)

        if document_link and (
            parsed_link.scheme != "https"
            or not parsed_link.netloc
            or parsed_link.username
            or parsed_link.password
        ):
            flash("Please enter a valid HTTPS PDF link.", "warning")
            return redirect(url_for("admin_add_termux_tool"))

        try:
            uploaded = request.files.get("document_file")
            document_url = (
                upload_termux_document(uploaded)
                if uploaded and uploaded.filename
                else document_link
            ) or ""
        except (ValueError, RuntimeError) as e:
            flash(str(e), "warning")
            return redirect(url_for("admin_add_termux_tool"))
        except Exception:
            flash("PDF upload failed. Please try again.", "warning")
            return redirect(url_for("admin_add_termux_tool"))

        db().execute(
            """INSERT INTO termux_tools
               (name, description, category, price, command, document_url)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (name, description, category, price, command, document_url)
        )
        db().commit()
        flash("Termux tool added.", "success")
        return redirect(url_for("admin_termux_tools"))

    return render_template("admin_termux_tool_form.html", item=None, csrf_token=get_termux_csrf_token())


@app.route("/admin/termux-tools/<int:tool_id>/edit", methods=["GET", "POST"])
@admin_required
def admin_edit_termux_tool(tool_id):
    conn = db()
    item = conn.execute(
        "SELECT * FROM termux_tools WHERE id=?", (tool_id,)
    ).fetchone()

    if item is None:
        abort(404)

    if request.method == "POST":
        verify_termux_csrf()
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "General").strip()
        command = request.form.get("command", "").strip()

        try:
            price = float(request.form.get("price", "0"))
        except ValueError:
            price = -1

        if not name or not command or price < 0:
            flash("Enter valid tool details and price.", "warning")
            return redirect(url_for("admin_edit_termux_tool", tool_id=tool_id))

        document_link = request.form.get("document_link", "").strip()
        parsed_link = urllib.parse.urlparse(document_link)

        if document_link and (
            parsed_link.scheme != "https"
            or not parsed_link.netloc
            or parsed_link.username
            or parsed_link.password
        ):
            flash("Please enter a valid HTTPS PDF link.", "warning")
            return redirect(url_for("admin_edit_termux_tool", tool_id=tool_id))

        document_url = document_link or (item["document_url"] or "")
        uploaded_document = request.files.get("document_file")

        if uploaded_document and uploaded_document.filename:
            try:
                document_url = upload_termux_document(uploaded_document) or ""
            except (ValueError, RuntimeError) as e:
                flash(str(e), "warning")
                return redirect(url_for("admin_edit_termux_tool", tool_id=tool_id))
            except Exception:
                flash("PDF upload failed. Please try again.", "warning")
                return redirect(url_for("admin_edit_termux_tool", tool_id=tool_id))

        active = 1 if request.form.get("is_active") == "1" else 0
        conn.execute(
            """UPDATE termux_tools
               SET name=?, description=?, category=?, price=?,
                   command=?, is_active=?, document_url=?
               WHERE id=?""",
            (name, description, category, price, command, active, document_url, tool_id)
        )
        conn.commit()
        flash("Termux tool updated.", "success")
        return redirect(url_for("admin_termux_tools"))

    return render_template("admin_termux_tool_form.html", item=item, csrf_token=get_termux_csrf_token())


@app.route("/admin/termux-tools/<int:tool_id>/delete", methods=["POST"])
@admin_required
def admin_delete_termux_tool(tool_id):
    verify_termux_csrf()
    conn = db()
    conn.execute(
        "DELETE FROM termux_payments WHERE tool_id=?", (tool_id,)
    )
    conn.execute(
        "DELETE FROM termux_guest_payments WHERE tool_id=?", (tool_id,)
    )
    conn.execute(
        "DELETE FROM termux_tools WHERE id=?", (tool_id,)
    )
    conn.commit()
    flash("Termux tool deleted.", "success")
    return redirect(url_for("admin_termux_tools"))





@app.route("/admin/nrp-ai", methods=["GET", "POST"])
@admin_required
def admin_nrp_ai():
    conn = db()

    if request.method == "POST":
        verify_termux_csrf()

        title = request.form.get("title", "").strip()
        content = request.form.get("content", "").strip()
        language = request.form.get("language", "English").strip()
        category = request.form.get("category", "General").strip()

        if not title or not content:
            flash("Title and content are required.", "warning")
        elif language not in ("Hindi", "Assamese", "English"):
            flash("Invalid language.", "warning")
        elif len(title) > 200 or len(content) > 100000:
            flash("Content is too long.", "warning")
        elif len(category) > 100:
            flash("Category is too long.", "warning")
        else:
            admin_id = session.get("user", {}).get("id")

            if app.config["DATABASE_URL"]:
                cursor = conn.execute(
                    """INSERT INTO nrp_ai_documents
                    (title, source_type, language, category, owner_admin_id)
                    VALUES (?, 'text', ?, ?, ?) RETURNING id""",
                    (title, language, category, admin_id)
                )
                document_id = cursor.fetchone()["id"]
            else:
                cursor = conn.execute(
                    """INSERT INTO nrp_ai_documents
                    (title, source_type, language, category, owner_admin_id)
                    VALUES (?, 'text', ?, ?, ?)""",
                    (title, language, category, admin_id)
                )
                document_id = cursor.lastrowid

            conn.execute(
                """INSERT INTO nrp_ai_knowledge
                (document_id, title, content, language, category)
                VALUES (?, ?, ?, ?, ?)""",
                (document_id, title, content, language, category)
            )
            conn.commit()
            flash("Knowledge saved successfully.", "success")
            return redirect(url_for("admin_nrp_ai"))

    items = conn.execute(
        """SELECT d.id, d.title, d.source_type, d.language,
        d.category, d.created_at, d.file_url, k.content
        FROM nrp_ai_documents d
        LEFT JOIN nrp_ai_knowledge k ON k.document_id = d.id
        WHERE d.source_type IN ('text', 'pdf')
        ORDER BY d.id DESC"""
    ).fetchall()

    return render_template(
        "admin_nrp_ai.html",
        items=items,
        csrf_token=get_termux_csrf_token()
    )



@app.route("/admin/nrp-ai/upload-pdf", methods=["POST"])
@admin_required
def admin_nrp_ai_upload_pdf():
    verify_termux_csrf()

    title = request.form.get("title", "").strip()
    language = request.form.get("language", "English").strip()
    category = request.form.get("category", "General").strip()
    uploaded = request.files.get("pdf_file")

    if not title or len(title) > 200 or len(category) > 100:
        flash("Please enter a valid book title and category.", "warning")
        return redirect(url_for("admin_nrp_ai"))

    if language not in ("Hindi", "Assamese", "English"):
        flash("Invalid language.", "warning")
        return redirect(url_for("admin_nrp_ai"))

    try:
        file_url, chunks = process_nrp_ai_pdf(uploaded)
        conn = db()
        admin_id = session.get("user", {}).get("id")

        if app.config["DATABASE_URL"]:
            cursor = conn.execute(
                """INSERT INTO nrp_ai_documents
                (title, source_type, file_url, language, category, owner_admin_id)
                VALUES (?, 'pdf', ?, ?, ?, ?) RETURNING id""",
                (title, file_url, language, category, admin_id)
            )
            document_id = cursor.fetchone()["id"]
        else:
            cursor = conn.execute(
                """INSERT INTO nrp_ai_documents
                (title, source_type, file_url, language, category, owner_admin_id)
                VALUES (?, 'pdf', ?, ?, ?, ?)""",
                (title, file_url, language, category, admin_id)
            )
            document_id = cursor.lastrowid

        conn.executemany(
            """INSERT INTO nrp_ai_knowledge
            (document_id, title, content, language, category)
            VALUES (?, ?, ?, ?, ?)""",
            [
                (document_id, f"{title} — {page_title}", content, language, category)
                for page_title, content in chunks
            ]
        )
        conn.commit()
        flash(f"Book uploaded and processed: {len(chunks)} sections.", "success")

    except (ValueError, RuntimeError) as exc:
        flash(str(exc), "warning")
    except Exception:
        import traceback
        traceback.print_exc()
        try:
            conn.rollback()
        except Exception:
            pass
        flash("Book processing failed. Please check the server logs.", "danger")

    return redirect(url_for("admin_nrp_ai"))


@app.route("/admin/nrp-ai/<int:document_id>/delete", methods=["POST"])
@admin_required
def admin_nrp_ai_delete(document_id):
    verify_termux_csrf()
    conn = db()
    conn.execute(
        "DELETE FROM nrp_ai_documents WHERE id=?",
        (document_id,)
    )
    conn.commit()
    flash("Knowledge deleted.", "success")
    return redirect(url_for("admin_nrp_ai"))




def nrp_ai_general_answer(question, language="Hindi"):
    """Generate a general answer using the Gemini API."""
    provider = os.environ.get("NRP_AI_PROVIDER", "").strip().lower()
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()

    if provider != "gemini" or not api_key:
        return None

    model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    prompt = (
        f"Answer the user's question in {language}. "
        "Be helpful, accurate, clear, and conversational. "
        "If the user asks for code, explain it clearly. "
        "Do not claim facts you are unsure about.\n\n"
        "NRP AI is an independent AI assistant project created and developed by Akibul Hussain. Its brand name is NRP Technologies. If asked who created, founded, or developed NRP AI, clearly answer: Akibul Hussain. Do not claim NRP AI was created by OpenAI or any other organization.\n\n"
        f"User question: {question}"
    )

    try:
        response = requests.post(
            url,
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json"
            },
            json={
                "contents": [
                    {"parts": [{"text": prompt}]}
                ],
                "generationConfig": {
                    "temperature": 0.7,
                    "maxOutputTokens": 2048
                }
            },
            timeout=45
        )
        response.raise_for_status()
        data = response.json()

        parts = data.get("candidates", [{}])[0].get(
            "content", {}
        ).get("parts", [])

        answer = "\n".join(
            part.get("text", "") for part in parts
            if part.get("text")
        ).strip()

        return answer or None

    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        try:
            detail = exc.response.json().get("error", {}).get("message", "No error details")
        except (ValueError, AttributeError):
            detail = "Could not read API error response"
        print(f"NRP AI Gemini HTTP error: status={status}, detail={detail}", flush=True)
        return None
    except requests.RequestException as exc:
        print(f"NRP AI Gemini request error: {type(exc).__name__}", flush=True)
        return None
    except (ValueError, KeyError, IndexError) as exc:
        print(f"NRP AI Gemini response error: {type(exc).__name__}", flush=True)
        return None


def nrp_ai_is_greeting(question):
    import re

    normalized = re.sub(r"[^a-z\s]", "", question.lower()).strip()
    greetings = {
        "hi", "hello", "hey", "hlw", "hii", "hiii",
        "good morning", "good afternoon", "good evening",
        "how are you", "whats up"
    }
    return normalized in greetings


def nrp_ai_find_knowledge(question, limit=5):
    import re

    stopwords = {
        "what", "is", "the", "a", "an", "your", "my",
        "how", "why", "when", "where", "who", "are",
        "was", "do", "does", "can", "please", "tell",
        "me", "about", "explain", "kya", "hai", "ka",
        "ki", "ke", "ko", "mein", "aur", "mujhe",
        "batao", "karo", "in", "on", "to", "for",
        "use", "using", "and", "of", "invented",
        "basic", "beginner", "please"
    }

    words = []
    for word in re.findall(r"\w+", question.lower()):
        if word not in stopwords and len(word) > 1 and word not in words:
            words.append(word)

    if not words:
        return []

    conditions = " OR ".join(
        ["(LOWER(k.title) LIKE ? OR LOWER(k.content) LIKE ?)"] * len(words)
    )

    params = []
    for word in words:
        params.extend(["%" + word + "%", "%" + word + "%"])
    params.append(200)

    rows = db().execute(
        """SELECT k.id AS knowledge_id, k.title, k.content,
                  k.language, k.category
           FROM nrp_ai_knowledge k
           JOIN nrp_ai_documents d ON d.id = k.document_id
           WHERE d.source_type IN ('text', 'pdf')
           AND (""" + conditions + """)
           ORDER BY k.id DESC
           LIMIT ?""",
        tuple(params)
    ).fetchall()

    scored = []

    for item in rows:
        title = str(item["title"] or "").lower()
        content = str(item["content"] or "").lower()

        title_matches = sum(1 for word in words if word in title)
        content_matches = sum(1 for word in words if word in content)

        total_matches = title_matches + content_matches
        coverage = total_matches / len(words)

        score = (
            title_matches * 12
            + content_matches * 3
            + coverage * 10
        )

        if total_matches == 0:
            continue

        if len(words) >= 2 and coverage < 0.5:
            continue

        if score < 5:
            continue

        scored.append((score, item))

    scored.sort(key=lambda x: x[0], reverse=True)

    return [
        item for score, item in scored[:max(1, min(int(limit), 20))]
    ]

def nrp_ai_detect_language(question):
    import re

    if re.search(r"[\u0980-\u09FF]", question):
        return "Assamese"

    if re.search(r"[\u0900-\u097F]", question):
        return "Hindi"

    hindi_words = {
        "kya", "hai", "kaise", "kyun", "kyu", "batao",
        "samjhao", "samjha", "mujhe", "mera", "meri",
        "ka", "ki", "ke", "mein", "aur", "kahan",
        "kab", "kitna", "hota", "hoti", "hain"
    }

    words = set(re.findall(r"[a-z]+", question.lower()))
    if words & hindi_words:
        return "Hindi"

    return "English"


def nrp_ai_detect_answer_mode(question):
    import re

    q = question.lower()

    detailed_terms = (
        "explain", "describe", "elaborate", "in detail",
        "why", "how", "kaise", "kyun", "kyu",
        "samjhao", "bujhai", "বুজাই", "ব্যাখ্যা",
        "বিস্তাৰিত", "কেনেকৈ", "কিয়"
    )

    if any(term in q for term in detailed_terms):
        return "detailed"

    return "short"


def nrp_ai_build_preview(results, max_words=130, question="", mode="auto"):
    import re

    q = question.lower()

    question_type = "general"

    if any(x in q for x in ("what is", "define", "kya hai", "meaning of")):
        question_type = "definition"
    elif any(x in q for x in ("how", "kaise", "steps", "install")):
        question_type = "howto"
    elif any(x in q for x in ("commands", "command", "cmd")):
        question_type = "commands"


    mode_limits = {
        "short": 45,
        "auto": 130,
        "detailed": 260
    }
    max_words = mode_limits.get(mode, 130)

    fact_patterns = {
        "inventor": ("invented", "inventor", "who created", "kisne banaya"),
        "founder": ("founded", "founder", "who started"),
        "creator": ("creator", "who made", "kisne banaya"),
        "date": ("when was", "which year", "what year", "kab bana")
    }

    requested_fact = None
    for fact, phrases in fact_patterns.items():
        if any(phrase in q for phrase in phrases):
            requested_fact = fact
            break

    if requested_fact:
        evidence_terms = {
            "inventor": ("invented by", "created by", "inventor"),
            "founder": ("founded by", "founder"),
            "creator": ("created by", "creator"),
            "date": ("released in", "created in", "founded in")
        }

        terms = evidence_terms[requested_fact]
        evidence = []

        for item in results:
            content = " ".join(str(item["content"] or "").split())
            sentences = re.split(r"(?<=[.!?।])\s+", content)

            for sentence in sentences:
                lower = sentence.lower()
                if any(term in lower for term in terms):
                    evidence.append((sentence.strip(), str(item["title"])))

        if not evidence:
            return {
                "answer": "The uploaded PDFs do not contain enough information to answer this specific question. I won't guess.",
                "sources": []
            }

        answer = " ".join(sentence for sentence, title in evidence)
        return {
            "answer": " ".join(answer.split()[:max_words]),
            "sources": list(dict.fromkeys(title for sentence, title in evidence))
        }

    stopwords = {
        "what", "is", "the", "a", "an", "your", "my",
        "how", "why", "when", "where", "who", "are",
        "was", "do", "does", "can", "please", "tell",
        "me", "about", "explain", "kya", "hai", "ka",
        "ki", "ke", "ko", "mein", "aur", "mujhe",
        "batao", "karo"
    }

    keywords = [
        word for word in re.findall(r"\w+", q)
        if word not in stopwords and len(word) > 1
    ]

    candidates = []
    sources = []
    seen = set()

    for item in results:
        content = " ".join(str(item["content"] or "").split())
        if not content:
            continue

        sentences = re.split(r"(?<=[.!?।])\s+", content)

        for sentence in sentences:
            sentence = sentence.strip()
            if len(sentence.split()) < 4:
                continue

            normalized = sentence.lower()
            if normalized in seen:
                continue
            seen.add(normalized)

            score = sum(normalized.count(word) * 2 for word in keywords)

            if question_type == "definition":
                if any(x in normalized for x in (" is ", "means", "refers to", "hai", "kya hai")):
                    score += 5

            elif question_type == "howto":
                if any(x in normalized for x in ("install", "step", "first", "then", "use", "run", "type", "kaise")):
                    score += 5

            elif question_type == "commands":
                if any(x in normalized for x in ("command", "pwd", "ls", "cd", "mkdir", "touch", "cat")):
                    score += 7

            if score > 0:
                candidates.append((score, sentence, str(item["title"])))

    candidates.sort(key=lambda x: x[0], reverse=True)

    parts = []
    remaining = max_words

    for score, sentence, source in candidates:
        words = sentence.split()

        if len(words) > remaining:
            continue

        parts.append(sentence)

        if source not in sources:
            sources.append(source)

        remaining -= len(words)

        if remaining <= 0 or len(parts) >= 5:
            break

    return {
        "answer": " ".join(parts),
        "sources": sources
    }

@app.route("/nrp-ai/login", methods=["GET"])
def nrp_ai_login():
    if session.get("user"):
        return redirect(url_for("nrp_ai_search"))
    return render_template(
        "nrp_ai_login.html",
        google_client_id=os.environ.get("GOOGLE_CLIENT_ID", "")
    )


@app.route("/nrp-ai", methods=["GET"])
@ai_login_required
def nrp_ai_search():
    conversation_id = request.args.get("conversation_id", "").strip()
    if not conversation_id:
        conversation_id = str(uuid.uuid4())

    question = request.args.get("q", "").strip()[:200]
    answer_mode = request.args.get("mode", "auto").strip().lower()
    if answer_mode not in {"auto", "short", "detailed"}:
        answer_mode = "auto"
    results = nrp_ai_find_knowledge(question, 5) if question else []
    preview = nrp_ai_build_preview(results, question=question, mode=answer_mode)

    user_id = session["user"]["id"]

    conversations = db().execute(
        """SELECT conversation_id,
                  MIN(question) AS title,
                  MAX(id) AS last_id
           FROM nrp_ai_chats
           WHERE user_id=? AND conversation_id IS NOT NULL
           GROUP BY conversation_id
           ORDER BY last_id DESC
           LIMIT 100""",
        (user_id,)
    ).fetchall()

    history = db().execute(
        """SELECT id, question, answer, language, source_type, created_at
           FROM nrp_ai_chats
           WHERE user_id=? AND conversation_id=?
           ORDER BY id ASC
           LIMIT 100""",
        (user_id, conversation_id)
    ).fetchall()

    saved_response = None
    if question:
        saved_response = db().execute(
            """SELECT answer, source_type
               FROM nrp_ai_chats
               WHERE user_id=? AND conversation_id=? AND question=?
               ORDER BY id DESC
               LIMIT 1""",
            (user_id, conversation_id, question)
        ).fetchone()

    display_answer = (
        saved_response["answer"] if saved_response else preview["answer"]
    )
    display_sources = (
        preview["sources"]
        if saved_response and saved_response["source_type"] == "PDF"
        else []
    )

    return render_template(
        "nrp_ai.html",
        question=question,
        answer_mode=answer_mode,
        results=results,
        answer=display_answer,
        sources=display_sources,
        history=history,
        conversations=conversations,
        conversation_id=conversation_id,
        csrf_token=get_termux_csrf_token()
    )


@app.route("/nrp-ai/chat", methods=["POST"])
@ai_login_required
def nrp_ai_chat():
    verify_termux_csrf()

    conversation_id = request.form.get("conversation_id", "").strip()
    if not conversation_id:
        conversation_id = str(uuid.uuid4())

    question = request.form.get("question", "").strip()[:500]
    if not question:
        abort(400)

    language = nrp_ai_detect_language(question)
    answer_mode = nrp_ai_detect_answer_mode(question)

    if nrp_ai_is_greeting(question):
        greetings = {
            "Hindi": "Hello! Main NRP AI hoon. Aap mujhse kuch bhi pooch sakte hain.",
            "Assamese": "নমস্কাৰ! মই NRP AI। আপুনি মোক যিকোনো প্ৰশ্ন সুধিব পাৰে।",
            "English": "Hello! I'm NRP AI. You can ask me anything."
        }
        answer = greetings[language]
        source_type = "Greeting"
    elif any(term in question.lower() for term in ("founder", "who created", "who developed", "who made", "kisne banaya", "kisne banayi", "tumko kisne", "who is the creator", "কোনে বনাইছে", "কোনে তৈয়াৰ")):
        answers = {
            "Hindi": "NRP AI ko Akibul Hussain ne create aur develop kiya hai. Woh NRP AI ke Founder hain.",
            "English": "NRP AI was created and developed by Akibul Hussain, its Founder.",
            "Assamese": "NRP AI আকিবুল হুছেইনে সৃষ্টি আৰু বিকাশ কৰিছে। তেওঁ NRP AI-ৰ প্ৰতিষ্ঠাপক।"
        }
        answer = answers[language]
        source_type = "About NRP AI"
    else:
        results = nrp_ai_find_knowledge(question, 5)
        preview = nrp_ai_build_preview(results, question=question, mode=answer_mode)

        if preview["answer"]:
            answer = preview["answer"]
            source_type = "PDF"
        else:
            general_answer = nrp_ai_general_answer(question, language)

            if general_answer:
                answer = general_answer
                source_type = "General AI"
            else:
                messages = {
                    "Hindi": "Uploaded PDF mein iska jawab nahi mila. General AI abhi connect nahi hai.",
                    "Assamese": "আপলোড কৰা PDF-ত এই প্ৰশ্নৰ উত্তৰ পোৱা নগ'ল। General AI এতিয়াও সংযোগ কৰা হোৱা নাই।",
                    "English": "No answer was found in the uploaded PDFs. General AI is not connected yet."
                }
                answer = messages[language]
                source_type = "Unknown"

    conn = db()
    conn.execute(
        """INSERT INTO nrp_ai_chats
        (user_id, question, answer, language, source_type, conversation_id)
        VALUES (?, ?, ?, ?, ?, ?)""",
        (session["user"]["id"], question, answer, language, source_type, conversation_id)
    )
    conn.commit()

    return redirect(url_for("nrp_ai_search", q=question, conversation_id=conversation_id))


@app.route("/termux-tools")
def termux_tools_home():
    tools = db().execute(
        "SELECT * FROM termux_tools WHERE is_active=1 ORDER BY id DESC"
    ).fetchall()
    return render_template("termux_tools.html", tools=tools)


@app.route("/termux-tools/<int:tool_id>", methods=["GET", "POST"])
def termux_tool_details(tool_id):
    conn = db()
    item = conn.execute(
        "SELECT * FROM termux_tools WHERE id=? AND is_active=1",
        (tool_id,)
    ).fetchone()

    if item is None:
        abort(404)

    user = session.get("user")
    is_logged_in = isinstance(user, dict) and user.get("id") is not None
    payment = None

    if is_logged_in:
        user_id = user["id"]

        if request.method == "POST":
            verify_termux_csrf()

            if not os.environ.get("UPI_QR_URL", "").strip():
                flash("Payment QR is not configured yet.", "warning")
                return redirect(url_for("termux_tool_details", tool_id=tool_id))

            utr = request.form.get("utr", "").strip()
            if not (6 <= len(utr) <= 22) or not utr.isalnum():
                flash("Enter a valid UTR format.", "warning")
                return redirect(url_for("termux_tool_details", tool_id=tool_id))

            approved = conn.execute(
                """SELECT id FROM termux_payments
                   WHERE tool_id=? AND user_id=? AND status='Approved'
                   LIMIT 1""",
                (tool_id, user_id)
            ).fetchone()

            if approved:
                flash("This tool is already unlocked for your account.", "info")
                return redirect(url_for("termux_tool_details", tool_id=tool_id))

            pending = conn.execute(
                """SELECT id FROM termux_payments
                   WHERE tool_id=? AND user_id=? AND status='Pending'
                   LIMIT 1""",
                (tool_id, user_id)
            ).fetchone()

            if pending:
                flash("Your payment is already pending verification.", "warning")
                return redirect(url_for("termux_tool_details", tool_id=tool_id))

            try:
                conn.execute(
                    """INSERT INTO termux_payments
                       (tool_id, user_id, utr, status)
                       VALUES (?, ?, ?, 'Pending')""",
                    (tool_id, user_id, utr)
                )
                conn.commit()
                flash("UTR submitted. Payment is pending admin verification.", "success")
            except Exception:
                conn.rollback()
                flash("This UTR may already be submitted. Please check it.", "warning")

            return redirect(url_for("termux_tool_details", tool_id=tool_id))

        payment = conn.execute(
            """SELECT * FROM termux_payments
               WHERE tool_id=? AND user_id=?
               ORDER BY id DESC LIMIT 1""",
            (tool_id, user_id)
        ).fetchone()

    else:
        if request.method == "POST":
            verify_termux_csrf()

            if not os.environ.get("UPI_QR_URL", "").strip():
                flash("Payment QR is not configured yet.", "warning")
                return redirect(url_for("termux_tool_details", tool_id=tool_id))

            utr = request.form.get("utr", "").strip()
            if not (6 <= len(utr) <= 22) or not utr.isalnum():
                flash("Enter a valid UTR format.", "warning")
                return redirect(url_for("termux_tool_details", tool_id=tool_id))

            duplicate = conn.execute(
                """SELECT id FROM termux_payments WHERE utr=?
                   UNION ALL
                   SELECT id FROM termux_guest_payments WHERE utr=?
                   LIMIT 1""",
                (utr, utr)
            ).fetchone()

            if duplicate:
                flash("This UTR has already been submitted. Please check it.", "warning")
                return redirect(url_for("termux_tool_details", tool_id=tool_id))

            order_code = secrets.token_hex(6).upper()
            access_token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(access_token.encode()).hexdigest()

            try:
                conn.execute(
                    """INSERT INTO termux_guest_payments
                       (tool_id, order_code, access_token_hash, utr, status)
                       VALUES (?, ?, ?, ?, 'Pending')""",
                    (tool_id, order_code, token_hash, utr)
                )
                conn.commit()

                tokens = session.get("guest_termux_tokens", {})
                if not isinstance(tokens, dict):
                    tokens = {}

                tokens[order_code] = access_token
                session["guest_termux_tokens"] = dict(list(tokens.items())[-20:])
                session.modified = True

                flash("Guest order created. Payment is pending admin verification.", "success")
            except Exception:
                conn.rollback()
                flash("Could not create the order. Please try again.", "warning")

            return redirect(url_for("termux_tool_details", tool_id=tool_id))

        tokens = session.get("guest_termux_tokens", {})
        if isinstance(tokens, dict):
            for order_code, access_token in reversed(list(tokens.items())):
                if not isinstance(access_token, str):
                    continue

                token_hash = hashlib.sha256(access_token.encode()).hexdigest()
                payment = conn.execute(
                    """SELECT * FROM termux_guest_payments
                       WHERE tool_id=? AND order_code=? AND access_token_hash=?""",
                    (tool_id, order_code, token_hash)
                ).fetchone()

                if payment:
                    break

    unlocked = bool(payment and payment["status"] == "Approved")

    return render_template(
        "termux_tool_details.html",
        item=item,
        payment=payment,
        unlocked=unlocked,
        is_guest=not is_logged_in,
        order_code=payment["order_code"] if payment and not is_logged_in else None,
        upi_qr_url=os.environ.get("UPI_QR_URL", ""),
        csrf_token=get_termux_csrf_token()
    )


@app.route("/admin/termux-payments")
@admin_required
def admin_termux_payments():
    conn = db()
    payments = conn.execute(
        """SELECT p.id, p.tool_id, p.user_id, p.utr, p.status,
                  p.created_at, t.name AS tool_name, t.price
           FROM termux_payments p
           JOIN termux_tools t ON t.id=p.tool_id
           ORDER BY p.id DESC"""
    ).fetchall()

    guest_payments = conn.execute(
        """SELECT p.id, p.tool_id, p.order_code, p.utr, p.status,
                  p.created_at, t.name AS tool_name, t.price
           FROM termux_guest_payments p
           JOIN termux_tools t ON t.id=p.tool_id
           ORDER BY p.id DESC"""
    ).fetchall()

    return render_template(
        "admin_termux_payments.html",
        payments=payments,
        guest_payments=guest_payments,
        csrf_token=get_termux_csrf_token()
    )


@app.route("/admin/guest-termux-payments/<int:payment_id>/<action>", methods=["POST"])
@admin_required
def admin_update_guest_termux_payment(payment_id, action):
    verify_termux_csrf()

    if action not in ("approve", "reject"):
        abort(400)

    status = "Approved" if action == "approve" else "Rejected"
    conn = db()

    payment = conn.execute(
        "SELECT id, status FROM termux_guest_payments WHERE id=?",
        (payment_id,)
    ).fetchone()

    if payment is None:
        abort(404)

    if payment["status"] != "Pending":
        flash("This guest payment has already been reviewed.", "warning")
        return redirect(url_for("admin_termux_payments"))

    conn.execute(
        "UPDATE termux_guest_payments SET status=? WHERE id=? AND status='Pending'",
        (status, payment_id)
    )
    conn.commit()

    flash("Guest payment status updated to " + status + ".", "success")
    return redirect(url_for("admin_termux_payments"))


@app.route("/admin/termux-payments/<int:payment_id>/<action>", methods=["POST"])
@admin_required
def admin_update_termux_payment(payment_id, action):
    verify_termux_csrf()
    if action not in ("approve", "reject"):
        abort(400)

    status = "Approved" if action == "approve" else "Rejected"
    conn = db()
    payment = conn.execute(
        "SELECT id, status FROM termux_payments WHERE id=?",
        (payment_id,)
    ).fetchone()

    if payment is None:
        abort(404)

    if payment["status"] != "Pending":
        flash("This payment has already been reviewed.", "warning")
        return redirect(url_for("admin_termux_payments"))

    conn.execute(
        "UPDATE termux_payments SET status=? WHERE id=? AND status='Pending'",
        (status, payment_id)
    )
    conn.commit()
    flash("Payment status updated to " + status + ".", "success")
    return redirect(url_for("admin_termux_payments"))

@app.route("/apps/icon/<filename>")
def app_icon_file(filename):
    filename = os.path.basename(filename)
    ext = Path(filename).suffix.lower()
    mime_types = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp"
    }
    if ext not in mime_types:
        abort(404)

    folder = os.path.realpath(os.path.join(app.instance_path, "app_icons"))
    path = os.path.realpath(os.path.join(folder, filename))

    if os.path.dirname(path) != folder or not os.path.isfile(path):
        abort(404)

    return send_file(path, mimetype=mime_types[ext])


@app.route("/apps/download/<int:app_id>")
def download_app_file(app_id):
    item = db().execute(
        "SELECT name, download_url FROM apps WHERE id=?",
        (app_id,)
    ).fetchone()

    if not item:
        abort(404)

    stored = item["download_url"] or ""
    if not stored.startswith("local_apk:"):
        abort(404)

    filename = os.path.basename(stored[len("local_apk:"):])

    if not filename.endswith(".apk"):
        abort(404)

    path = os.path.realpath(
        os.path.join(app.instance_path, "app_uploads", filename)
    )
    folder = os.path.realpath(
        os.path.join(app.instance_path, "app_uploads")
    )

    if os.path.dirname(path) != folder or not os.path.isfile(path):
        abort(404)

    download_name = secure_filename(item["name"]) or "android-app"

    return send_file(
        path,
        as_attachment=True,
        download_name=download_name + ".apk",
        mimetype="application/vnd.android.package-archive"
    )


@app.errorhandler(403)
def forbidden(e): return render_template("error.html", code=403, message="You don't have permission to view this page."),403
@app.errorhandler(404)
def not_found(e): return render_template("error.html", code=404, message="The page you're looking for does not exist."),404

init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT",5000)), debug=False)
