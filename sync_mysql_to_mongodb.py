#!/usr/bin/env python3
"""Upsert tables from the configured MySQL database into same-named MongoDB collections."""

import argparse
from pathlib import Path

import certifi
import pymysql
from pymongo import MongoClient, UpdateOne
from pymysql.cursors import DictCursor

from sync_sqlite_to_mongodb import get_mongodb_uri


# Business keys are used to find the matching MongoDB document when its _id
# differs from the MySQL primary key (for example, after an earlier SQLite sync).
# If no business-key match exists, the MySQL primary key becomes MongoDB _id.
IDENTITY_KEYS = {
    "users": ("username",),
    "categories": ("name", "code"),
    "sub_categories": ("name", "code"),
    "brands": ("name", "code"),
    "grades": ("name", "code"),
    "colours": ("name", "code"),
    "abbreviations": ("name", "code"),
    "inventory": ("sku",),
}


def upsert_key_description(table, primary_keys):
    identity_keys = IDENTITY_KEYS.get(table, ())
    if identity_keys:
        identity = " or ".join(identity_keys)
        if primary_keys:
            fallback = ", ".join(primary_keys)
            return (
                f"{identity}; fallback MongoDB _id from MySQL primary key ({fallback}); "
                "if that _id belongs to a different document, use a namespaced MySQL _id"
            )
        return f"{identity}; no MySQL primary key fallback"
    if primary_keys:
        return f"MongoDB _id from MySQL primary key ({', '.join(primary_keys)})"
    if table == "schema_version":
        return "MongoDB _id='singleton' (logical singleton row)"
    return "ERROR: no business key or MySQL primary key"


def parse_args():
    parser = argparse.ArgumentParser(
        description="Upsert all tables from the MySQL instance configured in secrets.toml into MongoDB."
    )
    parser.add_argument("--mongo-database", required=True, help="MongoDB destination database")
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--dry-run", action="store_true", help="List source row counts only")
    parser.add_argument(
        "--check-connections",
        action="store_true",
        help="Test MySQL and MongoDB connections without changing data",
    )
    return parser.parse_args()


def load_mysql_config():
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib

    secrets_path = Path(__file__).resolve().parent / ".streamlit" / "secrets.toml"
    try:
        secrets = tomllib.loads(secrets_path.read_text(encoding="utf-8"))
    except Exception:
        raise SystemExit("Could not parse .streamlit/secrets.toml for MySQL credentials.") from None
    values = secrets.get("mysql", {})
    config = {
        "host": values.get("host", ""),
        "port": int(values.get("port", 3306)),
        "user": values.get("username", ""),
        "password": values.get("password", ""),
        "database": values.get("database", ""),
        "charset": "utf8mb4",
        "cursorclass": DictCursor,
        "connect_timeout": 10,
        "read_timeout": 60,
        "write_timeout": 60,
        "autocommit": True,
    }
    missing = [key for key in ("host", "user", "password", "database") if not config[key]]
    if missing:
        raise SystemExit(
            "Configure MySQL " + ", ".join(missing) + " in [mysql] in .streamlit/secrets.toml."
        )
    return config


def mysql_tables(cursor):
    cursor.execute("SHOW TABLES")
    return [next(iter(row.values())) for row in cursor.fetchall()]


def primary_key_columns(cursor, table):
    cursor.execute(f"SHOW KEYS FROM `{table}` WHERE Key_name='PRIMARY'")
    keys = list(cursor.fetchall())
    keys.sort(key=lambda row: row["Seq_in_index"])
    return [row["Column_name"] for row in keys]


def normalize(value):
    return str(value).strip().casefold() if value is not None else None


def id_lookup_key(value):
    """Make MongoDB scalar or compound _id values usable as Python map keys."""
    if isinstance(value, dict):
        return ("dict", tuple((key, id_lookup_key(item)) for key, item in value.items()))
    if isinstance(value, (list, tuple)):
        return (type(value).__name__, tuple(id_lookup_key(item) for item in value))
    return (type(value).__name__, value)


def namespaced_mysql_id(table, source_id):
    """Avoid overwriting an unrelated Mongo document with the same SQL primary key."""
    return {"_sync_source": "mysql", "_sync_table": table, "_sync_primary_key": source_id}


def mongo_id_for(table, row, primary_keys, existing_by_identity, existing_by_id):
    if len(primary_keys) == 1:
        source_id = row[primary_keys[0]]
    elif primary_keys:
        source_id = {key: row[key] for key in primary_keys}
    elif table == "schema_version":
        source_id = "singleton"
    else:
        raise RuntimeError(f"Table {table!r} has no primary key and no stable document ID rule.")

    # MongoDB permits compound document values for _id, but Python dicts are
    # unhashable. Keep a canonical lookup key and retain the original _id value.
    matched_ids = {}
    for key in IDENTITY_KEYS.get(table, ()):
        value = row.get(key)
        if value is not None:
            found = existing_by_identity.get((key, normalize(value)))
            if found is not None:
                matched_ids[id_lookup_key(found)] = found
    if len(matched_ids) > 1:
        raise RuntimeError(
            f"MongoDB identity conflict in {table!r}; name/code or other unique keys match different documents."
        )
    if matched_ids:
        return next(iter(matched_ids.values()))

    # Prefer an already-created namespaced document so reruns remain stable,
    # even if the original numeric _id collision is later removed.
    namespaced_id = namespaced_mysql_id(table, source_id)
    if id_lookup_key(namespaced_id) in existing_by_id:
        return namespaced_id

    source_id_key = id_lookup_key(source_id)
    if source_id_key in existing_by_id:
        existing = existing_by_id[source_id_key]
        for key in IDENTITY_KEYS.get(table, ()):
            source_value = row.get(key)
            existing_value = existing.get(key)
            if source_value is not None and normalize(source_value) != normalize(existing_value):
                # Preserve both records: the existing document keeps its _id,
                # while this SQL row receives a stable, namespaced _id.
                return namespaced_id
        return source_id
    return source_id


