#!/usr/bin/env python3
"""Upsert all SQLite tables into MongoDB collections with the same names."""

import argparse
import json
import os
import sqlite3
from pathlib import Path

import certifi
from pymongo import MongoClient, UpdateOne


def quote_sqlite_identifier(value):
    return '"' + value.replace('"', '""') + '"'


def list_tables(connection):
    return [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def table_columns_and_primary_key(connection, table):
    info = connection.execute(
        f"PRAGMA table_info({quote_sqlite_identifier(table)})"
    ).fetchall()
    columns = [row[1] for row in info]
    primary_key = [row[1] for row in sorted(info, key=lambda r: r[5]) if row[5]]
    return columns, primary_key


def document_id(row, primary_key, rowid):
    if len(primary_key) == 1:
        return row[primary_key[0]]
    if primary_key:
        # MongoDB supports a document as _id; use ordered primary-key fields.
        return {key: row[key] for key in primary_key}
    if row.get("version") is not None:
        # schema_version is a logical singleton and has no SQL primary key.
        return "singleton"
    # rowid is stable for normal SQLite tables without a declared primary key.
    return rowid


def parse_args():
    parser = argparse.ArgumentParser(
        description="Upsert every table in a SQLite file into same-named MongoDB collections."
    )
    parser.add_argument(
        "--source",
        default=os.environ.get("SQLITE_PATH", "inventory.db"),
        help="SQLite file to read (default: SQLITE_PATH or inventory.db)",
    )
    parser.add_argument(
        "--database",
        help="MongoDB database to write to (required unless using --dry-run)",
    )
    parser.add_argument(
        "--batch-size", type=int, default=500,
        help="Documents per MongoDB bulk write (default: 500)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="List SQLite tables and row counts without connecting to MongoDB",
    )
    return parser.parse_args()


def get_mongodb_uri():
    uri = os.environ.get("MONGODB_URI", "").strip()
    if uri:
        return uri

    secrets_path = Path(__file__).resolve().parent / ".streamlit" / "secrets.toml"
    if not secrets_path.exists():
        raise SystemExit("Set MONGODB_URI or add [mongodb] uri to .streamlit/secrets.toml.")
    try:
        try:
            import tomllib
        except ModuleNotFoundError:  # Python 3.10
            import tomli as tomllib
        settings = tomllib.loads(secrets_path.read_text(encoding="utf-8"))
    except Exception:
        raise SystemExit(
            "Could not parse .streamlit/secrets.toml. Ensure it is valid TOML and the MongoDB URI is quoted."
        ) from None

    uri = (
        settings.get("mongodb", {}).get("uri", "")
        or settings.get("mongodb", {}).get("MONGODB_URI", "")
        or settings.get("MONGODB_URI", "")
        or settings.get("mysql", {}).get("MONGODB_URI", "")
    )
    if not isinstance(uri, str) or not uri.strip():
        raise SystemExit("Add [mongodb] uri to .streamlit/secrets.toml or set MONGODB_URI.")
    return uri.strip()


def main():
    args = parse_args()
    source = Path(args.source).expanduser().resolve()
    if not source.is_file():
        raise SystemExit(f"SQLite source file not found: {source}")
    if args.batch_size < 1:
        raise SystemExit("--batch-size must be at least 1")

    with sqlite3.connect(source) as local:
        local.row_factory = sqlite3.Row
        tables = list_tables(local)
        if not tables:
            raise SystemExit(f"No tables found in SQLite database: {source}")

        if args.dry_run:
            print(f"SQLite source: {source}")
            for table in tables:
                count = local.execute(
                    f"SELECT COUNT(*) FROM {quote_sqlite_identifier(table)}"
                ).fetchone()[0]
                print(f"  {table}: {count} rows")
            print("Dry run only; MongoDB was not contacted or changed.")
            return

        if not args.database:
            raise SystemExit("Pass --database with the MongoDB database name.")
        uri = get_mongodb_uri()

        client = MongoClient(
            uri,
            tlsCAFile=certifi.where(),
            serverSelectionTimeoutMS=15000,
        )
        try:
            client.admin.command("ping")
            mongo_db = client[args.database]
            synced = []

            for table in tables:
                collection = mongo_db[table]
                if table not in mongo_db.list_collection_names():
                    mongo_db.create_collection(table)

                columns, primary_key = table_columns_and_primary_key(local, table)
                qtable = quote_sqlite_identifier(table)
                selected_columns = ", ".join(quote_sqlite_identifier(c) for c in columns)
                local_cursor = local.execute(
                    f"SELECT rowid AS _sync_rowid, {selected_columns} FROM {qtable}"
                )

                count = 0
                while True:
                    rows = local_cursor.fetchmany(args.batch_size)
                    if not rows:
                        break
                    operations = []
                    for source_row in rows:
                        row = dict(source_row)
                        rowid = row.pop("_sync_rowid")
                        mongo_id = document_id(row, primary_key, rowid)
                        document = {"_id": mongo_id, **row}
                        update = {key: value for key, value in document.items() if key != "_id"}
                        operations.append(
                            UpdateOne({"_id": mongo_id}, {"$set": update}, upsert=True)
                        )
                    collection.bulk_write(operations, ordered=False)
                    count += len(operations)

                synced.append((table, count))

            print(f"Synced SQLite database: {source}")
            print(f"MongoDB database: {args.database}")
            for table, count in synced:
                print(f"  {table}: {count} documents upserted")
            print("MongoDB-only documents were left in place.")
        finally:
            client.close()


if __name__ == "__main__":
    main()
