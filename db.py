import os, json, re
import sys
import sqlite3
import base64
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from hashlib import scrypt
from functools import wraps
import hmac
import hashlib
import streamlit as st
import pymysql
from pymysql.cursors import DictCursor
import certifi
from sync_sqlite_to_mongodb import get_mongodb_uri
from sku import generate_sku, colour_code, generate_product_handle, extract_physical_from_specs

class _Row(dict):
    """Mapping row that also preserves sqlite-style numeric column access."""
    def __getitem__(self, key):
        if isinstance(key, int):
            key = tuple(self.keys())[key]
        return super().__getitem__(key)


class _Cursor:
    def __init__(self, cursor):
        self._cursor = cursor
        self.lastrowid = cursor.lastrowid

    def fetchone(self):
        row = self._cursor.fetchone()
        return _Row(row) if row is not None else None

    def fetchall(self):
        return [_Row(row) for row in self._cursor.fetchall()]

    def __iter__(self):
        return iter(self.fetchall())


class _Connection:
    """Small DB-API wrapper retaining the execute API used throughout db.py."""
    def __init__(self, connection):
        self._connection = connection

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self._connection.commit()
            else:
                self._connection.rollback()
        finally:
            self._connection.close()

    @staticmethod
    def _sql(query):
        query = re.sub(r"\s+COLLATE\s+NOCASE\b", "", query, flags=re.I)
        if _backend() == "sqlite":
            query = query.replace("INSERT OR REPLACE INTO taxonomy_categories(gid,name,full_name) VALUES(?,?,?)",
                                  "INSERT OR REPLACE INTO taxonomy_categories(gid,name,full_name) VALUES(?,?,?)")
            return query
        query = query.replace("INSERT OR REPLACE INTO taxonomy_categories(gid,name,full_name) VALUES(?,?,?)",
            "INSERT INTO taxonomy_categories(gid,name,full_name) VALUES(?,?,?) "
            "ON DUPLICATE KEY UPDATE name=VALUES(name), full_name=VALUES(full_name)")
        return query.replace("?", "%s")

    def execute(self, query, params=None):
        cursor = self._connection.cursor()
        cursor.execute(self._sql(query), params or ())
        return _Cursor(cursor)

    def executemany(self, query, params):
        cursor = self._connection.cursor()
        cursor.executemany(self._sql(query), params)
        return _Cursor(cursor)


def _mongo_settings():
    try:
        settings = dict(st.secrets.get("mongodb", {}))
    except Exception:
        settings = {}
    uri = settings.get("uri") or get_mongodb_uri()
    database = os.environ.get("MONGODB_DATABASE", settings.get("database", ""))
    if not database:
        raise RuntimeError(
            "Set [mongodb].database in .streamlit/secrets.toml or MONGODB_DATABASE."
        )
    return uri, database


def _mongo_database():
    uri, database_name = _mongo_settings()
    # This module is deliberately separate: app.py reloads db.py to pick up
    # code changes, while this client pool must survive ordinary reruns.
    import mongo_runtime
    return mongo_runtime.get_database(uri, database_name, certifi.where())


def _mongo_api(function):
    """Route a database API to its native MongoDB implementation when selected."""
    @wraps(function)
    def routed(*args, **kwargs):
        if _backend() == "mongodb":
            import importlib
            import db_mongo
            # Streamlit reloads this module during a script rerun; the native
            # Mongo module may have been imported earlier and can lag after an
            # in-place code update. Reload only when the routed API is missing.
            if not hasattr(db_mongo, function.__name__):
                db_mongo = importlib.reload(db_mongo)
            return getattr(db_mongo, function.__name__)(*args, **kwargs)
        return function(*args, **kwargs)
    return routed


def _sqlite_compatible_ddl(statement):
    statement = re.sub(r"\s+ENGINE=InnoDB[^\n]*", "", statement, flags=re.I)
    statement = re.sub(r"\bBIGINT\b", "INTEGER", statement, flags=re.I)
    statement = re.sub(r"\bAUTO_INCREMENT\b", "AUTOINCREMENT", statement, flags=re.I)
    statement = re.sub(r"\bTINYINT\b", "INTEGER", statement, flags=re.I)
    statement = re.sub(r"\bLONGTEXT\b", "TEXT", statement, flags=re.I)
    statement = re.sub(
        r",\s*INDEX\s+idx_inventory_sku\(sku\),\s*INDEX\s+idx_inventory_name\(item_name,model_name\)",
        "", statement, flags=re.I,
    )
    return statement


def _db_config():
    try:
        cfg = st.secrets.get("mysql", {})
    except Exception:
        cfg = {}
    cfg = dict(cfg)
    # Environment overrides make local CLI and deployment configuration convenient.
    return {
        "host": os.environ.get("MYSQL_HOST", cfg.get("host", "inventory-db.c7g2sq0e88r0.ap-southeast-2.rds.amazonaws.com")),
        "port": int(os.environ.get("MYSQL_PORT", cfg.get("port", 3306))),
        "database": os.environ.get("MYSQL_DATABASE", cfg.get("database", "inventory")),
        "user": os.environ.get("MYSQL_USER", cfg.get("username", "")),
        "password": os.environ.get("MYSQL_PASSWORD", cfg.get("password", "")),
        "connect_timeout": 10,
        "read_timeout": 30,
        "write_timeout": 30,
        "charset": "utf8mb4",
        "cursorclass": DictCursor,
        "autocommit": False,
    }

def _backend():
    """Choose a backend from CLI, environment, secrets config, then default."""
    backend = ""
    # Streamlit versions differ: some preserve the `--` separator in sys.argv,
    # while others strip it before executing the script. Search all script args.
    args = sys.argv[1:]
    for i, arg in enumerate(args):
        if arg == "--db" and i + 1 < len(args):
            backend = args[i + 1].strip().lower()
        elif arg.startswith("--db="):
            backend = arg.split("=", 1)[1].strip().lower()
    backend = backend or os.environ.get("INVENTORY_DB", "").strip().lower()
    if not backend:
        try:
            app_settings = st.secrets.get("app", {})
            backend = str(
                app_settings.get("database_backend", app_settings.get("backend", ""))
            ).strip().lower()
        except Exception:
            backend = ""
    backend = backend or "mongodb"
    if backend not in ("mysql", "sqlite", "mongodb"):
        raise RuntimeError("Database must be 'mysql', 'sqlite', or 'mongodb'.")
    return backend

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def get_conn():
    if _backend() == "sqlite":
        path = os.environ.get("SQLITE_PATH", "inventory.db")
        con = sqlite3.connect(path, timeout=30)
        con.row_factory = sqlite3.Row
        return _Connection(con)
    if _backend() == "mongodb":
        raise RuntimeError("MongoDB uses native database API functions; get_conn() is SQL-only.")
    cfg = _db_config()
    if not cfg["user"] or not cfg["password"] or not cfg["database"]:
        raise RuntimeError("Configure [mysql] username, password, and database in .streamlit/secrets.toml.")
    return _Connection(pymysql.connect(**cfg))


