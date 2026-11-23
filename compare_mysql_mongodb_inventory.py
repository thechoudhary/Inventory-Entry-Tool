#!/usr/bin/env python3
"""Report inventory counts and MySQL inventory rows missing from MongoDB by SKU."""

import argparse
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import certifi
import pymysql
from pymongo import MongoClient, UpdateOne
from pymysql.cursors import DictCursor

from sync_sqlite_to_mongodb import get_mongodb_uri


def load_mysql_config():
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib

    secrets_path = Path(__file__).resolve().parent / ".streamlit" / "secrets.toml"
    try:
        settings = tomllib.loads(secrets_path.read_text(encoding="utf-8"))
        values = settings["mysql"]
    except Exception:
        raise SystemExit(
            "Could not read [mysql] settings from .streamlit/secrets.toml."
        ) from None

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
    }
    missing = [key for key in ("host", "user", "password", "database") if not config[key]]
    if missing:
        raise SystemExit(
            "Configure MySQL " + ", ".join(missing) + " in [mysql] in .streamlit/secrets.toml."
        )
    return config


def normalize_sku(value):
    return str(value).strip().casefold() if value is not None else None


def json_default(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def parse_args():
    parser = argparse.ArgumentParser(
        description=(
            "Read-only comparison of MySQL inventory and the same-named MongoDB collection."
        )
    )
    parser.add_argument(
        "--mongo-database", default="inventory", help="MongoDB database (default: inventory)"
    )
    parser.add_argument(
        "--sync-missing",
        action="store_true",
        help="Insert only MySQL inventory rows missing in MongoDB; never update existing documents",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    mysql_config = load_mysql_config()
    mysql = None
    mongo = None
    try:
        print(
            f"Reading MySQL inventory from {mysql_config['host']}/"
            f"{mysql_config['database']}..."
        )
        try:
            mysql = pymysql.connect(**mysql_config)
            with mysql.cursor() as cursor:
                cursor.execute("SELECT COUNT(*) AS total FROM `inventory`")
                mysql_count = cursor.fetchone()["total"]
                cursor.execute("SELECT * FROM `inventory`")
                mysql_rows = [dict(row) for row in cursor.fetchall()]
        except Exception as exc:
            raise SystemExit(
                f"MySQL inventory read failed ({type(exc).__name__}: {exc})."
            ) from None

        print(f"Reading MongoDB collection {args.mongo_database}.inventory...")
        try:
            mongo = MongoClient(
                get_mongodb_uri(),
                tlsCAFile=certifi.where(),
                serverSelectionTimeoutMS=15000,
            )
            mongo.admin.command("ping")
            collection = mongo[args.mongo_database]["inventory"]
            mongo_count = collection.count_documents({})
            mongo_docs = list(collection.find({}, {"sku": 1}))
            mongo_skus = {
                normalize_sku(doc.get("sku"))
                for doc in mongo_docs
                if doc.get("sku") is not None
            }
            mongo_ids_without_sku = {
                doc["_id"] for doc in mongo_docs if doc.get("sku") is None
            }
            mongo_docs_by_id = {doc["_id"]: doc for doc in mongo_docs}
        except Exception as exc:
            raise SystemExit(
                f"MongoDB inventory read failed ({type(exc).__name__}: {exc})."
            ) from None

        missing = []
        for row in mysql_rows:
            sku = normalize_sku(row.get("sku"))
            if sku is not None:
                if sku not in mongo_skus:
                    missing.append(row)
            elif row.get("id") not in mongo_ids_without_sku:
                missing.append(row)

        print(f"MySQL inventory row count: {mysql_count}")
        print(f"MongoDB inventory document count: {mongo_count}")
        print(f"MySQL inventory rows missing from MongoDB: {len(missing)}")
        print("Missing MySQL records (full rows):")
        # print(json.dumps(missing, ensure_ascii=False, indent=2, default=json_default))
        print("Comparison key: normalized SKU; rows with no SKU fall back to MySQL id vs MongoDB _id.")
        if args.sync_missing:
            collisions = [row["id"] for row in missing if row.get("id") in mongo_docs_by_id]
            if collisions:
                raise SystemExit(
                    "No records were written: MongoDB already contains document _id values "
                    f"that collide with missing MySQL inventory ids: {collisions[:20]}"
                )
            if missing:
                operations = [
                    UpdateOne({"_id": row["id"]}, {"$setOnInsert": row}, upsert=True)
                    for row in missing
                ]
                result = collection.bulk_write(operations, ordered=True)
                print(f"Missing records inserted: {result.upserted_count}")
            else:
                print("No missing inventory records to insert.")
            print(f"MongoDB inventory document count after sync: {collection.count_documents({})}")
            print("Only missing inventory records were inserted; existing MongoDB documents were not updated.")
        else:
            print("Read-only report; no records were changed.")
    finally:
        if mysql is not None:
            mysql.close()
        if mongo is not None:
            mongo.close()


if __name__ == "__main__":
    main()
