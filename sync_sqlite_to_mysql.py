#!/usr/bin/env python3
"""Upsert every application table from a local SQLite DB into MySQL."""

import argparse
import os
import sqlite3
import sys
from pathlib import Path

import pymysql

import db


def parse_args():
    parser = argparse.ArgumentParser(
        description="Upsert all tables from the local SQLite inventory DB into MySQL."
    )
    parser.add_argument(
        "--source",
        default=os.environ.get("SQLITE_PATH", "inventory.db"),
        help="SQLite file to read (default: SQLITE_PATH or inventory.db)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Show source tables and row counts without writing."
    )
    return parser.parse_args()


def sqlite_tables(connection):
    return [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def mysql_columns(cursor, table):
    cursor.execute(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION",
        (table,),
    )
    return [row["COLUMN_NAME"] for row in cursor.fetchall()]


def mysql_primary_key(cursor, table):
    cursor.execute(
        "SELECT COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND CONSTRAINT_NAME='PRIMARY' "
        "ORDER BY ORDINAL_POSITION",
        (table,),
    )
    return {row["COLUMN_NAME"] for row in cursor.fetchall()}


def id_mappings(local, cursor, tables):
    """Map local IDs to existing MySQL IDs when unique names/SKUs already match."""
    identity = {
        "users": ("username",),
        "categories": ("name", "code"),
        "sub_categories": ("name", "code"),
        "brands": ("name", "code"),
        "grades": ("name", "code"),
        "colours": ("name", "code"),
        "abbreviations": ("name", "code"),
        "inventory": ("sku",),
    }
    mappings = {}
    for table, keys in identity.items():
        if table not in tables:
            continue
        remote_columns = set(mysql_columns(cursor, table))
        local_columns = {row["name"] for row in local.execute(f'PRAGMA table_info("{table}")')}
        keys = tuple(key for key in keys if key in remote_columns and key in local_columns)
        if not keys or "id" not in remote_columns or "id" not in local_columns:
            continue
        key_sql = ", ".join(f"`{key}`" for key in keys)
        cursor.execute(f"SELECT `id`, {key_sql} FROM `{table}`")
        remote_ids = {}
        for row in cursor.fetchall():
            for key in keys:
                if row[key] is not None:
                    remote_ids[(key, str(row[key]).casefold())] = row["id"]
        local_ids = {}
        local_key_sql = ", ".join(f'"{key}"' for key in keys)
        for row in local.execute(f'SELECT "id", {local_key_sql} FROM "{table}"'):
            remote_id = next(
                (remote_ids[(key, str(row[key]).casefold())]
                 for key in keys
                 if row[key] is not None and (key, str(row[key]).casefold()) in remote_ids),
                row["id"],
            )
            local_ids[row["id"]] = remote_id
        mappings[table] = local_ids
    return mappings


def remap_references(table, row, mappings):
    # If a row already exists online by its unique natural key, use its online
    # primary key in the upsert as well. Otherwise a different row occupying
    # the local numeric ID could trigger an ID collision and a second unique
    # key violation during ON DUPLICATE KEY UPDATE.
    if row.get("id") is not None:
        row["id"] = mappings.get(table, {}).get(row["id"], row["id"])
    refs = {
        "sub_categories": {"parent_id": "categories"},
        "inventory": {
            "category_id": "categories",
            "sub_category_id": "sub_categories",
            "brand_id": "brands",
            "grade_id": "grades",
        },
        "audit_log": {"user_id": "users"},
    }
    for column, referenced_table in refs.get(table, {}).items():
        value = row.get(column)
        if value is not None:
            row[column] = mappings.get(referenced_table, {}).get(value, value)
    return row


def main():
    args = parse_args()
    source = Path(args.source).expanduser().resolve()
    if not source.is_file():
        raise SystemExit(f"SQLite source file not found: {source}")

    with sqlite3.connect(source) as local:
        local.row_factory = sqlite3.Row
        tables = sqlite_tables(local)
        if not tables:
            raise SystemExit(f"No tables found in SQLite database: {source}")

        if args.dry_run:
            print(f"Source: {source}")
            for table in tables:
                count = local.execute(f' SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                print(f"  {table}: {count} rows")
            print("Dry run only; MySQL was not contacted or changed.")
            return

        # Initialize/migrate the destination using the app's canonical schema.
        # An explicit MySQL setting prevents a local app launch setting from
        # accidentally directing this operation back into SQLite.
        os.environ["INVENTORY_DB"] = "mysql"
        db.init_db()
        config = db._db_config()

        remote = pymysql.connect(**config)
        try:
            with remote.cursor() as cursor:
                cursor.execute("SET FOREIGN_KEY_CHECKS=0")
                remote.begin()
                totals = []
                remote_names = set()
                cursor.execute(
                    "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()"
                )
                remote_names = {row["TABLE_NAME"] for row in cursor.fetchall()}
                missing = set(tables) - remote_names
                if missing:
                    raise RuntimeError("Destination tables missing after schema setup: " + ", ".join(sorted(missing)))

                mappings = id_mappings(local, cursor, tables)

                for table in tables:
                    dest_columns = mysql_columns(cursor, table)
                    source_columns = [row["name"] for row in local.execute(f'PRAGMA table_info("{table}")')]
                    columns = [name for name in source_columns if name in dest_columns]
                    if not columns:
                        continue

                    # Preserve local primary keys so dependent rows keep their
                    # references. Existing rows with the same key are updated.
                    primary = mysql_primary_key(cursor, table)
                    updates = [name for name in columns if name not in primary]
                    quoted_columns = ", ".join(f"`{name}`" for name in columns)
                    placeholders = ", ".join(["%s"] * len(columns))
                    if table == "schema_version":
                        # This singleton table has no key to trigger an upsert.
                        cursor.execute("DELETE FROM `schema_version`")
                    if updates:
                        update_clause = ", ".join(
                            f"`{name}`=VALUES(`{name}`)" for name in updates
                        )
                        sql = (
                            f"INSERT INTO `{table}` ({quoted_columns}) VALUES ({placeholders}) "
                            f"ON DUPLICATE KEY UPDATE {update_clause}"
                        )
                    else:
                        # Tables with no mutable columns need replacement.
                        sql = f"REPLACE INTO `{table}` ({quoted_columns}) VALUES ({placeholders})"

                    local_cursor = local.execute(f'SELECT {quoted_columns} FROM "{table}"')
                    seen = 0
                    while True:
                        batch = local_cursor.fetchmany(500)
                        if not batch:
                            break
                        values = []
                        for source_row in batch:
                            row = remap_references(table, dict(source_row), mappings)
                            values.append(tuple(row[name] for name in columns))
                        cursor.executemany(sql, values)
                        seen += len(values)
                    totals.append((table, seen))

                remote.commit()
                print(f"Synced SQLite database: {source}")
                for table, count in totals:
                    print(f"  {table}: {count} rows upserted")
        except Exception:
            remote.rollback()
            raise
        finally:
            remote.close()


if __name__ == "__main__":
    main()
