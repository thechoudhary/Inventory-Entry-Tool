#!/usr/bin/env python3
"""Copy all collections to a clean MongoDB database with fresh integer IDs."""

import argparse
import json
import os
import tomllib
from pathlib import Path

import certifi
from pymongo import MongoClient

from sync_sqlite_to_mongodb import get_mongodb_uri


RELATIONSHIP_TYPES = {
    "user": "users", "users": "users",
    "category": "categories", "categories": "categories",
    "sub_category": "sub_categories", "sub_categories": "sub_categories",
    "brand": "brands", "brands": "brands",
    "grade": "grades", "grades": "grades",
    "colour": "colours", "color": "colours", "colours": "colours", "colors": "colours",
    "abbreviation": "abbreviations", "abbreviations": "abbreviations",
    "inventory": "inventory", "product": "inventory", "variant": "inventory",
}


def load_target_database():
    secrets_path = Path(__file__).resolve().parent / ".streamlit" / "secrets.toml"
    try:
        settings = tomllib.loads(secrets_path.read_text(encoding="utf-8"))
    except Exception:
        raise SystemExit("Could not read .streamlit/secrets.toml.") from None
    database = os.environ.get(
        "MONGODB_DATABASE", settings.get("mongodb", {}).get("database", "")
    )
    if not database:
        raise SystemExit("Set [mongodb].database in .streamlit/secrets.toml.")
    return database


def normalize(value):
    return str(value).strip().casefold() if value is not None else None


def origin(record):
    old_mongo_id = record["source"].get("_id")
    if isinstance(old_mongo_id, dict):
        return old_mongo_id.get("_sync_source")
    return None


def sort_record(record):
    value = record["source"].get("id")
    if isinstance(value, (int, float)):
        return (0, value, repr(record["source"].get("_id")))
    if value is not None:
        return (1, str(value).casefold(), repr(record["source"].get("_id")))
    return (2, repr(record["source"].get("_id")))


def old_primary_value(collection, document):
    if document.get("id") is not None:
        return document["id"]
    if collection == "schema_version":
        return "singleton"
    if collection == "taxonomy_categories":
        return document.get("gid", document.get("_id"))
    if collection == "codex_data_migrations":
        return document.get("name", document.get("_id"))
    return document.get("_id")


def pick_reference(records_by_old_id, collection, old_id, code=None, username=None, sku=None, origin_hint=None):
    candidates = records_by_old_id.get(collection, {}).get(old_id, [])
    if not candidates:
        return None, "missing"
    if code is not None:
        code_key = normalize(code)
        matches = [item for item in candidates if normalize(item["source"].get("code")) == code_key]
        if not matches:
            prefix_matches = [
                item for item in candidates
                if normalize(item["source"].get("code"))
                and (
                    normalize(item["source"].get("code")).startswith(code_key)
                    or code_key.startswith(normalize(item["source"].get("code")))
                )
            ]
            if prefix_matches:
                longest = max(len(normalize(item["source"].get("code"))) for item in prefix_matches)
                matches = [
                    item for item in prefix_matches
                    if len(normalize(item["source"].get("code"))) == longest
                ]
        if matches:
            candidates = matches
    if username is not None:
        matches = [item for item in candidates if normalize(item["source"].get("username")) == normalize(username)]
        if matches:
            candidates = matches
    if sku is not None:
        matches = [item for item in candidates if normalize(item["source"].get("sku")) == normalize(sku)]
        if matches:
            candidates = matches
        else:
            # The audit payload refers to an inventory SKU no longer present
            # in this source snapshot. The audit record is retained; its
            # dangling entity_id will be nulled by the caller.
            return None, "missing"
    if origin_hint:
        matches = [item for item in candidates if origin(item) == origin_hint]
        if len(matches) == 1:
            candidates = matches
    if len(candidates) == 1:
        return candidates[0], None
    return None, "ambiguous"


def sku_parts(row):
    sku = str(row.get("sku") or "")
    return sku.split("-") if sku else []