_TABLE_DDL = [
    "CREATE TABLE IF NOT EXISTS schema_version(version INT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS users(
      id BIGINT PRIMARY KEY AUTO_INCREMENT, username VARCHAR(40) NOT NULL UNIQUE,
      password_hash VARCHAR(160) NOT NULL, role VARCHAR(16) NOT NULL,
      active TINYINT NOT NULL DEFAULT 1, created_at VARCHAR(40) NOT NULL, updated_at VARCHAR(40) NOT NULL,
      created_by VARCHAR(255), modified_by VARCHAR(255)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_as_ci""",
    """CREATE TABLE IF NOT EXISTS categories(
      id BIGINT PRIMARY KEY AUTO_INCREMENT, name VARCHAR(255) NOT NULL UNIQUE,
      code VARCHAR(64) NOT NULL UNIQUE, active TINYINT NOT NULL DEFAULT 1,
      created_at VARCHAR(40) NOT NULL, updated_at VARCHAR(40) NOT NULL,
      created_by VARCHAR(255), modified_by VARCHAR(255)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_as_ci""",
    """CREATE TABLE IF NOT EXISTS sub_categories(
      id BIGINT PRIMARY KEY AUTO_INCREMENT, name VARCHAR(255) NOT NULL UNIQUE,
      code VARCHAR(64) NOT NULL UNIQUE, parent_id BIGINT NOT NULL,
      active TINYINT NOT NULL DEFAULT 1, created_at VARCHAR(40) NOT NULL, updated_at VARCHAR(40) NOT NULL,
      created_by VARCHAR(255), modified_by VARCHAR(255)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_as_ci""",
    """CREATE TABLE IF NOT EXISTS brands(
      id BIGINT PRIMARY KEY AUTO_INCREMENT, name VARCHAR(255) NOT NULL UNIQUE,
      code VARCHAR(64) NOT NULL UNIQUE, active TINYINT NOT NULL DEFAULT 1,
      created_at VARCHAR(40) NOT NULL, updated_at VARCHAR(40) NOT NULL,
      created_by VARCHAR(255), modified_by VARCHAR(255)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_as_ci""",
    """CREATE TABLE IF NOT EXISTS grades(
      id BIGINT PRIMARY KEY AUTO_INCREMENT, name VARCHAR(255) NOT NULL UNIQUE,
      code VARCHAR(64) NOT NULL UNIQUE, active TINYINT NOT NULL DEFAULT 1,
      created_at VARCHAR(40) NOT NULL, updated_at VARCHAR(40) NOT NULL,
      created_by VARCHAR(255), modified_by VARCHAR(255)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_as_ci""",
    """CREATE TABLE IF NOT EXISTS colours(
      id BIGINT PRIMARY KEY AUTO_INCREMENT, name VARCHAR(255) NOT NULL UNIQUE,
      code VARCHAR(64) NOT NULL UNIQUE, active TINYINT NOT NULL DEFAULT 1,
      created_at VARCHAR(40) NOT NULL, updated_at VARCHAR(40) NOT NULL,
      created_by VARCHAR(255), modified_by VARCHAR(255)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_as_ci""",
    """CREATE TABLE IF NOT EXISTS abbreviations(
      id BIGINT PRIMARY KEY AUTO_INCREMENT, name VARCHAR(255) NOT NULL UNIQUE, code VARCHAR(64) NOT NULL,
      priority INT NOT NULL DEFAULT 0, active TINYINT NOT NULL DEFAULT 1,
      created_at VARCHAR(40) NOT NULL, updated_at VARCHAR(40) NOT NULL,
      created_by VARCHAR(255), modified_by VARCHAR(255)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_as_ci""",
    """CREATE TABLE IF NOT EXISTS inventory(
      id BIGINT PRIMARY KEY AUTO_INCREMENT, item_name VARCHAR(255) NOT NULL, model_name VARCHAR(255) NOT NULL DEFAULT '',
      category_id BIGINT NOT NULL, sub_category_id BIGINT NULL, brand_id BIGINT NOT NULL, grade_id BIGINT NULL,
      colour_code VARCHAR(255) NOT NULL DEFAULT '', colours_json LONGTEXT NOT NULL,
      quantity INT NOT NULL DEFAULT 0, mrp DOUBLE NULL, purchase_price DOUBLE NULL, selling_price DOUBLE NULL,
      sku VARCHAR(255) NOT NULL UNIQUE, lot_number VARCHAR(255), source_url TEXT, osp DOUBLE NULL,
      capacity DOUBLE NULL, capacity_unit VARCHAR(32), amazon_asin VARCHAR(64), amazon_title TEXT, amazon_price TEXT,
      amazon_rating VARCHAR(64), amazon_reviews VARCHAR(64), amazon_availability TEXT, description LONGTEXT,
      amazon_about_this_item LONGTEXT, specifications_json LONGTEXT NOT NULL, images_json LONGTEXT NOT NULL,
      created_at VARCHAR(40) NOT NULL, updated_at VARCHAR(40) NOT NULL, created_by VARCHAR(255), modified_by VARCHAR(255),
      whats_in_the_box LONGTEXT, weight_grams DOUBLE NULL, weight_unit VARCHAR(32), packed_length DOUBLE NULL,
      packed_width DOUBLE NULL, packed_height DOUBLE NULL, shopify_status VARCHAR(32), shopify_pushed_at VARCHAR(40),
      shopify_synced_qty INT NOT NULL DEFAULT 0, shopify_previous_sku VARCHAR(255) NULL,
      variant_image TEXT, product_handle VARCHAR(255), hs_code VARCHAR(32),
      warehouse_location VARCHAR(255), shopify_category VARCHAR(255), shopify_category_id VARCHAR(255),
      INDEX idx_inventory_sku(sku), INDEX idx_inventory_name(item_name,model_name)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS audit_log(
      id BIGINT PRIMARY KEY AUTO_INCREMENT, user_id BIGINT NULL, username VARCHAR(255), entity_type VARCHAR(64) NOT NULL,
      entity_id BIGINT NULL, action VARCHAR(64) NOT NULL, old_value LONGTEXT, new_value LONGTEXT,
      created_at VARCHAR(40) NOT NULL, created_by VARCHAR(255)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS taxonomy_categories(
      gid VARCHAR(255) PRIMARY KEY, name VARCHAR(255) NOT NULL, full_name TEXT NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
]


def _table_columns(c, table):
    if _backend() == "sqlite":
        return {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
    return {r["COLUMN_NAME"] for r in c.execute(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=?", (table,))}

def init_db():
    # MongoDB has its own native index and migration setup; it does not use SQL DDL.
    if _backend() == "mongodb":
        import db_mongo
        return db_mongo.init_db()

    with get_conn() as c:
        for statement in _TABLE_DDL:
            if _backend() == "sqlite":
                statement = _sqlite_compatible_ddl(statement)
            c.execute(statement)

        row = c.execute("SELECT COUNT(*) AS n FROM schema_version").fetchone()
        if row["n"] == 0:
            c.execute("INSERT INTO schema_version(version) VALUES (1)")
        _ver_row = c.execute("SELECT version FROM schema_version").fetchone()
        prev_version = _ver_row["version"] if _ver_row else 0

        # ── Non-destructive column migrations ────────────────────────────────
        inv_cols = _table_columns(c, "inventory")

        # Upgrade older MySQL schemas where capacity was an integer.
        if _backend() == "mysql":
            cap_type = c.execute(
                "SELECT DATA_TYPE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='inventory' AND COLUMN_NAME='capacity'"
            ).fetchone()
            if cap_type and str(cap_type["DATA_TYPE"]).lower() not in ("double", "float", "decimal"):
                c.execute("ALTER TABLE inventory MODIFY COLUMN capacity DOUBLE NULL")

        # Rename ost → osp
        if "ost" in inv_cols and "osp" not in inv_cols:
            if _backend() == "mysql":
                c.execute("ALTER TABLE inventory CHANGE COLUMN ost osp DOUBLE NULL")
            else:
                c.execute("ALTER TABLE inventory RENAME COLUMN ost TO osp")
            inv_cols.discard("ost")
            inv_cols.add("osp")

        # Core inventory columns that may not exist in older databases
        for col, defn in [
            ("lot_number", "VARCHAR(255) NULL"), ("source_url", "TEXT NULL"),
            ("colours_json", "LONGTEXT NOT NULL"), ("updated_at", "VARCHAR(40) NOT NULL DEFAULT ''"),
            ("osp", "DOUBLE NULL"), ("capacity", "DOUBLE NULL"), ("capacity_unit", "VARCHAR(32) NULL"),
            ("amazon_asin", "VARCHAR(64) NULL"), ("amazon_title", "TEXT NULL"), ("amazon_price", "TEXT NULL"),
            ("amazon_rating", "VARCHAR(64) NULL"), ("amazon_reviews", "VARCHAR(64) NULL"),
            ("amazon_availability", "TEXT NULL"), ("description", "LONGTEXT NULL"),
            ("amazon_about_this_item", "LONGTEXT NULL"), ("specifications_json", "LONGTEXT NOT NULL"),
            ("images_json", "LONGTEXT NOT NULL"), ("sub_category_id", "BIGINT NULL"),
            ("created_by", "VARCHAR(255) NULL"), ("modified_by", "VARCHAR(255) NULL"),
            ("whats_in_the_box", "LONGTEXT NULL"), ("weight_grams", "DOUBLE NULL"),
            ("weight_unit", "VARCHAR(32) NULL"), ("packed_length", "DOUBLE NULL"),
            ("packed_width", "DOUBLE NULL"), ("packed_height", "DOUBLE NULL"),
            ("shopify_status", "VARCHAR(32) NULL"), ("shopify_pushed_at", "VARCHAR(40) NULL"),
            ("shopify_synced_qty", "INT NOT NULL DEFAULT 0"), ("shopify_previous_sku", "VARCHAR(255) NULL"),
            ("variant_image", "TEXT NULL"),
            ("product_handle", "VARCHAR(255) NULL"), ("hs_code", "VARCHAR(32) NULL"),
            ("warehouse_location", "VARCHAR(255) NULL"), ("shopify_category", "VARCHAR(255) NULL"),
            ("shopify_category_id", "VARCHAR(255) NULL"),
        ]:
            if col not in inv_cols:
                c.execute(f"ALTER TABLE inventory ADD COLUMN {col} {defn}")

        # Add created_by / modified_by to all other tables
        for table in ("users", "categories", "sub_categories", "brands", "grades", "colours", "abbreviations"):
            existing = _table_columns(c, table)
            for col in ("created_by", "modified_by"):
                if col not in existing:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} VARCHAR(255) NULL")

        # Add created_by to audit_log
        al_cols = _table_columns(c, "audit_log")
        if "created_by" not in al_cols:
            c.execute("ALTER TABLE audit_log ADD COLUMN created_by VARCHAR(255) NULL")

        # Backfill NULL codes for master data that pre-dates the mandatory-code rule
        c.execute("UPDATE categories SET code=UPPER(SUBSTR(REPLACE(name,' ',''),1,8)) WHERE code IS NULL OR code=''")
        c.execute("UPDATE brands    SET code=UPPER(SUBSTR(REPLACE(name,' ',''),1,8)) WHERE code IS NULL OR code=''")
        c.execute("UPDATE grades    SET code=UPPER(SUBSTR(REPLACE(name,' ',''),1,8)) WHERE code IS NULL OR code=''")

        # ── One-time data backfill (v5): only when upgrading from an older schema ──
        if prev_version < 5:
            # Rows already synced before delta-tracking existed have their full
            # quantity on Shopify — mark it accounted so the next push doesn't
            # re-add it as a delta.
            c.execute("UPDATE inventory SET shopify_synced_qty=quantity "
                      "WHERE shopify_status='synced' AND shopify_synced_qty=0 AND quantity>0")

        # ── v6: rename single-letter grades to full names (Fresh unchanged) ──────
        if prev_version < 6:
            for _short, _full in (("A", "Grade A"), ("B", "Grade B")):
                has_full = c.execute("SELECT 1 FROM grades WHERE name=?", (_full,)).fetchone()
                if not has_full:
                    c.execute("UPDATE grades SET name=? WHERE name=?", (_full, _short))

        c.execute("UPDATE schema_version SET version=6")

    # One-time backfills for legacy rows — only on upgrade, not every boot.
    if prev_version < 5:
        backfill_product_handles()
        backfill_physical_from_specs()


@_mongo_api
def backfill_physical_from_specs():
    """Fill weight / packed dimensions from the specifications JSON for rows
    that are missing them — covers records created before the parser handled
    formats like '58D x 55W x 85H Centimeters'."""
    with get_conn() as c:
        rows = c.execute(
            "SELECT id, specifications_json, weight_grams, packed_length "
            "FROM inventory"
        ).fetchall()
        for r in rows:
            try:
                specs = json.loads(r["specifications_json"] or "{}")
            except Exception:
                specs = {}
            phys = extract_physical_from_specs(specs)
            sets, params = [], []
            if r["weight_grams"] is None and phys["weight_grams"] is not None:
                sets += ["weight_grams=?", "weight_unit=?"]
                params += [phys["weight_grams"], phys["weight_unit"]]
            if r["packed_length"] is None and phys["packed_length"] is not None:
                sets += ["packed_length=?", "packed_width=?", "packed_height=?"]
                params += [phys["packed_length"], phys["packed_width"], phys["packed_height"]]
            if sets:
                params.append(r["id"])
                c.execute(f"UPDATE inventory SET {', '.join(sets)} WHERE id=?", params)


@_mongo_api
def backfill_product_handles():
    """Compute product_handle for any inventory rows missing one.

    The handle is the SKU prefix (CATEGORY-BRAND-MODEL) shared by every variant
    of the same product, so older records get a stable product id retroactively.
    """
    with get_conn() as c:
        rows = c.execute(
            "SELECT id, item_name, model_name, category_id, sub_category_id, brand_id "
            "FROM inventory WHERE product_handle IS NULL OR product_handle=''"
        ).fetchall()
        if not rows:
            return
        abbr = [dict(r) for r in c.execute(
            "SELECT name,code,priority FROM abbreviations WHERE active=1 ORDER BY priority DESC, length(name) DESC"
        )]
        cat_codes = {r["id"]: r["code"] for r in c.execute("SELECT id, code FROM categories")}
        sub_codes = {r["id"]: r["code"] for r in c.execute("SELECT id, code FROM sub_categories")}
        brand_codes = {r["id"]: r["code"] for r in c.execute("SELECT id, code FROM brands")}
        for r in rows:
            cat_code = sub_codes.get(r["sub_category_id"]) or cat_codes.get(r["category_id"])
            brand_code = brand_codes.get(r["brand_id"])
            if not cat_code or not brand_code:
                continue
            try:
                handle = generate_product_handle(
                    cat_code, brand_code, r["item_name"], r["model_name"] or "", abbr)
            except ValueError:
                continue
            c.execute("UPDATE inventory SET product_handle=? WHERE id=?", (handle, r["id"]))


# ── Auth ──────────────────────────────────────────────────────────────────────

def _hash_password(password):
    if len(password) < 10:
        raise ValueError("Password must be at least 10 characters.")
    salt = os.urandom(16)
    digest = scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=64)
    enc = lambda value: base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")
    return "scryptb64$" + enc(salt) + "$" + enc(digest)

def _verify_password(password, stored):
    try:
        algo, salt, expected = stored.split("$")
        if algo == "scryptb64":
            decode = lambda value: base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
            salt_bytes, expected_bytes = decode(salt), decode(expected)
        elif algo == "scrypt":
            salt_bytes, expected_bytes = bytes.fromhex(salt), bytes.fromhex(expected)
        else:
            return False
        got = scrypt(password.encode(), salt=salt_bytes, n=2**14, r=8, p=1, dklen=len(expected_bytes))
        return hmac.compare_digest(got, expected_bytes)
    except Exception:
        return False

def _actor_name(actor):
    return actor.get("username") if actor else "system"

def _audit(c, actor, entity_type, entity_id, action, old=None, new=None):
    def compact(value):
        if value is None:
            return None
        raw = json.dumps(value, default=str, ensure_ascii=False, separators=(",", ":"))
        if len(raw) <= 4096:
            return raw
        return json.dumps({"_truncated": True, "original_chars": len(raw),
                           "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                           "preview": raw[:512]}, ensure_ascii=False)
    c.execute(
        "INSERT INTO audit_log(user_id,username,entity_type,entity_id,action,old_value,new_value,created_at,created_by) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (actor.get("id") if actor else None,
         _actor_name(actor), entity_type, entity_id, action,
         compact(old), compact(new),
         now(), _actor_name(actor)))

@_mongo_api
def admin_count():
    with get_conn() as c:
        return c.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0]

@_mongo_api
def create_initial_admin(username, password):
    with get_conn() as c:
        if c.execute("SELECT 1 FROM users WHERE role='admin'").fetchone():
            raise ValueError("An administrator already exists.")
        t = now()
        cur = c.execute(
            "INSERT INTO users(username,password_hash,role,active,created_at,updated_at,created_by) VALUES(?,?,'admin',1,?,?,?)",
            (username.strip(), _hash_password(password), t, t, "system"))
        _audit(c, {"id": None, "username": username.strip()}, "user",
               cur.lastrowid,
               "create_admin", new={"username": username.strip(), "role": "admin"})

@_mongo_api
def authenticate(username, password):
    with get_conn() as c:
        row = c.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE AND active=1", (username,)).fetchone()
        if not row or not _verify_password(password, row["password_hash"]):
            return None
        return {"id": row["id"], "username": row["username"], "role": row["role"]}

@_mongo_api
def create_user(username, password, role, actor):
    if not username or not re.fullmatch(r"[A-Za-z0-9_.-]{3,40}", username):
        raise ValueError("Username must be 3–40 characters (letters, numbers, dot, underscore, hyphen).")
    if role not in ("admin", "standard"): raise ValueError("Invalid role.")
    with get_conn() as c:
        t = now()
        cur = c.execute(
            "INSERT INTO users(username,password_hash,role,active,created_at,updated_at,created_by) VALUES(?,?,?,1,?,?,?)",
            (username, _hash_password(password), role, t, t, _actor_name(actor)))
        _audit(c, actor, "user", cur.lastrowid, "create", new={"username": username, "role": role})

@_mongo_api
def list_users():
    with get_conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT id,username,role,active,created_at,updated_at,created_by,modified_by FROM users ORDER BY username")]

@_mongo_api
def set_user_active(user_id, active, actor):
    with get_conn() as c:
        row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row: raise ValueError("User not found.")
        if not active and row["role"] == "admin":
            n = c.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0]
            if n <= 1: raise ValueError("Cannot deactivate the last active administrator.")
        c.execute("UPDATE users SET active=?,updated_at=?,modified_by=? WHERE id=?",
                  (int(active), now(), _actor_name(actor), user_id))
        _audit(c, actor, "user", user_id, "status_change",
               old={"active": row["active"]}, new={"active": int(active)})

@_mongo_api
def change_password(user_id, password):
    with get_conn() as c:
        c.execute("UPDATE users SET password_hash=?,updated_at=? WHERE id=?",
                  (_hash_password(password), now(), user_id))


# ── Master data ───────────────────────────────────────────────────────────────

_MASTER_KINDS = ("categories", "brands", "grades", "colours", "abbreviations")

@_mongo_api
def list_master(kind, active_only=True):
    if kind not in _MASTER_KINDS: raise ValueError("Invalid master type.")
    with get_conn() as c:
        sql = (
            "SELECT id,name,code,active,created_at,updated_at,created_by,modified_by"
            + (",priority" if kind == "abbreviations" else "")
            + f" FROM {kind}"
        )
        if active_only: sql += " WHERE active=1"
        sql += " ORDER BY name"
        return [dict(r) for r in c.execute(sql)]

@_mongo_api
def list_sub_categories(category_id=None, active_only=True):
    with get_conn() as c:
        conditions, params = [], []
        if category_id is not None:
            conditions.append("s.parent_id = ?")
            params.append(int(category_id))
        if active_only:
            conditions.append("s.active = 1")
        where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
        sql = (
            "SELECT s.id, s.name, s.code, s.parent_id, s.active, "
            "s.created_at, s.updated_at, s.created_by, s.modified_by, "
            "c.name AS category_name "
            "FROM sub_categories s JOIN categories c ON c.id = s.parent_id"
            + where + " ORDER BY s.name"
        )
        return [dict(r) for r in c.execute(sql, params)]

@_mongo_api
def add_master(kind, name, code, priority, actor, parent_id=None):
    if kind not in _MASTER_KINDS and kind != "sub_categories":
        raise ValueError("Invalid master type.")
    name = name.strip()
    if not name: raise ValueError("Name is required.")
    if not code or not code.strip(): raise ValueError("Code is required.")
    code = code.strip().upper()
    t = now()
    with get_conn() as c:
        if kind == "sub_categories":
            if not parent_id:
                raise ValueError("Parent category is required for sub-categories.")
            cur = c.execute(
                "INSERT INTO sub_categories(name,code,parent_id,active,created_at,updated_at,created_by) VALUES(?,?,?,1,?,?,?)",
                (name, code, int(parent_id), t, t, _actor_name(actor)))
        elif kind == "abbreviations":
            cur = c.execute(
                "INSERT INTO abbreviations(name,code,priority,active,created_at,updated_at,created_by) VALUES(?,?,?,1,?,?,?)",
                (name, code, int(priority), t, t, _actor_name(actor)))
        else:
            cur = c.execute(
                f"INSERT INTO {kind}(name,code,active,created_at,updated_at,created_by) VALUES(?,?,1,?,?,?)",
                (name, code, t, t, _actor_name(actor)))
        _audit(c, actor, kind, cur.lastrowid, "create", new={"name": name, "code": code})

@_mongo_api
def update_master(kind, row_id, name, code, active, actor, parent_id=None):
    if kind not in _MASTER_KINDS and kind != "sub_categories":
        raise ValueError("Invalid master type.")
    if not name: raise ValueError("Name is required.")
    if not code or not code.strip(): raise ValueError("Code is required.")
    code = code.strip().upper()
    with get_conn() as c:
        if kind == "sub_categories":
            old = c.execute("SELECT * FROM sub_categories WHERE id=?", (row_id,)).fetchone()
            if not old: raise ValueError("Record not found.")
            pid = int(parent_id) if parent_id else old["parent_id"]
            c.execute(
                "UPDATE sub_categories SET name=?,code=?,parent_id=?,active=?,updated_at=?,modified_by=? WHERE id=?",
                (name, code, pid, int(active), now(), _actor_name(actor), row_id))
        else:
            old = c.execute(f"SELECT * FROM {kind} WHERE id=?", (row_id,)).fetchone()
            if not old: raise ValueError("Record not found.")
            c.execute(
                f"UPDATE {kind} SET name=?,code=?,active=?,updated_at=?,modified_by=? WHERE id=?",
                (name, code, int(active), now(), _actor_name(actor), row_id))
        _audit(c, actor, kind, row_id, "update",
               old=dict(old), new={"name": name, "code": code, "active": active})

@_mongo_api
def deactivate_master(kind, row_id, actor):
    table = kind if kind in _MASTER_KINDS else "sub_categories"
    with get_conn() as c:
        c.execute(f"UPDATE {table} SET active=0,updated_at=?,modified_by=? WHERE id=?",
                  (now(), _actor_name(actor), row_id))
        _audit(c, actor, kind, row_id, "deactivate")

def _master(c, kind, row_id):
    return c.execute(f"SELECT * FROM {kind} WHERE id=? AND active=1", (row_id,)).fetchone()


# ── Inventory ─────────────────────────────────────────────────────────────────

@_mongo_api
def preview_variants(item_name, model_name, category_id, sub_category_id, brand_id, grade_id,
                     colour_names, quantity, actor):
    with get_conn() as c:
        if not str(model_name or "").strip():
            raise ValueError("Model name is required.")
        if not grade_id:
            raise ValueError("Grade is required.")
        if not colour_names:
            raise ValueError("Select at least one colour.")
        cat     = _master(c, "categories", category_id)
        brand   = _master(c, "brands", brand_id)
        grade   = _master(c, "grades", grade_id) if grade_id else None
        sub_cat = None
        if sub_category_id:
            sub_cat = c.execute(
                "SELECT * FROM sub_categories WHERE id=? AND active=1", (sub_category_id,)
            ).fetchone()
        if not cat or not brand:
            raise ValueError("Select an active category and brand.")
        if grade_id and not grade:
            raise ValueError("Selected grade is inactive.")
        if not item_name.strip():
            raise ValueError("Item name is required.")

        colour_rows = []
        for cname in sorted(set(colour_names), key=lambda x: x.casefold()):
            r = c.execute("SELECT * FROM colours WHERE name=? COLLATE NOCASE AND active=1", (cname,)).fetchone()
            if not r: raise ValueError(f"Colour '{cname}' is not active.")
            colour_rows.append(dict(r))

        colour_rows.sort(key=lambda r: r["name"].casefold())
        selected_names = [r["name"] for r in colour_rows]
        combined_code  = "".join(re.sub(r"\s+", "", r["code"]).upper() for r in colour_rows)
        abbr = [dict(r) for r in c.execute(
            "SELECT name,code,priority FROM abbreviations WHERE active=1 ORDER BY priority DESC, length(name) DESC"
        )]

        sku_category_code = sub_cat["code"] if sub_cat else cat["code"]
        sku = generate_sku(sku_category_code, brand["code"], item_name, model_name,
                           grade["code"] if grade else "", combined_code, abbr)
        product_handle = generate_product_handle(sku_category_code, brand["code"],
                                                  item_name, model_name, abbr)

        existing = c.execute("SELECT * FROM inventory WHERE sku=? COLLATE NOCASE", (sku,)).fetchone()
        action   = "SKU exists — add to current stock" if existing else "New SKU — create inventory record"
        conflict = False
        if existing:
            existing_colours = json.loads(existing["colours_json"] or "[]")
            same = (
                existing["item_name"].casefold() == item_name.casefold()
                and (existing["model_name"] or "").casefold() == (model_name or "").casefold()
                and existing["category_id"] == category_id
                and existing["brand_id"]    == brand_id
                and existing["grade_id"]    == grade_id
                and existing["colour_code"] == combined_code
                and sorted(existing_colours, key=str.casefold) == sorted(selected_names, key=str.casefold)
            )
            if not same:
                conflict = True
                action = "BLOCKED — SKU attribute conflict"

        return [{
            "sku": sku,
            "product_handle": product_handle,
            "colours": ", ".join(selected_names) if selected_names else "—",
            "colour_code": combined_code or "—",
            "quantity_to_add": int(quantity),
            "current_quantity": int(existing["quantity"]) if existing else 0,
            "projected_quantity": int(existing["quantity"]) + int(quantity) if existing else int(quantity),
            "action": action,
            "conflict": conflict,
            "selected_colours": selected_names,
            "existing_id": int(existing["id"]) if existing else None,
        }]

@_mongo_api
def preview_variants_batch(item_name, model_name, category_id, sub_category_id, brand_id, variants, actor):
    return [preview_variants(item_name, model_name, category_id, sub_category_id, brand_id,
                             row.get("grade_id"), row.get("selected_colours", []),
                             row.get("quantity", 1), actor)[0] for row in variants]

@_mongo_api
def save_inventory_variants(draft, actor):
    if not str(draft.get("model_name") or "").strip():
        raise ValueError("Model name is required.")
    messages = []
    with get_conn() as c:
        for v in draft["variants"]:
            if not v.get("grade_id", draft.get("grade_id")):
                raise ValueError(f"Variant {v.get('sku', '')}: grade is required.")
            if not v.get("selected_colours"):
                raise ValueError(f"Variant {v.get('sku', '')}: select at least one colour.")
            if v["conflict"]:
                raise ValueError(f"SKU {v['sku']} conflicts with an existing record.")
            existing     = c.execute("SELECT * FROM inventory WHERE sku=? COLLATE NOCASE", (v["sku"],)).fetchone()
            cc_value     = v["colour_code"] if v["colour_code"] != "—" else ""
            colour_names = v.get("selected_colours", [])
            # Per-variant fields (fall back to draft for backward compatibility)
            v_grade_id  = v.get("grade_id",       draft.get("grade_id"))
            v_qty       = v.get("quantity_to_add", draft.get("quantity", 1))
            v_mrp       = v.get("mrp",             draft.get("mrp"))
            v_purchase  = v.get("purchase_price",  draft.get("purchase_price"))
            v_selling   = v.get("selling_price",   draft.get("selling_price"))
            v_lot       = v.get("lot_number",      draft.get("lot_number"))
            v_osp       = v.get("osp",             draft.get("osp"))
            if existing:
                existing_colours = json.loads(existing["colours_json"] or "[]")
                same = (
                    existing["item_name"].casefold() == draft["item_name"].casefold()
                    and (existing["model_name"] or "").casefold() == draft["model_name"].casefold()
                    and existing["category_id"] == draft["category_id"]
                    and existing["brand_id"]    == draft["brand_id"]
                    and existing["grade_id"]    == v_grade_id
                    and existing["colour_code"] == cc_value
                    and sorted(existing_colours, key=str.casefold) == sorted(colour_names, key=str.casefold)
                )
                if not same:
                    raise ValueError(f"SKU {v['sku']} now conflicts with a different product.")
                oldq = existing["quantity"]
                # A top-up on an already-synced variant flips only THAT variant to
                # "modified" so the product shows as needing a re-push. Variants not
                # yet synced keep their status (NULL/failed).
                new_status = "modified" if existing["shopify_status"] == "synced" else existing["shopify_status"]
                c.execute("UPDATE inventory SET quantity=quantity+?,shopify_status=?,updated_at=?,modified_by=? WHERE id=?",
                          (v_qty, new_status, now(), _actor_name(actor), existing["id"]))
                _audit(c, actor, "inventory", existing["id"], "quantity_increase",
                       old={"quantity": oldq, "shopify_status": existing["shopify_status"]},
                       new={"quantity": oldq + v_qty, "sku": v["sku"], "shopify_status": new_status})
                messages.append(f"{v['sku']}: quantity increased from {oldq} to {oldq + v_qty}.")
            else:
                t = now()
                cur = c.execute("""
                    INSERT INTO inventory(
                      item_name,model_name,category_id,sub_category_id,brand_id,grade_id,
                      colour_code,colours_json,quantity,mrp,purchase_price,selling_price,sku,
                      lot_number,source_url,osp,capacity,capacity_unit,
                      amazon_asin,amazon_title,amazon_price,amazon_rating,amazon_reviews,
                      amazon_availability,description,amazon_about_this_item,
                      specifications_json,images_json,variant_image,product_handle,
                      hs_code,warehouse_location,shopify_category,shopify_category_id,
                      whats_in_the_box,weight_grams,weight_unit,
                      packed_length,packed_width,packed_height,
                      created_at,updated_at,created_by)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (draft["item_name"], draft["model_name"],
                     draft["category_id"], draft.get("sub_category_id"), draft["brand_id"], v_grade_id,
                     cc_value, json.dumps(colour_names),
                     v_qty, v_mrp, v_purchase, v_selling,
                     v["sku"], v_lot, draft.get("source_url"),
                     v_osp, draft.get("capacity"), draft.get("capacity_unit"),
                     draft.get("amazon_asin"), draft.get("amazon_title"), draft.get("amazon_price"),
                     draft.get("amazon_rating"), draft.get("amazon_reviews"), draft.get("amazon_availability"),
                     draft.get("description"), draft.get("amazon_about_this_item"),
                     json.dumps(draft.get("specifications", {}), ensure_ascii=False),
                     json.dumps(draft.get("images", []), ensure_ascii=False),
                     v.get("variant_image") or "",
                     v.get("product_handle") or draft.get("product_handle"),
                     v.get("hs_code") or None, v.get("warehouse_location") or None,
                     draft.get("shopify_category") or None, draft.get("shopify_category_id") or None,
                     draft.get("whats_in_the_box"), draft.get("weight_grams"), draft.get("weight_unit"),
                     draft.get("packed_length"), draft.get("packed_width"), draft.get("packed_height"),
                     t, t, _actor_name(actor)))
                _audit(c, actor, "inventory", cur.lastrowid, "create",
                       new={"sku": v["sku"], "quantity": v_qty, "colours": colour_names})
                messages.append(f"{v['sku']}: created for {', '.join(colour_names) if colour_names else 'no colour'} "
                                 f"with quantity {v_qty}.")
    return messages

@_mongo_api
def list_inventory():
    with get_conn() as c:
        return [dict(r) for r in c.execute("""
            SELECT i.*, c.name AS category, sc.name AS sub_category, b.name AS brand, g.name AS grade
            FROM inventory i
            JOIN  categories c  ON c.id  = i.category_id
            LEFT JOIN sub_categories sc ON sc.id = i.sub_category_id
            JOIN  brands b      ON b.id  = i.brand_id
            LEFT JOIN grades g  ON g.id  = i.grade_id
            ORDER BY i.updated_at DESC""")]

@_mongo_api
def inventory_page(filters=None, page=0, page_size=50):
    filters = filters or {}
    page, page_size = max(0, int(page)), max(1, min(int(page_size), 200))
    clauses, params = [], []
    if filters.get("search"):
        clauses.append("(i.sku LIKE ? OR i.item_name LIKE ? OR b.name LIKE ?)")
        q = "%" + str(filters["search"]) + "%"
        params.extend([q, q, q])
    for field, expression in (("grade", "g.name"), ("brand", "b.name")):
        if filters.get(field) and filters[field] != "All":
            clauses.append(f"{expression}=?")
            params.append(filters[field])
    status = filters.get("status")
    if status == "synced": clauses.append("i.shopify_status='synced'")
    elif status == "modified": clauses.append("i.shopify_status='modified'")
    elif status == "failed": clauses.append("i.shopify_status='failed'")
    elif status == "not_pushed": clauses.append("(i.shopify_status IS NULL OR i.shopify_status='')")
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    base = (" FROM inventory i JOIN categories c ON c.id=i.category_id "
            "LEFT JOIN sub_categories sc ON sc.id=i.sub_category_id "
            "JOIN brands b ON b.id=i.brand_id LEFT JOIN grades g ON g.id=i.grade_id")
    with get_conn() as c:
        total = c.execute("SELECT COUNT(*)" + base + where, params).fetchone()[0]
        rows = [dict(r) for r in c.execute("SELECT i.*,c.name AS category,sc.name AS sub_category,"
            "b.name AS brand,g.name AS grade" + base + where +
            " ORDER BY i.updated_at DESC,i.id DESC LIMIT ? OFFSET ?",
            params + [page_size, page * page_size])]
    return rows, int(total)

@_mongo_api
def inventory_browser(filters=None, view="variants", page=0, page_size=50, include_all=False):
    filters = filters or {}
    size, page = min(100, max(1, int(page_size))), max(0, int(page))
    clauses, params = [], []
    for key, column in (("category", "c.name"), ("sub_category", "sc.name"),
                        ("brand", "b.name"), ("grade", "g.name"), ("colour", "i.colour_code")):
        value = filters.get(key)
        if value not in (None, "", "All"):
            clauses.append(f"{column}=?"); params.append(value)
    if filters.get("search"):
        clauses.append("(i.sku LIKE ? OR i.item_name LIKE ? OR i.model_name LIKE ? OR b.name LIKE ?)")
        q = str(filters["search"]) + "%"
        params.extend([q, q, q, q])
    if filters.get("product_id") not in (None, "", "All"):
        clauses.append("COALESCE(NULLIF(i.product_handle,''),i.item_name)=?"); params.append(filters["product_id"])
    if filters.get("created_date") not in (None, "", "All"):
        clauses.append("i.created_at LIKE ?"); params.append(str(filters["created_date"]) + "%")
    if filters.get("source_url") == "Has URL": clauses.append("i.source_url IS NOT NULL AND TRIM(i.source_url)<>''")
    elif filters.get("source_url") == "No URL": clauses.append("(i.source_url IS NULL OR TRIM(i.source_url)='')")
    status = filters.get("shopify_status")
    if view == "variants" and status in ("synced", "modified", "failed"):
        clauses.append("i.shopify_status=?"); params.append(status)
    elif view == "variants" and status == "not_pushed": clauses.append("(i.shopify_status IS NULL OR i.shopify_status='')")
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    base = (" FROM inventory i JOIN categories c ON c.id=i.category_id "
            "LEFT JOIN sub_categories sc ON sc.id=i.sub_category_id "
            "JOIN brands b ON b.id=i.brand_id LEFT JOIN grades g ON g.id=i.grade_id")
    with get_conn() as c:
        metric = c.execute("SELECT COUNT(*) AS records,COALESCE(SUM(i.quantity),0) AS units,"
            "SUM(CASE WHEN i.quantity>0 THEN 1 ELSE 0 END) AS in_stock,"
            "SUM(CASE WHEN i.quantity=0 THEN 1 ELSE 0 END) AS out_stock" + base + where, params).fetchone()
        metrics = {k: int(metric[k] or 0) for k in ("records", "units", "in_stock", "out_stock")}
        if view == "products":
            grouped = ("SELECT COALESCE(NULLIF(i.product_handle,''),i.item_name) AS product_id,MIN(i.id) AS rep_id,"
                       "COUNT(*) AS variants,COALESCE(SUM(i.quantity),0) AS total_qty,"
                       "SUM(CASE WHEN i.shopify_status='synced' THEN 1 ELSE 0 END) AS synced,MAX(i.updated_at) AS last_updated" +
                       base + where + " GROUP BY COALESCE(NULLIF(i.product_handle,''),i.item_name)")
            want = filters.get("shopify_product_status")
            group_status = "CASE WHEN synced=variants THEN '✅ Sync' WHEN synced>0 THEN '◐ Modified' ELSE 'Not Sync' END"
            outer = f"SELECT * FROM ({grouped}) grouped"
            if want not in (None, "", "All"):
                outer += f" WHERE {group_status}=?"; params_page = params + [want]
            else: params_page = params
            total = int(c.execute("SELECT COUNT(*) AS n FROM (" + outer + ") counted", params_page).fetchone()["n"])
            groups = [dict(r) for r in c.execute(outer + " ORDER BY last_updated DESC,product_id LIMIT ? OFFSET ?",
                                                  params_page + [size, page * size])]
            ids = [r["rep_id"] for r in groups]
            if ids:
                marks = ",".join(["?"] * len(ids))
                records = [dict(r) for r in c.execute("SELECT i.*,c.name AS category,sc.name AS sub_category,b.name AS brand,g.name AS grade" + base +
                    f" WHERE i.id IN ({marks})", ids)]
                by_id = {r["id"]: r for r in records}
                rows = []
                for group in groups:
                    record = by_id.get(group["rep_id"], {})
                    record.update(product_id=group["product_id"], variants=group["variants"],
                        total_qty=group["total_qty"], product_status=("✅ Sync" if group["synced"] == group["variants"] else
                        ("◐ Modified" if group["synced"] else "Not Sync")))
                    rows.append(record)
            else: rows = []
        else:
            total = int(c.execute("SELECT COUNT(*) AS n" + base + where, params).fetchone()["n"])
            cols = "i.*,c.name AS category,sc.name AS sub_category,b.name AS brand,g.name AS grade" if include_all else (
                "i.id,i.product_handle,i.sku,i.item_name,i.model_name,i.category_id,i.sub_category_id,i.brand_id,i.grade_id,"
                "i.colour_code,i.colours_json,i.quantity,i.mrp,i.purchase_price,i.selling_price,i.osp,i.lot_number,"
                "i.variant_image,i.shopify_status,i.shopify_pushed_at,i.created_at,i.created_by,i.modified_by,i.updated_at,i.source_url,"
                "c.name AS category,sc.name AS sub_category,b.name AS brand,g.name AS grade")
            rows = [dict(r) for r in c.execute("SELECT " + cols + base + where +
                " ORDER BY i.updated_at DESC,i.id DESC LIMIT ? OFFSET ?", params + [size, page * size])]
    return rows, total, metrics

@_mongo_api
def inventory_filter_options():
    with get_conn() as c:
        dates = [r[0] for r in c.execute("SELECT DISTINCT SUBSTR(created_at,1,10) FROM inventory WHERE created_at IS NOT NULL ORDER BY 1 DESC")]
        colours = [r[0] for r in c.execute("SELECT DISTINCT colour_code FROM inventory WHERE colour_code IS NOT NULL AND colour_code<>'' ORDER BY 1")]
    return {"dates": dates, "colours": colours}

@_mongo_api
def inventory_for_products(handles=None, row_ids=None, item_names=None):
    handles, row_ids, item_names = list(handles or []), [int(v) for v in (row_ids or [])], list(item_names or [])
    clauses, params = [], []
    if handles:
        clauses.append("i.product_handle IN (" + ",".join(["?"] * len(handles)) + ")")
        params.extend(handles)
    if row_ids:
        clauses.append("i.id IN (" + ",".join(["?"] * len(row_ids)) + ")")
        params.extend(row_ids)
    if item_names:
        clauses.append("(i.item_name IN (" + ",".join(["?"] * len(item_names)) + ") AND (i.product_handle IS NULL OR i.product_handle=''))")
        params.extend(item_names)
    if not clauses:
        return []
    with get_conn() as c:
        return [dict(r) for r in c.execute("SELECT i.*,c.name AS category,sc.name AS sub_category,"
            "b.name AS brand,g.name AS grade FROM inventory i JOIN categories c ON c.id=i.category_id "
            "LEFT JOIN sub_categories sc ON sc.id=i.sub_category_id JOIN brands b ON b.id=i.brand_id "
            "LEFT JOIN grades g ON g.id=i.grade_id WHERE " + " OR ".join(clauses) + " ORDER BY i.id", params)]

@_mongo_api
def dashboard_inventory():
    """Load only the fields needed by the dashboard summary and recent rows."""
    with get_conn() as c:
        return [dict(r) for r in c.execute("""
            SELECT i.id,i.sku,i.item_name,i.product_handle,i.created_at,i.updated_at,
                   i.created_by,i.modified_by,i.quantity,i.selling_price,
                   c.name AS category, sc.name AS sub_category, b.name AS brand
            FROM inventory i
            JOIN categories c ON c.id=i.category_id
            LEFT JOIN sub_categories sc ON sc.id=i.sub_category_id
            JOIN brands b ON b.id=i.brand_id
            ORDER BY i.updated_at DESC""")]

@_mongo_api
def dashboard_summary(report_user="All users"):
    with get_conn() as c:
        where = " WHERE i.created_by=?" if report_user != "All users" else ""
        params = (report_user,) if where else ()
        row = c.execute("SELECT COUNT(*) AS records, COALESCE(SUM(quantity),0) AS units, "
                        "COUNT(DISTINCT sku) AS unique_skus, SUM(CASE WHEN quantity=0 THEN 1 ELSE 0 END) AS zero_stock "
                        "FROM inventory i" + where, params).fetchone()
        recent = [dict(r) for r in c.execute("SELECT i.sku,i.item_name,b.name AS brand,sc.name AS sub_category, "
            "c.name AS category,i.quantity,i.selling_price,i.created_by,i.modified_by,i.updated_at "
            "FROM inventory i JOIN categories c ON c.id=i.category_id LEFT JOIN sub_categories sc ON sc.id=i.sub_category_id "
            "JOIN brands b ON b.id=i.brand_id" + where + " ORDER BY i.updated_at DESC LIMIT 10", params)]
        local_today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        day_start = datetime.combine(local_today, datetime.min.time(), ZoneInfo("Asia/Kolkata")).astimezone(timezone.utc).isoformat(timespec="seconds")
        day_end = (datetime.fromisoformat(day_start) + timedelta(days=1)).isoformat(timespec="seconds")
        today_rows = c.execute("SELECT product_handle,id FROM inventory WHERE created_at>=? AND created_at<?" +
                               (" AND created_by=?" if where else ""),
                               (day_start, day_end, report_user) if where else (day_start, day_end)).fetchall()
        product_keys = {(r["product_handle"] or f"inventory:{r['id']}") for r in today_rows}
        return {"records": int(row["records"] or 0), "units": int(row["units"] or 0),
                "unique_skus": int(row["unique_skus"] or 0), "zero_stock": int(row["zero_stock"] or 0),
                "products_today": len(product_keys), "recent": recent}

@_mongo_api
def get_inventory_by_id(row_id):
    with get_conn() as c:
        row = c.execute("""
            SELECT i.*, c.name AS category, sc.name AS sub_category,
                   b.name AS brand, g.name AS grade
            FROM inventory i
            JOIN  categories c  ON c.id  = i.category_id
            LEFT JOIN sub_categories sc ON sc.id = i.sub_category_id
            JOIN  brands b      ON b.id  = i.brand_id
            LEFT JOIN grades g  ON g.id  = i.grade_id
            WHERE i.id = ?""", (row_id,)).fetchone()
        if not row: raise ValueError("Inventory record not found.")
        return dict(row)

@_mongo_api
def update_variant_details(row_id, changes, actor):
    """Update variant details, including attributes that determine its SKU."""
    allowed = ("quantity", "mrp", "purchase_price", "selling_price", "osp", "lot_number", "variant_image")
    with get_conn() as c:
        # Streamlit may reuse its cached DB initializer after an in-place code
        # update. Apply this additive migration here as well so an already
        # running SQLite/MySQL process can edit variants without a restart.
        if "shopify_previous_sku" not in _table_columns(c, "inventory"):
            c.execute("ALTER TABLE inventory ADD COLUMN shopify_previous_sku VARCHAR(255) NULL")
        row = c.execute("SELECT * FROM inventory WHERE id=?", (row_id,)).fetchone()
        if not row:
            raise ValueError("Inventory record not found.")
        old = dict(row)
        vals = {key: changes.get(key, row[key]) for key in allowed}
        if int(vals["quantity"]) < 0:
            raise ValueError("Quantity cannot be negative.")
        values = {**vals, "quantity": int(vals["quantity"])}
        sku = row["sku"]
        if "grade_id" in changes or "colour_names" in changes:
            grade_id = changes.get("grade_id", row["grade_id"])
            grade_id = int(grade_id) if grade_id not in (None, "") else None
            if not grade_id:
                raise ValueError("Grade is required.")
            try:
                old_colours = json.loads(row["colours_json"] or "[]")
            except (TypeError, ValueError):
                old_colours = []
            colour_names = changes.get("colour_names", old_colours) or []
            colour_names = sorted({str(name).strip() for name in colour_names if str(name).strip()}, key=str.casefold)
            if not colour_names:
                raise ValueError("Select at least one colour.")
            if grade_id != row["grade_id"] or sorted(old_colours, key=str.casefold) != colour_names:
                grade = _master(c, "grades", grade_id) if grade_id else None
                if grade_id and not grade:
                    raise ValueError("Selected grade is inactive or unavailable.")
                colours = []
                for name in colour_names:
                    colour = c.execute("SELECT name,code FROM colours WHERE active=1 AND name=? COLLATE NOCASE", (name,)).fetchone()
                    if not colour:
                        raise ValueError(f"Colour '{name}' is inactive or unavailable.")
                    colours.append(dict(colour))
                colours.sort(key=lambda item: item["name"].casefold())
                category = _master(c, "categories", row["category_id"])
                subcategory = _master(c, "sub_categories", row["sub_category_id"]) if row["sub_category_id"] else None
                brand = _master(c, "brands", row["brand_id"])
                if not category or not brand:
                    raise ValueError("The variant category or brand is no longer available.")
                abbreviation_rows = c.execute(
                    "SELECT name,code,priority FROM abbreviations WHERE active=1 ORDER BY priority DESC,length(name) DESC"
                ).fetchall()
                colour_code_value = "".join(re.sub(r"\s+", "", color["code"]).upper() for color in colours)
                sku = generate_sku((subcategory or category)["code"], brand["code"], row["item_name"],
                    row["model_name"], grade["code"] if grade else "", colour_code_value,
                    [dict(item) for item in abbreviation_rows])
                duplicate = c.execute("SELECT id FROM inventory WHERE sku=? COLLATE NOCASE AND id<>?", (sku, row_id)).fetchone()
                if duplicate:
                    raise ValueError(f"SKU {sku} is already assigned to another inventory variant.")
                values.update({"grade_id": grade_id, "colour_code": colour_code_value,
                               "colours_json": json.dumps([color["name"] for color in colours]), "sku": sku})
        sku_changed = sku != row["sku"]
        previous_sku = row["shopify_previous_sku"]
        if sku_changed and previous_sku and sku.casefold() == str(previous_sku).casefold():
            previous_sku = None
        elif sku_changed and row["shopify_pushed_at"]:
            previous_sku = previous_sku or row["sku"]
        status = "modified" if row["shopify_status"] == "synced" or sku_changed else row["shopify_status"]
        values.update({"sku": sku, "shopify_previous_sku": previous_sku, "shopify_status": status,
                       "updated_at": now(), "modified_by": _actor_name(actor)})
        assignments = ",".join(f"{key}=?" for key in values)
        c.execute(f"UPDATE inventory SET {assignments} WHERE id=?", (*values.values(), row_id))
        _audit(c, actor, "inventory", row_id, "update_variant_details", old=old, new=values)
        return sku

@_mongo_api
def get_product_by_handle(product_handle):
    """Return the first existing inventory row for a product handle (product-level
    content is shared across its variants), or None if the product is new."""
    if not product_handle:
        return None
    with get_conn() as c:
        row = c.execute(
            "SELECT * FROM inventory WHERE product_handle = ? COLLATE NOCASE "
            "ORDER BY id LIMIT 1", (product_handle,)
        ).fetchone()
        return dict(row) if row else None


# ── Shopify taxonomy (synced leaf categories for the dropdown) ──────────────────

@_mongo_api
def replace_taxonomy(rows):
    """Replace the stored Shopify taxonomy leaves with a fresh sync."""
    with get_conn() as c:
        c.execute("DELETE FROM taxonomy_categories")
        c.executemany(
            "INSERT OR REPLACE INTO taxonomy_categories(gid,name,full_name) VALUES(?,?,?)",
            [(r["gid"], r["name"], r["full_name"]) for r in rows if r.get("gid")],
        )

@_mongo_api
def list_taxonomy_leaves():
    with get_conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT gid,name,full_name FROM taxonomy_categories ORDER BY name COLLATE NOCASE")]

@_mongo_api
def taxonomy_count():
    with get_conn() as c:
        return c.execute("SELECT COUNT(*) FROM taxonomy_categories").fetchone()[0]

@_mongo_api
def search_taxonomy(query, limit=50):
    """Server-side search of stored Shopify leaf categories by name or full path.
    Returns up to `limit` matches, leaf-name matches first."""
    q = (query or "").strip()
    if not q:
        return []
    like = f"%{q}%"
    starts = f"{q}%"
    with get_conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT gid, name, full_name FROM taxonomy_categories "
            "WHERE name LIKE ? COLLATE NOCASE OR full_name LIKE ? COLLATE NOCASE "
            "ORDER BY (name LIKE ? COLLATE NOCASE) DESC, LENGTH(full_name), name COLLATE NOCASE "
            "LIMIT ?",
            (like, like, starts, limit))]

@_mongo_api
def update_inventory(row_id, changes, actor):
    with get_conn() as c:
        row = c.execute("SELECT * FROM inventory WHERE id=?", (row_id,)).fetchone()
        if not row: raise ValueError("Inventory record not found.")
        old  = dict(row)
        specs  = changes.get("specifications", json.loads(row["specifications_json"] or "{}"))
        images = changes.get("images",         json.loads(row["images_json"]         or "[]"))
        c.execute("""
            UPDATE inventory
            SET item_name=?,model_name=?,quantity=?,mrp=?,purchase_price=?,selling_price=?,
                lot_number=?,source_url=?,osp=?,capacity=?,capacity_unit=?,
                amazon_asin=?,amazon_title=?,amazon_price=?,amazon_rating=?,amazon_reviews=?,
                amazon_availability=?,description=?,amazon_about_this_item=?,
                specifications_json=?,images_json=?,variant_image=?,
                whats_in_the_box=?,weight_grams=?,weight_unit=?,
                packed_length=?,packed_width=?,packed_height=?,
                updated_at=?,modified_by=?
            WHERE id=?""",
            (changes["item_name"], changes["model_name"],
             changes["quantity"], changes["mrp"], changes["purchase_price"], changes["selling_price"],
             changes.get("lot_number",  row["lot_number"]),
             changes.get("source_url",  row["source_url"]),
             changes.get("osp",         row["osp"]),
             changes.get("capacity",    row["capacity"]),
             changes.get("capacity_unit", row["capacity_unit"]),
             changes.get("amazon_asin",  row["amazon_asin"]),
             changes.get("amazon_title", row["amazon_title"]),
             changes.get("amazon_price", row["amazon_price"]),
             changes.get("amazon_rating", row["amazon_rating"]),
             changes.get("amazon_reviews", row["amazon_reviews"]),
             changes.get("amazon_availability", row["amazon_availability"]),
             changes.get("description",            row["description"]),
             changes.get("amazon_about_this_item", row["amazon_about_this_item"]),
             json.dumps(specs,   ensure_ascii=False),
             json.dumps(images,  ensure_ascii=False),
             changes.get("variant_image", row.get("variant_image", "")),
             changes.get("whats_in_the_box", row.get("whats_in_the_box")),
             changes.get("weight_grams",     row.get("weight_grams")),
             changes.get("weight_unit",      row.get("weight_unit")),
             changes.get("packed_length",    row.get("packed_length")),
             changes.get("packed_width",     row.get("packed_width")),
             changes.get("packed_height",    row.get("packed_height")),
             now(), _actor_name(actor), row_id))
        _audit(c, actor, "inventory", row_id, "update", old=old, new=changes)


@_mongo_api
def update_product_content(row_ids, changes, actor):
    """Update product-level content shared across every variant of a product.

    Description, About this item, What's inside the box, Specifications and the
    source URL are the same for all variants, so they are written to every
    inventory row that belongs to the product.
    """
    if not str(changes.get("model_name") or "").strip():
        raise ValueError("Model name is required.")
    if not row_ids:
        return
    # When specifications are edited, re-derive weight & packed dimensions from them.
    phys = {}
    if changes.get("specifications") is not None:
        phys = extract_physical_from_specs(changes["specifications"])
    with get_conn() as c:
        for rid in row_ids:
            row = c.execute("SELECT * FROM inventory WHERE id=?", (rid,)).fetchone()
            if not row:
                continue
            specs = changes.get("specifications")
            specs_json = (json.dumps(specs, ensure_ascii=False)
                          if specs is not None else row["specifications_json"])

            def _phys_or_row(key):
                if changes.get(key) is not None:
                    return changes[key]
                if phys.get(key) is not None:
                    return phys[key]
                return row[key]

            c.execute("""
                UPDATE inventory
                SET model_name=?, capacity=?, capacity_unit=?,
                    description=?, amazon_about_this_item=?, whats_in_the_box=?,
                    specifications_json=?, source_url=?, shopify_category=?,
                    weight_grams=?, weight_unit=?,
                    packed_length=?, packed_width=?, packed_height=?,
                    updated_at=?, modified_by=?
                WHERE id=?""",
                (changes.get("model_name",             row["model_name"]),
                 changes.get("capacity",               row["capacity"]),
                 changes.get("capacity_unit",          row["capacity_unit"]),
                 changes.get("description",            row["description"]),
                 changes.get("amazon_about_this_item", row["amazon_about_this_item"]),
                 changes.get("whats_in_the_box",       row["whats_in_the_box"]),
                 specs_json,
                 changes.get("source_url",             row["source_url"]),
                 changes.get("shopify_category",        row["shopify_category"]),
                 _phys_or_row("weight_grams"),  _phys_or_row("weight_unit"),
                 _phys_or_row("packed_length"), _phys_or_row("packed_width"),
                 _phys_or_row("packed_height"),
                 now(), _actor_name(actor), rid))
            _audit(c, actor, "inventory", rid, "update_content", new=changes)


# ── Audit ─────────────────────────────────────────────────────────────────────

@_mongo_api
def audit_rows(limit=100, offset=0):
    with get_conn() as c:
        total = c.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        rows  = [dict(r) for r in c.execute(
            "SELECT id,username,entity_type,entity_id,action,old_value,new_value,created_at,created_by "
            "FROM audit_log ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset)
        )]
        return rows, total


# ── Bulk import ───────────────────────────────────────────────────────────────

@_mongo_api
def bulk_add_master(kind, records, actor):
    if kind not in _MASTER_KINDS:
        raise ValueError("Bulk import is not supported for sub-categories (use the form instead).")
    results = []
    seen_names, seen_codes = set(), set()
    with get_conn() as c:
        for row_num, record in enumerate(records, start=2):
            name = str(record.get("name", "") or "").strip()
            code = str(record.get("code", "") or "").strip().upper()
            if not name or not code:
                results.append({"row": row_num, "name": name, "status": "Skipped",
                                 "detail": "Both name and code are required."})
                continue
            nk, ck = name.casefold(), code.casefold()
            if nk in seen_names:
                results.append({"row": row_num, "name": name, "status": "Skipped",
                                 "detail": "Duplicate name within CSV."})
                continue
            if ck in seen_codes:
                results.append({"row": row_num, "name": name, "status": "Skipped",
                                 "detail": "Duplicate code within CSV."})
                continue
            seen_names.add(nk); seen_codes.add(ck)
            if c.execute(f"SELECT 1 FROM {kind} WHERE name=? COLLATE NOCASE", (name,)).fetchone():
                results.append({"row": row_num, "name": name, "status": "Skipped",
                                 "detail": "Name already exists."})
                continue
            if kind != "abbreviations" and c.execute(f"SELECT 1 FROM {kind} WHERE code=? COLLATE NOCASE", (code,)).fetchone():
                results.append({"row": row_num, "name": name, "status": "Skipped",
                                 "detail": "Code already exists."})
                continue
            t = now()
            if kind == "abbreviations":
                cur = c.execute(
                    "INSERT INTO abbreviations(name,code,priority,active,created_at,updated_at,created_by) VALUES(?,?,0,1,?,?,?)",
                    (name, code, t, t, _actor_name(actor)))
            else:
                cur = c.execute(
                    f"INSERT INTO {kind}(name,code,active,created_at,updated_at,created_by) VALUES(?,?,1,?,?,?)",
                    (name, code, t, t, _actor_name(actor)))
            _audit(c, actor, kind, cur.lastrowid, "bulk_create", new={"name": name, "code": code})
            results.append({"row": row_num, "name": name, "status": "Imported", "detail": "Added successfully."})
    return results


@_mongo_api
def bulk_add_sub_categories(records, actor):
    """Bulk-insert sub-categories from CSV rows {parent, name, code}.

    Rows whose parent category name doesn't exist in the categories table
    are skipped with a clear reason — no silent data loss.
    """
    results = []
    seen = set()  # (parent_casefold, name_casefold) pairs seen so far in this CSV

    with get_conn() as c:
        # Build a lookup: category name (casefold) → id, using only active categories
        cat_map = {
            row["name"].casefold(): row["id"]
            for row in c.execute("SELECT id, name FROM categories WHERE active=1").fetchall()
        }

        for row_num, record in enumerate(records, start=2):
            parent = str(record.get("parent", "") or "").strip()
            name   = str(record.get("name",   "") or "").strip()
            code   = str(record.get("code",   "") or "").strip().upper()

            if not parent or not name or not code:
                results.append({"row": row_num, "parent": parent, "name": name,
                                 "status": "Skipped", "detail": "parent, name and code are all required."})
                continue

            parent_id = cat_map.get(parent.casefold())
            if parent_id is None:
                results.append({"row": row_num, "parent": parent, "name": name,
                                 "status": "Skipped", "detail": f"Parent category '{parent}' not found in categories table."})
                continue

            key = (parent.casefold(), name.casefold())
            if key in seen:
                results.append({"row": row_num, "parent": parent, "name": name,
                                 "status": "Skipped", "detail": "Duplicate (parent + name) within CSV."})
                continue
            seen.add(key)

            if c.execute("SELECT 1 FROM sub_categories WHERE name=? COLLATE NOCASE AND parent_id=?",
                         (name, parent_id)).fetchone():
                results.append({"row": row_num, "parent": parent, "name": name,
                                 "status": "Skipped", "detail": "Sub-category already exists under this parent."})
                continue

            if c.execute("SELECT 1 FROM sub_categories WHERE code=? COLLATE NOCASE",
                         (code,)).fetchone():
                results.append({"row": row_num, "parent": parent, "name": name,
                                 "status": "Skipped", "detail": f"Code '{code}' already exists."})
                continue

            t   = now()
            cur = c.execute(
                "INSERT INTO sub_categories(parent_id,name,code,active,created_at,updated_at,created_by) "
                "VALUES(?,?,?,1,?,?,?)",
                (parent_id, name, code, t, t, _actor_name(actor)),
            )
            _audit(c, actor, "sub_categories", cur.lastrowid, "bulk_create",
                   new={"parent": parent, "name": name, "code": code})
            results.append({"row": row_num, "parent": parent, "name": name,
                             "status": "Imported", "detail": "Added successfully."})

    return results


# ── Suggestions ───────────────────────────────────────────────────────────────

@_mongo_api
def inventory_suggestions(field, query=""):
    """Return distinct item/model names for autocomplete.
    When query is empty, returns all values (for client-side filtering).
    When query is provided, filters server-side."""
    if field not in ("item_name", "model_name"):
        raise ValueError("Unsupported suggestion field")
    with get_conn() as c:
        q = (query or "").strip()
        if q:
            return [r[0] for r in c.execute(
                f"SELECT DISTINCT {field} FROM inventory "
                f"WHERE TRIM(COALESCE({field},'')) <> '' AND {field} LIKE ? COLLATE NOCASE "
                f"ORDER BY {field} COLLATE NOCASE LIMIT 10",
                (f"%{q}%",)
            ).fetchall()]
        return [r[0] for r in c.execute(
            f"SELECT DISTINCT {field} FROM inventory "
            f"WHERE TRIM(COALESCE({field},'')) <> '' "
            f"ORDER BY {field} COLLATE NOCASE LIMIT 200"
        ).fetchall()]

@_mongo_api
def sku_exists(sku):
    with get_conn() as c:
        return c.execute(
            "SELECT 1 FROM inventory WHERE sku=? COLLATE NOCASE", (sku,)
        ).fetchone() is not None


@_mongo_api
def update_shopify_status(row_ids: list, status: str):
    """Set the Shopify status for the given rows (used for 'failed'). Successful
    syncs go through mark_synced(), which also advances shopify_synced_qty."""
    if not row_ids:
        return
    with get_conn() as c:
        if status == "synced":
            c.executemany(
                "UPDATE inventory SET shopify_status=?, shopify_pushed_at=?,shopify_previous_sku=NULL WHERE id=?",
                [(status, now(), rid) for rid in row_ids],
            )
        else:
            c.executemany(
                "UPDATE inventory SET shopify_status=?, shopify_pushed_at=? WHERE id=?",
                [(status, now(), rid) for rid in row_ids],
            )


@_mongo_api
def mark_synced(id_to_qty: dict):
    """Mark rows synced and advance shopify_synced_qty to the quantity that was
    actually pushed (snapshotted at push time), so future top-ups push only the
    new delta. Only call for variants whose Shopify inventory actually applied."""
    if not id_to_qty:
        return
    with get_conn() as c:
        c.executemany(
            "UPDATE inventory SET shopify_status='synced', shopify_pushed_at=?, "
            "shopify_synced_qty=?,shopify_previous_sku=NULL WHERE id=?",
            [(now(), int(q), int(rid)) for rid, q in id_to_qty.items()],
        )