def main():
    args = parse_args()
    if args.batch_size < 1:
        raise SystemExit("--batch-size must be at least 1")

    mysql_config = load_mysql_config()
    print(
        f"Connecting to MySQL source: {mysql_config['host']}:{mysql_config['port']}/"
        f"{mysql_config['database']} as configured MySQL user..."
    )
    try:
        mysql = pymysql.connect(**mysql_config)
    except Exception as exc:
        raise SystemExit(
            f"Could not connect to source MySQL ({type(exc).__name__}: {exc}). "
            "Check the endpoint, database name, credentials, and RDS security-group access."
        ) from None
    mongo = None
    try:
        if args.check_connections:
            print(f"Connecting to MongoDB database: {args.mongo_database}...")
            try:
                mongo = MongoClient(
                    get_mongodb_uri(),
                    tlsCAFile=certifi.where(),
                    serverSelectionTimeoutMS=15000,
                )
                mongo.admin.command("ping")
            except Exception as exc:
                raise SystemExit(
                    f"MySQL connection succeeded, but MongoDB connection failed "
                    f"({type(exc).__name__}: {exc}). Check [mongodb].uri, MongoDB "
                    "network access/IP allowlist, and destination database access."
                ) from None
            print("MySQL connection: OK")
            print("MongoDB connection: OK")
            print("Connection check only; no records were read or changed.")
            return

        with mysql.cursor() as source_cursor:
            tables = mysql_tables(source_cursor)
            if not tables:
                raise SystemExit("No tables found in the configured MySQL database.")
            if args.dry_run:
                print(f"MySQL source: {mysql_config['host']}/{mysql_config['database']}")
                for table in tables:
                    source_cursor.execute(f"SELECT COUNT(*) AS n FROM `{table}`")
                    row_count = source_cursor.fetchone()["n"]
                    primary_keys = primary_key_columns(source_cursor, table)
                    print(
                        f"  {table}: {row_count} rows; "
                        f"upsert match: {upsert_key_description(table, primary_keys)}"
                    )
                print("Dry run only; MongoDB was not contacted or changed.")
                return

            print(f"Connecting to MongoDB database: {args.mongo_database}...")
            try:
                mongo = MongoClient(
                    get_mongodb_uri(),
                    tlsCAFile=certifi.where(),
                    serverSelectionTimeoutMS=15000,
                )
                mongo.admin.command("ping")
            except Exception as exc:
                raise SystemExit(
                    f"MySQL connection succeeded, but MongoDB connection failed "
                    f"({type(exc).__name__}: {exc}). Check [mongodb].uri, MongoDB "
                    "network access/IP allowlist, and destination database access."
                ) from None
            destination = mongo[args.mongo_database]
            collection_names = set(destination.list_collection_names())
            write_plans = []

            # Build every operation first. Key conflicts in a later table must
            # be found before any earlier table is written.
            for table in tables:
                primary_keys = primary_key_columns(source_cursor, table)
                key_description = upsert_key_description(table, primary_keys)
                if key_description.startswith("ERROR:"):
                    raise RuntimeError(
                        f"Table {table!r} has no usable upsert key. Add a primary key "
                        "or an explicit stable identity rule before syncing."
                    )
                collection = destination[table]

                identity_keys = IDENTITY_KEYS.get(table, ())
                projection = {"_id": 1}
                projection.update({key: 1 for key in identity_keys})
                existing_by_id = {}
                existing_by_identity = {}
                for existing in collection.find({}, projection):
                    existing_by_id[id_lookup_key(existing["_id"])] = existing
                    for key in identity_keys:
                        value = existing.get(key)
                        if value is not None:
                            existing_by_identity[(key, normalize(value))] = existing["_id"]

                source_cursor.execute(f"SELECT * FROM `{table}`")
                count = 0
                operation_batches = []
                while True:
                    rows = source_cursor.fetchmany(args.batch_size)
                    if not rows:
                        break
                    operations = []
                    for row in rows:
                        mongo_id = mongo_id_for(
                            table, row, primary_keys, existing_by_identity, existing_by_id
                        )
                        update = dict(row)
                        operations.append(
                            UpdateOne({"_id": mongo_id}, {"$set": update}, upsert=True)
                        )
                    operation_batches.append(operations)
                    count += len(operations)
                write_plans.append(
                    (table, collection, count, key_description, operation_batches)
                )

            print("Preflight complete; all table keys are safe. Applying upserts...")
            results = []
            for table, collection, count, key_description, operation_batches in write_plans:
                for operations in operation_batches:
                    collection.bulk_write(operations, ordered=False)
                if table not in collection_names and count == 0:
                    destination.create_collection(table)
                results.append((table, count, key_description))

            print(f"Synced MySQL database: {mysql_config['host']}/{mysql_config['database']}")
            print(f"MongoDB database: {args.mongo_database}")
            for table, count, key_description in results:
                print(
                    f"  {table}: {count} documents upserted; "
                    f"upsert match: {key_description}"
                )
            print("MongoDB-only documents were left in place.")
    finally:
        mysql.close()
        if mongo is not None:
            mongo.close()


if __name__ == "__main__":
    main()