def payload_hint(row, collection):
    for field in ("old_value", "new_value"):
        value = row.get(field)
        if not value:
            continue
        try:
            value = json.loads(value) if isinstance(value, str) else value
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            if collection == "inventory" and value.get("sku"):
                return {"sku": value["sku"]}
            if collection == "users" and value.get("username"):
                return {"username": value["username"]}
            if value.get("code"):
                return {"code": value["code"]}
            if value.get("name"):
                return {"name": value["name"]}
    return {}


def main():
    parser = argparse.ArgumentParser(
        description="Copy old MongoDB collections into a clean database with remapped integer IDs."
    )
    parser.add_argument("--source-database", default="inventory", help="Old MongoDB database (default: inventory)")
    parser.add_argument("--target-database", help="New database (defaults to [mongodb].database)")
    parser.add_argument("--apply", action="store_true", help="Write the migration; default is preview only")
    args = parser.parse_args()

    target_name = args.target_database or load_target_database()
    if args.source_database == target_name:
        raise SystemExit("Source and target databases must be different.")

    client = MongoClient(
        get_mongodb_uri(), tlsCAFile=certifi.where(), serverSelectionTimeoutMS=15000
    )
    try:
        client.admin.command("ping")
        source = client[args.source_database]
        target = client[target_name]
        source_names = source.list_collection_names()
        if not source_names:
            raise SystemExit(f"No collections found in source database {args.source_database!r}.")

        target_nonempty = {
            name: target[name].count_documents({})
            for name in target.list_collection_names()
            if target[name].count_documents({})
        }
        if args.apply and target_nonempty:
            raise SystemExit(
                f"Target database {target_name!r} is not empty; refusing to overwrite it: "
                f"{target_nonempty}"
            )

        records_by_collection = {}
        records_by_old_id = {}
        for collection_name in source_names:
            records = [
                {"source": document, "new": dict(document)}
                for document in source[collection_name].find({})
            ]
            records.sort(key=sort_record)
            old_id_map = {}
            for new_id, record in enumerate(records, start=1):
                record["old_primary"] = old_primary_value(collection_name, record["source"])
                record["new_id"] = new_id
                record["new"].pop("_id", None)
                record["new"]["id"] = new_id
                old_id_map.setdefault(record["old_primary"], []).append(record)
            records_by_collection[collection_name] = records
            records_by_old_id[collection_name] = old_id_map

        errors = []
        warnings = []

        def remap(collection, old_id, label, *, code=None, username=None, sku=None, origin_hint=None, required=True):
            if old_id is None:
                return None
            match, problem = pick_reference(
                records_by_old_id, collection, old_id,
                code=code, username=username, sku=sku, origin_hint=origin_hint,
            )
            if match is not None:
                return match["new_id"]
            message = f"{label}: {problem} reference to {collection} old id {old_id!r}"
            (errors if required or problem == "ambiguous" else warnings).append(message)
            return None

        # Remap parent references in master data first.
        for record in records_by_collection.get("sub_categories", []):
            row = record["new"]
            row["parent_id"] = remap(
                "categories", record["source"].get("parent_id"),
                f"sub_categories old id {record['old_primary']!r}",
                origin_hint=origin(record),
            )

        # Remap inventory relations using the SKU codes to disambiguate old IDs.
        for record in records_by_collection.get("inventory", []):
            source_row, row = record["source"], record["new"]
            parts = sku_parts(source_row)
            category_code = parts[0] if parts else None
            brand_code = parts[1] if len(parts) > 1 else None
            grade_code = parts[-1] if len(parts) > 2 and source_row.get("grade_id") is not None else None
            sub_id = source_row.get("sub_category_id")
            sub_record = None
            if sub_id is not None:
                match, problem = pick_reference(
                    records_by_old_id, "sub_categories", sub_id, code=category_code,
                    origin_hint=origin(record),
                )
                if match is None:
                    errors.append(
                        f"inventory SKU {source_row.get('sku')!r}: {problem} reference to "
                        f"sub_categories old id {sub_id!r}"
                    )
                    row["sub_category_id"] = None
                else:
                    sub_record = match
                    row["sub_category_id"] = match["new_id"]
            else:
                row["sub_category_id"] = None

            category_old_id = source_row.get("category_id")
            if sub_record is not None:
                category_old_id = sub_record["source"].get("parent_id", category_old_id)
                category_origin = origin(sub_record)
                category_hint = None
            else:
                category_origin = origin(record)
                category_hint = category_code
            row["category_id"] = remap(
                "categories", category_old_id, f"inventory SKU {source_row.get('sku')!r}",
                code=category_hint, origin_hint=category_origin,
            )
            row["brand_id"] = remap(
                "brands", source_row.get("brand_id"), f"inventory SKU {source_row.get('sku')!r}",
                code=brand_code, origin_hint=origin(record),
            )
            row["grade_id"] = remap(
                "grades", source_row.get("grade_id"), f"inventory SKU {source_row.get('sku')!r}",
                code=grade_code, origin_hint=origin(record),
            )

        # Audit user and entity references are historical; missing targets become null,
        # while ambiguous targets stop the migration so the script never guesses.
        for record in records_by_collection.get("audit_log", []):
            source_row, row = record["source"], record["new"]
            row["user_id"] = remap(
                "users", source_row.get("user_id"),
                f"audit_log old id {record['old_primary']!r}",
                username=source_row.get("username"), origin_hint=origin(record), required=False,
            )
            entity_type = normalize(source_row.get("entity_type"))
            entity_collection = RELATIONSHIP_TYPES.get(entity_type)
            if entity_collection and source_row.get("entity_id") is not None:
                hint = payload_hint(source_row, entity_collection)
                row["entity_id"] = remap(
                    entity_collection, source_row["entity_id"],
                    f"audit_log old id {record['old_primary']!r}",
                    code=hint.get("code"), username=hint.get("username"), sku=hint.get("sku"),
                    origin_hint=origin(record), required=False,
                )

        unique_fields = {
            "users": ("username",),
            "categories": ("name", "code"),
            "sub_categories": ("name", "code"),
            "brands": ("name", "code"),
            "grades": ("name", "code"),
            "colours": ("name", "code"),
            "abbreviations": ("name",),
            "inventory": ("sku",),
        }
        for collection_name, fields in unique_fields.items():
            seen = set()
            for record in records_by_collection.get(collection_name, []):
                for field in fields:
                    value = record["new"].get(field)
                    key = (field, normalize(value))
                    if value is not None and key in seen:
                        errors.append(f"{collection_name}.{field} has duplicate value {value!r}.")
                    elif value is not None:
                        seen.add(key)

        print(f"Source MongoDB database: {args.source_database}")
        print(f"Target MongoDB database: {target_name}")
        print("Planned collection counts and fresh integer id range:")
        for collection_name in source_names:
            count = len(records_by_collection[collection_name])
            print(f"  {collection_name}: {count} documents; id 1..{count}" if count else f"  {collection_name}: 0 documents")
        print(f"Reference/uniqueness issues: {len(errors)}")
        for message in errors[:100]:
            print("  ERROR:", message)
        print(f"Unresolved historical references set to null: {len(warnings)}")
        if target_nonempty:
            print(f"Target already has documents: {target_nonempty}")
        if errors:
            raise SystemExit("Preview found issues; no data was written. Resolve them before applying.")
        if not args.apply:
            print("Preview only; no data was written. Re-run with --apply to copy into the clean target.")
            return

        for collection_name in source_names:
            documents = [record["new"] for record in records_by_collection[collection_name]]
            if documents:
                target[collection_name].insert_many(documents, ordered=True)
        print("Migration complete. MongoDB generated fresh _id values; each collection has sequential integer id values.")
        print("Source database was left unchanged.")
    finally:
        client.close()


if __name__ == "__main__":
    main()
