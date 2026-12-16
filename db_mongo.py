"""Native MongoDB implementation of the inventory database API.

This module deliberately does not use the SQL compatibility connection. Each
operation reads only the documents it needs and writes changes directly to
MongoDB. MySQL and SQLite continue to use the SQL implementation in db.py.
"""
import json
import re
import threading
import hashlib
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from pymongo import ASCENDING, DESCENDING, ReturnDocument, UpdateOne
from pymongo.collation import Collation

import db as _sql
from sku import generate_sku, generate_product_handle, extract_physical_from_specs

_ID_LOCK = threading.RLock()
_COUNTERS_READY = set()
_CI = Collation(locale="en", strength=2)
_MASTER_KINDS = ("categories", "brands", "grades", "colours", "abbreviations")
_MASTER_CACHE = {}
_NAMED_MASTER_CACHE = {}
_ABBREVIATIONS_CACHE = None


def _db():
    return _sql._mongo_database()


def _clean(document):
    if document is None:
        return None
    result = dict(document)
    result.pop("_id", None)
    return result


def _json_value(value, fallback):
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return fallback


def _ids(collection, count=1):
    """Allocate a block of integer application IDs with one atomic counter write."""
    count = int(count)
    if count < 1:
        return []
    database = _db()
    counters = database["_counters"]
    with _ID_LOCK:
        if collection not in _COUNTERS_READY:
            target = database[collection]
            target.create_index([("id", ASCENDING)], unique=True)
            latest = target.find_one({}, {"id": 1}, sort=[("id", DESCENDING)])
            initial = int(latest.get("id", 0)) if latest else 0
            counters.update_one({"_id": collection}, {"$max": {"seq": initial}}, upsert=True)
            _COUNTERS_READY.add(collection)
    value = counters.find_one_and_update(
        {"_id": collection}, {"$inc": {"seq": count}}, upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    end = int(value["seq"])
    return list(range(end - count + 1, end + 1))


def _id(collection):
    return _ids(collection, 1)[0]


def _actor(actor):
    return actor.get("username") if actor else "system"


def _compact_audit_value(value):
    if value is None:
        return None
    raw = json.dumps(value, default=str, ensure_ascii=False, separators=(",", ":"))
    if len(raw) <= 4096:
        return raw
    return json.dumps({"_truncated": True, "original_chars": len(raw),
                       "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                       "preview": raw[:512]}, ensure_ascii=False)


def _audit(actor, entity_type, entity_id, action, old=None, new=None):
    username = _actor(actor)
    _db()["audit_log"].insert_one({
        "id": _id("audit_log"),
        "user_id": actor.get("id") if actor else None,
        "username": username,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "action": action,
        "old_value": _compact_audit_value(old),
        "new_value": _compact_audit_value(new),
        "created_at": _sql.now(),
        "created_by": username,
    })


def _ensure_indexes():
    db = _db()
    for name in ("users", "categories", "sub_categories", "brands", "grades", "colours", "abbreviations", "inventory"):
        db[name].create_index([("id", ASCENDING)], unique=True)
    db["inventory"].create_index([("updated_at", DESCENDING), ("id", DESCENDING)])
    db["inventory"].create_index([("product_handle", ASCENDING), ("id", ASCENDING)])
    db["inventory"].create_index([("created_by", ASCENDING), ("created_at", DESCENDING)])
    db["inventory"].create_index([("item_name", ASCENDING)])
    db["inventory"].create_index([("model_name", ASCENDING)])
    db["inventory"].create_index([("sku", ASCENDING)], collation=_CI, name="sku_case_insensitive")
    db["inventory"].create_index([("brand_id", ASCENDING), ("grade_id", ASCENDING), ("updated_at", DESCENDING)])
    db["inventory"].create_index([("category_id", ASCENDING), ("sub_category_id", ASCENDING), ("updated_at", DESCENDING)])
    db["inventory"].create_index([("shopify_status", ASCENDING), ("updated_at", DESCENDING)])
    db["inventory"].create_index([("search_terms", ASCENDING)], name="inventory_search_prefix")
    db["inventory"].create_index([("item_name_search", ASCENDING)])
    db["inventory"].create_index([("model_name_search", ASCENDING)])
    db["inventory"].create_index([("colour_code", ASCENDING)])
    db["inventory"].create_index([("created_at", DESCENDING)])
    # The case-insensitive SKU index above supports lookups; a second default
    # `sku_1` index conflicts with existing deployments that use a sparse,
    # unique `sku_1` index and adds no useful query path.
    db["audit_log"].create_index([("id", ASCENDING)], unique=True)
    db["audit_log"].create_index([("created_at", DESCENDING)])
    db["taxonomy_categories"].create_index([("name", ASCENDING)])
    db["taxonomy_categories"].create_index([("name_search", ASCENDING)])
    db["taxonomy_categories"].create_index([("full_name_search", ASCENDING)])
    db["taxonomy_categories"].create_index([("name", "text"), ("full_name", "text")], name="taxonomy_text")
    db["taxonomy_categories"].create_index([("gid", ASCENDING)], unique=True)


def init_db():
    """MongoDB is schemaless; only indexes and old one-time data backfills apply."""
    _ensure_indexes()
    db = _db()
    version_doc = db["schema_version"].find_one({}, {"version": 1})
    previous = int(version_doc.get("version", 0)) if version_doc else 0
    # Match the legacy SQL backend's data-only migrations. MongoDB documents
    # need no ALTER TABLE or collection-wide SQL snapshot for these changes.
    if previous < 6:
        for collection in ("categories", "brands", "grades"):
            coll = db[collection]
            for row in coll.find({"$or": [{"code": None}, {"code": ""}, {"code": {"$exists": False}}]},
                                 {"_id": 1, "name": 1}):
                code = re.sub(r"\s+", "", str(row.get("name", "")))[:8].upper()
                coll.update_one({"_id": row["_id"]}, {"$set": {"code": code}})
        db["inventory"].update_many(
            {"osp": {"$exists": False}, "ost": {"$exists": True}}, {"$rename": {"ost": "osp"}}
        )
        grades = db["grades"]
        for short, full in (("A", "Grade A"), ("B", "Grade B")):
            if grades.find_one({"name": full}, {"_id": 1}) is None:
                grades.update_one({"name": short}, {"$set": {"name": full}})
        if previous < 5:
            backfill_product_handles()
            backfill_physical_from_specs()
    if previous < 7:
        db["taxonomy_categories"].update_many({}, [{"$set": {
            "name_search": {"$toLower": {"$ifNull": ["$name", ""]}},
            "full_name_search": {"$toLower": {"$ifNull": ["$full_name", ""]}},
        }}])
    if previous < 8:
        db["inventory"].update_many({}, [{"$set": {"search_terms": [
            {"$toLower": {"$ifNull": ["$sku", ""]}},
            {"$toLower": {"$ifNull": ["$item_name", ""]}},
            {"$toLower": {"$ifNull": ["$model_name", ""]}},
        ], "item_name_search": {"$toLower": {"$ifNull": ["$item_name", ""]}},
            "model_name_search": {"$toLower": {"$ifNull": ["$model_name", ""]}}}}])
    if version_doc:
        db["schema_version"].update_one({"_id": version_doc["_id"]}, {"$set": {"version": 8}})
    else:
        db["schema_version"].insert_one({"id": 1, "version": 8})


def admin_count():
    return _db()["users"].count_documents({"role": "admin", "active": 1})


def create_initial_admin(username, password):
    users = _db()["users"]
    if users.count_documents({"role": "admin"}, limit=1):
        raise ValueError("An administrator already exists.")
    name = username.strip()
    t = _sql.now()
    uid = _id("users")
    users.insert_one({"id": uid, "username": name, "password_hash": _sql._hash_password(password),
                      "role": "admin", "active": 1, "created_at": t, "updated_at": t,
                      "created_by": "system", "modified_by": None})
    _audit({"id": None, "username": name}, "user", uid, "create_admin",
           new={"username": name, "role": "admin"})


def authenticate(username, password):
    row = _db()["users"].find_one({"username": username, "active": 1}, collation=_CI)
    if not row or not _sql._verify_password(password, row.get("password_hash", "")):
        return None
    return {"id": row["id"], "username": row["username"], "role": row["role"]}


def create_user(username, password, role, actor):
    if not username or not re.fullmatch(r"[A-Za-z0-9_.-]{3,40}", username):
        raise ValueError("Username must be 3–40 characters (letters, numbers, dot, underscore, hyphen).")
    if role not in ("admin", "standard"):
        raise ValueError("Invalid role.")
    t = _sql.now()
    user_id = _id("users")
    doc = {"id": user_id, "username": username, "password_hash": _sql._hash_password(password),
           "role": role, "active": 1, "created_at": t, "updated_at": t,
           "created_by": _actor(actor), "modified_by": None}
    _db()["users"].insert_one(doc)
    _audit(actor, "user", user_id, "create", new={"username": username, "role": role})


def list_users():
    fields = {"_id": 0, "id": 1, "username": 1, "role": 1, "active": 1, "created_at": 1,
              "updated_at": 1, "created_by": 1, "modified_by": 1}
    return list(_db()["users"].find({}, fields).sort("username", ASCENDING))


def set_user_active(user_id, active, actor):
    coll = _db()["users"]
    row = _clean(coll.find_one({"id": int(user_id)}))
    if not row:
        raise ValueError("User not found.")
    if not active and row.get("role") == "admin":
        if coll.count_documents({"role": "admin", "active": 1}) <= 1:
            raise ValueError("Cannot deactivate the last active administrator.")
    coll.update_one({"id": int(user_id)}, {"$set": {"active": int(active), "updated_at": _sql.now(),
                                                       "modified_by": _actor(actor)}})
    _audit(actor, "user", user_id, "status_change", old={"active": row.get("active")},
           new={"active": int(active)})


def change_password(user_id, password):
    _db()["users"].update_one({"id": int(user_id)}, {"$set": {
        "password_hash": _sql._hash_password(password), "updated_at": _sql.now()}})


def list_master(kind, active_only=True):
    if kind not in _MASTER_KINDS:
        raise ValueError("Invalid master type.")
    query = {"active": 1} if active_only else {}
    fields = {"_id": 0}
    return list(_db()[kind].find(query, fields, collation=_CI).sort("name", ASCENDING))


def list_sub_categories(category_id=None, active_only=True):
    db = _db()
    query = {}
    if category_id is not None:
        query["parent_id"] = int(category_id)
    if active_only:
        query["active"] = 1
    categories = {r["id"]: r.get("name") for r in db["categories"].find({}, {"id": 1, "name": 1})}
    rows = []
    for row in db["sub_categories"].find(query, {"_id": 0}, collation=_CI).sort("name", ASCENDING):
        row["category_name"] = categories.get(row.get("parent_id"))
        rows.append(row)
    return rows


def add_master(kind, name, code, priority, actor, parent_id=None):
    if kind not in _MASTER_KINDS and kind != "sub_categories":
        raise ValueError("Invalid master type.")
    name = name.strip()
    code = (code or "").strip().upper()
    if not name:
        raise ValueError("Name is required.")
    if not code:
        raise ValueError("Code is required.")
    if kind == "sub_categories" and not parent_id:
        raise ValueError("Parent category is required for sub-categories.")
    t = _sql.now()
    doc = {"id": _id(kind), "name": name, "code": code, "active": 1,
           "created_at": t, "updated_at": t, "created_by": _actor(actor), "modified_by": None}
    if kind == "sub_categories":
        doc["parent_id"] = int(parent_id)
    if kind == "abbreviations":
        doc["priority"] = int(priority)
    _db()[kind].insert_one(doc)
    _clear_master_cache(kind)
    _audit(actor, kind, doc["id"], "create", new={"name": name, "code": code})


def update_master(kind, row_id, name, code, active, actor, parent_id=None):
    if kind not in _MASTER_KINDS and kind != "sub_categories":
        raise ValueError("Invalid master type.")
    if not name:
        raise ValueError("Name is required.")
    code = (code or "").strip().upper()
    if not code:
        raise ValueError("Code is required.")
    coll = _db()[kind]
    old = _clean(coll.find_one({"id": int(row_id)}))
    if not old:
        raise ValueError("Record not found.")
    changes = {"name": name, "code": code, "active": int(active), "updated_at": _sql.now(),
               "modified_by": _actor(actor)}
    if kind == "sub_categories" and parent_id:
        changes["parent_id"] = int(parent_id)
    coll.update_one({"id": int(row_id)}, {"$set": changes})
    _clear_master_cache(kind)
    _audit(actor, kind, row_id, "update", old=old,
           new={"name": name, "code": code, "active": active})


def deactivate_master(kind, row_id, actor):
    table = kind if kind in _MASTER_KINDS else "sub_categories"
    _db()[table].update_one({"id": int(row_id)}, {"$set": {
        "active": 0, "updated_at": _sql.now(), "modified_by": _actor(actor)}})
    _clear_master_cache(table)
    _audit(actor, kind, row_id, "deactivate")


def _master(kind, row_id):
    key = (kind, int(row_id))
    if key not in _MASTER_CACHE:
        _MASTER_CACHE[key] = _clean(_db()[kind].find_one({"id": key[1], "active": 1}))
    return dict(_MASTER_CACHE[key]) if _MASTER_CACHE[key] else None


def _master_named(kind, name):
    key = (kind, str(name).casefold())
    if key not in _NAMED_MASTER_CACHE:
        _NAMED_MASTER_CACHE[key] = _clean(_db()[kind].find_one({"name": name, "active": 1}, collation=_CI))
    return dict(_NAMED_MASTER_CACHE[key]) if _NAMED_MASTER_CACHE[key] else None


def _abbreviations():
    global _ABBREVIATIONS_CACHE
    if _ABBREVIATIONS_CACHE is None:
        rows = list(_db()["abbreviations"].find({"active": 1}, {"name": 1, "code": 1, "priority": 1}))
        _ABBREVIATIONS_CACHE = sorted(rows, key=lambda r: (-int(r.get("priority", 0)), -len(r.get("name", ""))))
    return [dict(row) for row in _ABBREVIATIONS_CACHE]


def _clear_master_cache(kind=None):
    global _ABBREVIATIONS_CACHE
    if kind is None:
        _MASTER_CACHE.clear(); _NAMED_MASTER_CACHE.clear(); _ABBREVIATIONS_CACHE = None
        return
    for cache in (_MASTER_CACHE, _NAMED_MASTER_CACHE):
        for key in list(cache):
            if key[0] == kind: cache.pop(key, None)
    if kind == "abbreviations": _ABBREVIATIONS_CACHE = None


def _inventory_lookup_pipeline(match=None):
    pipeline = []
    if match:
        pipeline.append({"$match": match})
    pipeline.extend([
        {"$sort": {"updated_at": -1, "id": -1}},
        {"$lookup": {"from": "categories", "localField": "category_id", "foreignField": "id", "as": "_category"}},
        {"$unwind": "$_category"},
        {"$lookup": {"from": "sub_categories", "localField": "sub_category_id", "foreignField": "id", "as": "_sub_category"}},
        {"$unwind": {"path": "$_sub_category", "preserveNullAndEmptyArrays": True}},
        {"$lookup": {"from": "brands", "localField": "brand_id", "foreignField": "id", "as": "_brand"}},
        {"$unwind": "$_brand"},
        {"$lookup": {"from": "grades", "localField": "grade_id", "foreignField": "id", "as": "_grade"}},
        {"$unwind": {"path": "$_grade", "preserveNullAndEmptyArrays": True}},
        {"$set": {"category": "$_category.name", "sub_category": "$_sub_category.name",
                   "brand": "$_brand.name", "grade": "$_grade.name"}},
        {"$project": {"_id": 0, "_category": 0, "_sub_category": 0, "_brand": 0, "_grade": 0}},
    ])
    return pipeline


def preview_variants(item_name, model_name, category_id, sub_category_id, brand_id, grade_id,
                     colour_names, quantity, actor):
    if not str(model_name or "").strip():
        raise ValueError("Model name is required.")
    if not grade_id:
        raise ValueError("Grade is required.")
    if not colour_names:
        raise ValueError("Select at least one colour.")
    category = _master("categories", category_id)
    brand = _master("brands", brand_id)
    grade = _master("grades", grade_id) if grade_id else None
    sub = _master("sub_categories", sub_category_id) if sub_category_id else None
    if not category or not brand:
        raise ValueError("Select an active category and brand.")
    if grade_id and not grade:
        raise ValueError("Selected grade is inactive.")
    if not item_name.strip():
        raise ValueError("Item name is required.")
    colours = []
    for name in sorted(set(colour_names), key=lambda x: x.casefold()):
        row = _master_named("colours", name)
        if not row:
            raise ValueError(f"Colour '{name}' is not active.")
        colours.append(_clean(row))
    colours.sort(key=lambda row: row["name"].casefold())
    selected_names = [row["name"] for row in colours]
    combined = "".join(re.sub(r"\s+", "", row["code"]).upper() for row in colours)
    abbreviations = _abbreviations()
    category_code = sub["code"] if sub else category["code"]
    sku = generate_sku(category_code, brand["code"], item_name, model_name,
                       grade["code"] if grade else "", combined, abbreviations)
    product_handle = generate_product_handle(category_code, brand["code"], item_name, model_name, abbreviations)
    existing = _db()["inventory"].find_one({"sku": sku}, collation=_CI)
    same = True
    if existing:
        existing_colours = _json_value(existing.get("colours_json"), [])
        same = (str(existing.get("item_name", "")).casefold() == item_name.casefold()
                and str(existing.get("model_name") or "").casefold() == (model_name or "").casefold()
                and existing.get("category_id") == category_id and existing.get("brand_id") == brand_id
                and existing.get("grade_id") == grade_id and existing.get("colour_code", "") == combined
                and sorted(existing_colours, key=str.casefold) == sorted(selected_names, key=str.casefold))
    conflict = bool(existing and not same)
    current = int(existing.get("quantity", 0)) if existing else 0
    return [{"sku": sku, "product_handle": product_handle,
             "colours": ", ".join(selected_names) if selected_names else "—",
             "colour_code": combined or "—", "quantity_to_add": int(quantity),
             "current_quantity": current, "projected_quantity": current + int(quantity),
             "action": "BLOCKED — SKU attribute conflict" if conflict else
                       ("SKU exists — add to current stock" if existing else "New SKU — create inventory record"),
             "conflict": conflict, "selected_colours": selected_names,
             "existing_id": int(existing["id"]) if existing else None}]


def preview_variants_batch(item_name, model_name, category_id, sub_category_id, brand_id, variants, actor):
    if not str(model_name or "").strip():
        raise ValueError("Model name is required.")
    if any(not row.get("grade_id") for row in variants):
        raise ValueError("Choose a grade for every variant.")
    if any(not row.get("selected_colours") for row in variants):
        raise ValueError("Select at least one colour for every variant.")
    category, brand = _master("categories", category_id), _master("brands", brand_id)
    sub = _master("sub_categories", sub_category_id) if sub_category_id else None
    if not category or not brand:
        raise ValueError("Select an active category and brand.")
    abbreviations = _abbreviations()
    colour_names = {str(name).strip() for row in variants for name in row.get("selected_colours", [])}
    colour_rows = list(_db()["colours"].find({"active": 1, "name": {"$in": list(colour_names)}}, {"_id": 0}, collation=_CI)) if colour_names else []
    colours_by_name = {str(row["name"]).casefold(): row for row in colour_rows}
    grade_ids = {int(row["grade_id"]) for row in variants if row.get("grade_id")}
    grades = {gid: _master("grades", gid) for gid in grade_ids}
    prepared = []
    for row in variants:
        grade_id = row.get("grade_id")
        grade = grades.get(int(grade_id)) if grade_id else None
        if grade_id and not grade:
            raise ValueError("Selected grade is inactive.")
        selected = sorted({str(name).strip() for name in row.get("selected_colours", [])}, key=str.casefold)
        colours = []
        for name in selected:
            color = colours_by_name.get(name.casefold())
            if not color: raise ValueError(f"Colour '{name}' is not active.")
            colours.append(color)
        selected_names = [c["name"] for c in colours]
        combined = "".join(re.sub(r"\s+", "", c["code"]).upper() for c in colours)
        category_code = sub["code"] if sub else category["code"]
        sku = generate_sku(category_code, brand["code"], item_name, model_name,
                           grade["code"] if grade else "", combined, abbreviations)
        prepared.append({"sku": sku, "product_handle": generate_product_handle(category_code, brand["code"],
            item_name, model_name, abbreviations), "selected_names": selected_names, "combined": combined,
            "grade_id": grade_id, "quantity": int(row.get("quantity", 1))})
    skus = [row["sku"] for row in prepared]
    existing_by_sku = {}
    if skus:
        for doc in _db()["inventory"].find({"sku": {"$in": skus}}).collation(_CI):
            existing_by_sku.setdefault(str(doc.get("sku", "")).casefold(), doc)
    output = []
    for row in prepared:
        existing = existing_by_sku.get(row["sku"].casefold())
        same = True
        if existing:
            old_colours = _json_value(existing.get("colours_json"), [])
            same = (str(existing.get("item_name", "")).casefold() == item_name.casefold()
                and str(existing.get("model_name") or "").casefold() == (model_name or "").casefold()
                and existing.get("category_id") == category_id and existing.get("brand_id") == brand_id
                and existing.get("grade_id") == row["grade_id"] and existing.get("colour_code", "") == row["combined"]
                and sorted(old_colours, key=str.casefold) == sorted(row["selected_names"], key=str.casefold))
        conflict = bool(existing and not same)
        quantity = row["quantity"]
        current = int(existing.get("quantity", 0)) if existing else 0
        output.append({"sku": row["sku"], "product_handle": row["product_handle"],
            "colours": ", ".join(row["selected_names"]) if row["selected_names"] else "—",
            "colour_code": row["combined"] or "—", "quantity_to_add": quantity,
            "current_quantity": current, "projected_quantity": current + quantity,
            "action": "BLOCKED — SKU attribute conflict" if conflict else
                      ("SKU exists — add to current stock" if existing else "New SKU — create inventory record"),
            "conflict": conflict, "selected_colours": row["selected_names"],
            "existing_id": int(existing["id"]) if existing else None})
    return output


def save_inventory_variants(draft, actor):
    if not str(draft.get("model_name") or "").strip():
        raise ValueError("Model name is required.")
    messages = []
    coll = _db()["inventory"]
    for variant in draft["variants"]:
        if not variant.get("grade_id", draft.get("grade_id")):
            raise ValueError(f"Variant {variant.get('sku', '')}: grade is required.")
        if not variant.get("selected_colours"):
            raise ValueError(f"Variant {variant.get('sku', '')}: select at least one colour.")
        if variant.get("conflict"):
            raise ValueError(f"SKU {variant['sku']} conflicts with an existing record.")
        existing = coll.find_one({"sku": variant["sku"]}, collation=_CI)
        grade_id = variant.get("grade_id", draft.get("grade_id"))
        qty = int(variant.get("quantity_to_add", draft.get("quantity", 1)))
        colours = variant.get("selected_colours", [])
        colour_code = "" if variant.get("colour_code") == "—" else variant.get("colour_code", "")
        if existing:
            old_colours = _json_value(existing.get("colours_json"), [])
            same = (str(existing.get("item_name", "")).casefold() == draft["item_name"].casefold()
                    and str(existing.get("model_name") or "").casefold() == draft["model_name"].casefold()
                    and existing.get("category_id") == draft["category_id"]
                    and existing.get("brand_id") == draft["brand_id"]
                    and existing.get("grade_id") == grade_id
                    and existing.get("colour_code", "") == colour_code
                    and sorted(old_colours, key=str.casefold) == sorted(colours, key=str.casefold))
            if not same:
                raise ValueError(f"SKU {variant['sku']} now conflicts with a different product.")
            oldq = int(existing.get("quantity", 0))
            status = "modified" if existing.get("shopify_status") == "synced" else existing.get("shopify_status")
            coll.update_one({"_id": existing["_id"]}, {"$inc": {"quantity": qty}, "$set": {
                "shopify_status": status, "updated_at": _sql.now(), "modified_by": _actor(actor)}})
            _audit(actor, "inventory", existing["id"], "quantity_increase",
                   old={"quantity": oldq, "shopify_status": existing.get("shopify_status")},
                   new={"quantity": oldq + qty, "sku": variant["sku"], "shopify_status": status})
            messages.append(f"{variant['sku']}: quantity increased from {oldq} to {oldq + qty}.")
            continue
        t = _sql.now()
        doc = {"id": _id("inventory"), "item_name": draft["item_name"], "model_name": draft.get("model_name", ""),
               "search_terms": [variant["sku"].casefold(), draft["item_name"].casefold(), str(draft.get("model_name") or "").casefold()],
               "item_name_search": draft["item_name"].casefold(), "model_name_search": str(draft.get("model_name") or "").casefold(),
               "category_id": draft["category_id"], "sub_category_id": draft.get("sub_category_id"),
               "brand_id": draft["brand_id"], "grade_id": grade_id, "colour_code": colour_code,
               "colours_json": json.dumps(colours), "quantity": qty, "mrp": variant.get("mrp", draft.get("mrp")),
               "purchase_price": variant.get("purchase_price", draft.get("purchase_price")),
               "selling_price": variant.get("selling_price", draft.get("selling_price")), "sku": variant["sku"],
               "lot_number": variant.get("lot_number", draft.get("lot_number")), "source_url": draft.get("source_url"),
               "osp": variant.get("osp", draft.get("osp")), "capacity": draft.get("capacity"),
               "capacity_unit": draft.get("capacity_unit"), "amazon_asin": draft.get("amazon_asin"),
               "amazon_title": draft.get("amazon_title"), "amazon_price": draft.get("amazon_price"),
               "amazon_rating": draft.get("amazon_rating"), "amazon_reviews": draft.get("amazon_reviews"),
               "amazon_availability": draft.get("amazon_availability"), "description": draft.get("description"),
               "amazon_about_this_item": draft.get("amazon_about_this_item"),
               "specifications_json": json.dumps(draft.get("specifications", {}), ensure_ascii=False),
               "images_json": json.dumps(draft.get("images", []), ensure_ascii=False),
               "variant_image": variant.get("variant_image") or "", "product_handle": variant.get("product_handle") or draft.get("product_handle"),
               "hs_code": variant.get("hs_code") or None, "warehouse_location": variant.get("warehouse_location") or None,
               "shopify_category": draft.get("shopify_category") or None,
               "shopify_category_id": draft.get("shopify_category_id") or None,
               "whats_in_the_box": draft.get("whats_in_the_box"), "weight_grams": draft.get("weight_grams"),
               "weight_unit": draft.get("weight_unit"), "packed_length": draft.get("packed_length"),
               "packed_width": draft.get("packed_width"), "packed_height": draft.get("packed_height"),
               "created_at": t, "updated_at": t, "created_by": _actor(actor), "modified_by": None,
               "shopify_synced_qty": 0}
        coll.insert_one(doc)
        _audit(actor, "inventory", doc["id"], "create",
               new={"sku": variant["sku"], "quantity": qty, "colours": colours})
        messages.append(f"{variant['sku']}: created for {', '.join(colours) if colours else 'no colour'} with quantity {qty}.")
    return messages


def list_inventory():
    return list(_db()["inventory"].aggregate(_inventory_lookup_pipeline()))


def inventory_page(filters=None, page=0, page_size=50):
    filters = filters or {}
    page, page_size = max(0, int(page)), max(1, min(int(page_size), 200))
    match = {}
    if filters.get("grade") and filters["grade"] != "All":
        grade = _db()["grades"].find_one({"name": filters["grade"]}, {"id": 1})
        match["grade_id"] = grade["id"] if grade else -1
    if filters.get("brand") and filters["brand"] != "All":
        brand = _db()["brands"].find_one({"name": filters["brand"]}, {"id": 1})
        match["brand_id"] = brand["id"] if brand else -1
    if filters.get("status") == "synced": match["shopify_status"] = "synced"
    elif filters.get("status") == "modified": match["shopify_status"] = "modified"
    elif filters.get("status") == "failed": match["shopify_status"] = "failed"
    elif filters.get("status") == "not_pushed": match["$or"] = [{"shopify_status": None}, {"shopify_status": ""}, {"shopify_status": {"$exists": False}}]
    if filters.get("search"):
        brand_ids = [r["id"] for r in _db()["brands"].find(
            {"name": {"$regex": re.escape(str(filters["search"])), "$options": "i"}}, {"id": 1})]
        term = {"search_terms": {"$regex": "^" + re.escape(str(filters["search"]).casefold())}}
        clause = {"$or": [term, {"brand_id": {"$in": brand_ids}}]} if brand_ids else term
        match.setdefault("$and", []).append(clause)
    pipeline = [{"$match": match}, {"$sort": {"updated_at": -1, "id": -1}},
        {"$lookup": {"from": "categories", "localField": "category_id", "foreignField": "id", "as": "_category"}},
        {"$lookup": {"from": "sub_categories", "localField": "sub_category_id", "foreignField": "id", "as": "_sub"}},
        {"$lookup": {"from": "brands", "localField": "brand_id", "foreignField": "id", "as": "_brand"}},
        {"$lookup": {"from": "grades", "localField": "grade_id", "foreignField": "id", "as": "_grade"}},
        {"$addFields": {"category": {"$arrayElemAt": ["$_category.name", 0]},
                         "sub_category": {"$arrayElemAt": ["$_sub.name", 0]},
                         "brand": {"$arrayElemAt": ["$_brand.name", 0]},
                         "grade": {"$arrayElemAt": ["$_grade.name", 0]}}}]
    pipeline.extend([{"$facet": {"rows": [{"$skip": page * page_size}, {"$limit": page_size},
                                           {"$project": {"_id": 0, "id": 1, "sku": 1, "product_handle": 1,
                                               "item_name": 1, "model_name": 1, "brand": 1, "grade": 1,
                                               "category": 1, "sub_category": 1, "quantity": 1,
                                               "selling_price": 1, "osp": 1, "images_json": 1,
                                               "shopify_status": 1}}],
                                  "count": [{"$count": "total"}]}}])
    result = next(_db()["inventory"].aggregate(pipeline, allowDiskUse=True), {})
    rows = result.get("rows", [])
    count = result.get("count", [])
    return rows, int(count[0]["total"]) if count else 0


def inventory_browser(filters=None, view="variants", page=0, page_size=50, include_all=False):
    """Return one filtered inventory page; product grouping and counts stay in MongoDB."""
    filters = filters or {}
    page, size = max(0, int(page)), max(1, min(int(page_size), 100))
    match = {}
    for key, collection, field in (("category", "categories", "category_id"),
                                   ("sub_category", "sub_categories", "sub_category_id"),
                                   ("brand", "brands", "brand_id"),
                                   ("grade", "grades", "grade_id")):
        value = filters.get(key)
        if value and value != "All":
            row = _db()[collection].find_one({"name": value}, {"id": 1})
            match[field] = row["id"] if row else -1
    if filters.get("colour") and filters["colour"] != "All": match["colour_code"] = filters["colour"]
    if filters.get("product_id") and filters["product_id"] != "All":
        match.setdefault("$and", []).append({"$or": [{"product_handle": filters["product_id"]},
            {"$and": [{"$or": [{"product_handle": None}, {"product_handle": ""}, {"product_handle": {"$exists": False}}]},
                      {"item_name": filters["product_id"]}]}]})
    if filters.get("created_date") and filters["created_date"] != "All":
        day = str(filters["created_date"])
        match["created_at"] = {"$gte": day, "$lt": day + "\uffff"}
    if filters.get("source_url") == "Has URL": match["source_url"] = {"$exists": True, "$nin": [None, ""]}
    elif filters.get("source_url") == "No URL":
        match.setdefault("$and", []).append({"$or": [{"source_url": None}, {"source_url": ""}, {"source_url": {"$exists": False}}]})
    if view == "variants" and filters.get("shopify_status") in ("synced", "modified", "failed", "not_pushed"):
        if filters["shopify_status"] == "synced": match["shopify_status"] = "synced"
        elif filters["shopify_status"] == "failed": match["shopify_status"] = "failed"
        elif filters["shopify_status"] == "modified": match["shopify_status"] = "modified"
        else: match.setdefault("$and", []).append({"$or": [{"shopify_status": None}, {"shopify_status": ""}, {"shopify_status": {"$exists": False}}]})
    if filters.get("search"):
        match["search_terms"] = {"$regex": "^" + re.escape(str(filters["search"]).casefold())}
    pipeline = [{"$match": match}, {"$sort": {"updated_at": -1, "id": -1}},
        {"$lookup": {"from": "categories", "localField": "category_id", "foreignField": "id", "as": "_c"}},
        {"$lookup": {"from": "sub_categories", "localField": "sub_category_id", "foreignField": "id", "as": "_sc"}},
        {"$lookup": {"from": "brands", "localField": "brand_id", "foreignField": "id", "as": "_b"}},
        {"$lookup": {"from": "grades", "localField": "grade_id", "foreignField": "id", "as": "_g"}},
        {"$set": {"category": {"$arrayElemAt": ["$_c.name", 0]},
                   "sub_category": {"$arrayElemAt": ["$_sc.name", 0]},
                   "brand": {"$arrayElemAt": ["$_b.name", 0]},
                   "grade": {"$arrayElemAt": ["$_g.name", 0]},
                   "product_id": {"$cond": [{"$in": ["$product_handle", [None, ""]]}, "$item_name", "$product_handle"]},
                   "created_date": {"$substrCP": [{"$ifNull": ["$created_at", ""]}, 0, 10]}}}]
    variant_fields = {"_id": 0, "id": 1, "product_id": 1, "sku": 1, "item_name": 1,
        "model_name": 1, "category_id": 1, "sub_category_id": 1, "brand_id": 1, "grade_id": 1,
        "brand": 1, "category": 1, "sub_category": 1, "grade": 1,
        "colour_code": 1, "colours_json": 1, "quantity": 1, "mrp": 1, "purchase_price": 1,
        "selling_price": 1, "osp": 1, "lot_number": 1, "variant_image": 1,
        "shopify_status": 1, "shopify_pushed_at": 1, "created_at": 1, "created_by": 1,
        "modified_by": 1, "updated_at": 1, "source_url": 1}
    if view == "products":
        product_source_fields = {"_id": 0, "id": 1, "product_handle": 1, "sku": 1, "item_name": 1,
            "model_name": 1, "category": 1, "sub_category": 1, "brand": 1, "grade": 1,
            "quantity": 1, "shopify_status": 1, "updated_at": 1, "created_at": 1,
            "capacity": 1, "capacity_unit": 1, "images_json": 1, "description": 1,
            "amazon_about_this_item": 1, "whats_in_the_box": 1, "specifications_json": 1,
            "amazon_asin": 1, "amazon_title": 1, "amazon_price": 1, "amazon_rating": 1,
            "amazon_reviews": 1, "amazon_availability": 1, "weight_grams": 1, "weight_unit": 1,
            "packed_length": 1, "packed_width": 1, "packed_height": 1, "source_url": 1,
            "product_id": 1, "colour_code": 1}
        pipeline.append({"$project": product_source_fields})
        pipeline.extend([
            {"$group": {"_id": "$product_id", "first": {"$first": "$$ROOT"}, "variants": {"$sum": 1},
                         "total_qty": {"$sum": {"$ifNull": ["$quantity", 0]}},
                         "synced": {"$sum": {"$cond": [{"$eq": ["$shopify_status", "synced"]}, 1, 0]}}}},
            {"$set": {"product_status": {"$cond": [{"$eq": ["$synced", "$variants"]}, "✅ Sync",
                           {"$cond": [{"$gt": ["$synced", 0]}, "◐ Modified", "Not Sync"]}]}}}])
        if filters.get("shopify_product_status") not in (None, "", "All"):
            pipeline.append({"$match": {"product_status": filters["shopify_product_status"]}})
        pipeline.append({"$sort": {"first.updated_at": -1, "first.id": -1}})
        product_fields = {"_id": 0, "id": 1, "product_id": 1, "variants": 1, "total_qty": 1,
            "product_status": 1, "product_handle": 1, "item_name": 1, "model_name": 1, "brand": 1, "category": 1,
            "sub_category": 1, "grade": 1, "quantity": 1, "sku": 1, "images_json": 1,
            "description": 1, "amazon_about_this_item": 1, "whats_in_the_box": 1,
            "specifications_json": 1, "amazon_asin": 1, "amazon_title": 1, "amazon_price": 1,
            "amazon_rating": 1, "amazon_reviews": 1, "amazon_availability": 1, "capacity": 1,
            "capacity_unit": 1, "weight_grams": 1, "weight_unit": 1, "packed_length": 1,
            "packed_width": 1, "packed_height": 1, "source_url": 1, "created_at": 1}
        internal_cleanup = {"_id": 0, "_c": 0, "_sc": 0, "_b": 0, "_g": 0,
                            "search_terms": 0, "item_name_search": 0, "model_name_search": 0}
        product_projection = ([] if include_all else [{"$project": product_fields}]) + [{"$project": internal_cleanup}]
        variant_projection = ([] if include_all else [{"$project": variant_fields}]) + [{"$project": internal_cleanup}]
        product_rows = [{"$skip": page * size}, {"$limit": size},
                {"$replaceRoot": {"newRoot": {"$mergeObjects": ["$first", {"product_id": "$_id",
                    "variants": "$variants", "total_qty": "$total_qty", "product_status": "$product_status"}]}}}] + product_projection
        pipeline.extend([{"$facet": {"rows": product_rows,
                "count": [{"$count": "n"}]}}])
    else:
        variant_rows = [{"$skip": page * size}, {"$limit": size}] + variant_projection
        pipeline.extend([{"$facet": {"rows": variant_rows,
                            "count": [{"$count": "n"}]}}])
    result = next(_db()["inventory"].aggregate(pipeline, allowDiskUse=True), {})
    rows, count = result.get("rows", []), result.get("count", [])
    total = int(count[0]["n"]) if count else 0
    metrics = _db()["inventory"].aggregate([{"$match": match}, {"$group": {"_id": None,
        "records": {"$sum": 1}, "units": {"$sum": {"$ifNull": ["$quantity", 0]}},
        "in_stock": {"$sum": {"$cond": [{"$gt": ["$quantity", 0]}, 1, 0]}},
        "out_stock": {"$sum": {"$cond": [{"$eq": ["$quantity", 0]}, 1, 0]}}}}], allowDiskUse=True)
    stats = next(metrics, {})
    return rows, total, {k: stats.get(k, 0) for k in ("records", "units", "in_stock", "out_stock")}


def inventory_filter_options():
    coll = _db()["inventory"]
    dates = [row["_id"] for row in coll.aggregate([
        {"$match": {"created_at": {"$type": "string"}}},
        {"$group": {"_id": {"$substrCP": ["$created_at", 0, 10]}}},
        {"$sort": {"_id": -1}}, {"$limit": 500}], allowDiskUse=True) if row.get("_id")]
    colours = sorted(value for value in coll.distinct("colour_code") if value)
    return {"dates": dates, "colours": colours}


def inventory_for_products(handles=None, row_ids=None, item_names=None):
    query = {"$or": []}
    if handles:
        query["$or"].append({"product_handle": {"$in": list(handles)}})
    if row_ids:
        query["$or"].append({"id": {"$in": [int(v) for v in row_ids]}})
    if item_names:
        query["$or"].append({"item_name": {"$in": list(item_names)}, "$or": [
            {"product_handle": None}, {"product_handle": ""}, {"product_handle": {"$exists": False}}]})
    if not query["$or"]:
        return []
    rows = list(_db()["inventory"].aggregate(_inventory_lookup_pipeline(query)))
    for row in rows:
        row.pop("search_terms", None)
    return rows


def dashboard_inventory():
    db = _db()
    fields = {"_id": 0, "id": 1, "sku": 1, "item_name": 1, "product_handle": 1,
              "created_at": 1, "updated_at": 1, "created_by": 1, "modified_by": 1,
              "quantity": 1, "selling_price": 1, "category_id": 1, "sub_category_id": 1,
              "brand_id": 1}
    rows = list(db["inventory"].find({}, fields).sort([("updated_at", DESCENDING), ("id", DESCENDING)]))
    lookups = (("categories", "category_id", "category"),
               ("sub_categories", "sub_category_id", "sub_category"),
               ("brands", "brand_id", "brand"))
    for collection, foreign_key, label in lookups:
        ids = {row.get(foreign_key) for row in rows if row.get(foreign_key) is not None}
        names = {item["id"]: item.get("name") for item in
                 db[collection].find({"id": {"$in": list(ids)}}, {"id": 1, "name": 1})} if ids else {}
        for row in rows:
            row[label] = names.get(row.get(foreign_key))
    return rows


def dashboard_summary(report_user="All users"):
    db = _db()
    match = {"created_by": report_user} if report_user != "All users" else {}
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    start = datetime.combine(today, time.min, ZoneInfo("Asia/Kolkata")).astimezone(timezone.utc).isoformat(timespec="seconds")
    end = (datetime.fromisoformat(start) + timedelta(days=1)).isoformat(timespec="seconds")
    stages = [{"$match": match}, {"$facet": {
        "totals": [{"$group": {"_id": None, "records": {"$sum": 1},
                                  "units": {"$sum": {"$ifNull": ["$quantity", 0]}},
                                  "zero_stock": {"$sum": {"$cond": [{"$eq": ["$quantity", 0]}, 1, 0]}}}},
                    {"$project": {"_id": 0, "records": 1, "units": 1, "zero_stock": 1}}],
        "skus": [{"$match": {"sku": {"$nin": [None, ""]}}}, {"$sort": {"sku": 1}},
                 {"$group": {"_id": "$sku"}}, {"$count": "n"}],
        "today": [{"$match": {"created_at": {"$gte": start, "$lt": end}}},
                  {"$group": {"_id": {"$cond": [{"$and": [{"$ne": ["$product_handle", None]}, {"$ne": ["$product_handle", ""]}]}, "$product_handle", {"$concat": ["inventory:", {"$toString": "$id"}]}]}}},
                  {"$count": "n"}],
        "recent": [{"$sort": {"updated_at": -1, "id": -1}}, {"$limit": 10},
                    {"$lookup": {"from": "brands", "localField": "brand_id", "foreignField": "id", "as": "_brand"}},
                    {"$lookup": {"from": "categories", "localField": "category_id", "foreignField": "id", "as": "_category"}},
                    {"$lookup": {"from": "sub_categories", "localField": "sub_category_id", "foreignField": "id", "as": "_sub"}},
                    {"$project": {"_id": 0, "sku": 1, "item_name": 1, "quantity": 1, "selling_price": 1,
                                   "created_by": 1, "modified_by": 1, "updated_at": 1,
                                   "brand": {"$arrayElemAt": ["$_brand.name", 0]},
                                   "category": {"$arrayElemAt": ["$_category.name", 0]},
                                   "sub_category": {"$arrayElemAt": ["$_sub.name", 0]}}}]
    }}]
    data = next(db["inventory"].aggregate(stages, allowDiskUse=True), {})
    totals = (data.get("totals") or [{}])[0]
    return {"records": totals.get("records", 0), "units": totals.get("units", 0),
            "unique_skus": (data.get("skus") or [{}])[0].get("n", 0),
            "products_today": (data.get("today") or [{}])[0].get("n", 0),
            "zero_stock": totals.get("zero_stock", 0), "recent": data.get("recent", [])}


def get_inventory_by_id(row_id):
    row = next(_db()["inventory"].aggregate(_inventory_lookup_pipeline({"id": int(row_id)})), None)
    if not row:
        raise ValueError("Inventory record not found.")
    return row


def update_variant_details(row_id, changes, actor):
    coll = _db()["inventory"]
    row = _clean(coll.find_one({"id": int(row_id)}))
    if not row:
        raise ValueError("Inventory record not found.")
    allowed = ("quantity", "mrp", "purchase_price", "selling_price", "osp", "lot_number", "variant_image")
    values = {key: changes.get(key, row.get(key)) for key in allowed}
    if int(values["quantity"]) < 0:
        raise ValueError("Quantity cannot be negative.")
    values["quantity"] = int(values["quantity"])
    sku = row.get("sku", "")
    if "grade_id" in changes or "colour_names" in changes:
        grade_id = changes.get("grade_id", row.get("grade_id"))
        grade_id = int(grade_id) if grade_id not in (None, "") else None
        if not grade_id:
            raise ValueError("Grade is required.")
        old_colours = _json_value(row.get("colours_json"), [])
        colour_names = sorted({str(name).strip() for name in (changes.get("colour_names", old_colours) or [])
                               if str(name).strip()}, key=str.casefold)
        if not colour_names:
            raise ValueError("Select at least one colour.")
        if (grade_id != row.get("grade_id") or
                sorted((str(name) for name in old_colours), key=str.casefold) != colour_names):
            grade = _master("grades", grade_id) if grade_id else None
            if grade_id and not grade:
                raise ValueError("Selected grade is inactive or unavailable.")
            colours = []
            for name in colour_names:
                colour = _master_named("colours", name)
                if not colour:
                    raise ValueError(f"Colour '{name}' is inactive or unavailable.")
                colours.append(colour)
            colours.sort(key=lambda item: item["name"].casefold())
            category = _master("categories", row.get("category_id"))
            subcategory = _master("sub_categories", row.get("sub_category_id")) if row.get("sub_category_id") else None
            brand = _master("brands", row.get("brand_id"))
            if not category or not brand:
                raise ValueError("The variant category or brand is no longer available.")
            colour_code_value = "".join(re.sub(r"\s+", "", color["code"]).upper() for color in colours)
            sku = generate_sku((subcategory or category)["code"], brand["code"], row.get("item_name", ""),
                row.get("model_name", ""), grade["code"] if grade else "", colour_code_value, _abbreviations())
            duplicate = coll.find_one({"sku": sku, "id": {"$ne": int(row_id)}}, {"_id": 1}, collation=_CI)
            if duplicate:
                raise ValueError(f"SKU {sku} is already assigned to another inventory variant.")
            values.update({"grade_id": grade_id, "colour_code": colour_code_value,
                           "colours_json": json.dumps([color["name"] for color in colours]), "sku": sku,
                           "search_terms": [sku.casefold(), str(row.get("item_name") or "").casefold(),
                                            str(row.get("model_name") or "").casefold()]})
    sku_changed = sku != row.get("sku", "")
    previous_sku = row.get("shopify_previous_sku")
    if sku_changed and previous_sku and sku.casefold() == str(previous_sku).casefold():
        previous_sku = None
    elif sku_changed and row.get("shopify_pushed_at"):
        previous_sku = previous_sku or row.get("sku")
    status = "modified" if row.get("shopify_status") == "synced" or sku_changed else row.get("shopify_status")
    values.update({"sku": sku, "shopify_previous_sku": previous_sku, "shopify_status": status,
        "updated_at": _sql.now(), "modified_by": _actor(actor)})
    coll.update_one({"id": int(row_id)}, {"$set": values})
    _audit(actor, "inventory", row_id, "update_variant_details", old=row, new=values)
    return sku


def get_product_by_handle(product_handle):
    if not product_handle:
        return None
    row = _db()["inventory"].find_one({"product_handle": product_handle}, sort=[("id", ASCENDING)])
    return _clean(row)


def replace_taxonomy(rows):
    coll = _db()["taxonomy_categories"]
    operations = [{"gid": row["gid"], "name": row["name"], "full_name": row["full_name"],
                   "name_search": str(row["name"]).casefold(),
                   "full_name_search": str(row["full_name"]).casefold()}
                  for row in rows if row.get("gid")]
    coll.delete_many({})
    if operations:
        coll.insert_many(operations, ordered=False)


def list_taxonomy_leaves():
    return list(_db()["taxonomy_categories"].find(
        {}, {"_id": 0, "gid": 1, "name": 1, "full_name": 1}, collation=_CI
    ).sort("name", ASCENDING))


def taxonomy_count():
    return _db()["taxonomy_categories"].estimated_document_count()


def search_taxonomy(query, limit=50):
    q = (query or "").strip()
    if not q:
        return []
    escaped = re.escape(q.casefold())
    coll = _db()["taxonomy_categories"]
    fields = {"_id": 0, "gid": 1, "name": 1, "full_name": 1}
    prefix = list(coll.find({"$or": [{"name_search": {"$regex": "^" + escaped}},
                                      {"full_name_search": {"$regex": "^" + escaped}}]}, fields)
                  .sort([("name_search", ASCENDING), ("full_name_search", ASCENDING)]).limit(int(limit)))
    if len(prefix) >= int(limit):
        return prefix
    seen = {row["gid"] for row in prefix}
    remaining = int(limit) - len(prefix)
    try:
        fallback = list(coll.find({"$text": {"$search": q}}, {**fields, "score": {"$meta": "textScore"}})
                        .sort([("score", {"$meta": "textScore"})]).limit(remaining))
    except Exception:
        fallback = []
    matches = [{k: v for k, v in row.items() if k != "score"}
               for row in fallback if row["gid"] not in seen]
    if len(matches) < remaining:
        # Text search may miss partial words or older taxonomy documents that
        # predate the normalized fields. Search inside the leaf/path as a
        # bounded fallback (the taxonomy collection is small, unlike inventory).
        substring = re.escape(q.casefold())
        try:
            partial = list(coll.find({"$or": [
                {"name_search": {"$regex": substring}},
                {"full_name_search": {"$regex": substring}},
                {"name": {"$regex": re.escape(q), "$options": "i"}},
                {"full_name": {"$regex": re.escape(q), "$options": "i"}},
            ]}, fields).limit(remaining - len(matches)))
        except Exception:
            partial = []
        matches.extend(row for row in partial if row["gid"] not in seen
                       and row["gid"] not in {item["gid"] for item in matches})
    return prefix + matches[:remaining]


def update_inventory(row_id, changes, actor):
    coll = _db()["inventory"]
    row = _clean(coll.find_one({"id": int(row_id)}))
    if not row:
        raise ValueError("Inventory record not found.")
    specs = changes.get("specifications", _json_value(row.get("specifications_json"), {}))
    images = changes.get("images", _json_value(row.get("images_json"), []))
    values = {"item_name": changes["item_name"], "model_name": changes["model_name"],
              "search_terms": [str(row.get("sku") or "").casefold(), str(changes["item_name"]).casefold(), str(changes["model_name"] or "").casefold()],
              "item_name_search": str(changes["item_name"]).casefold(), "model_name_search": str(changes["model_name"] or "").casefold(),
              "quantity": changes["quantity"], "mrp": changes["mrp"], "purchase_price": changes["purchase_price"],
              "selling_price": changes["selling_price"], "specifications_json": json.dumps(specs, ensure_ascii=False),
              "images_json": json.dumps(images, ensure_ascii=False), "updated_at": _sql.now(), "modified_by": _actor(actor)}
    for field in ("lot_number", "source_url", "osp", "capacity", "capacity_unit", "amazon_asin", "amazon_title",
                  "amazon_price", "amazon_rating", "amazon_reviews", "amazon_availability", "description",
                  "amazon_about_this_item", "variant_image", "whats_in_the_box", "weight_grams", "weight_unit",
                  "packed_length", "packed_width", "packed_height"):
        values[field] = changes.get(field, row.get(field, "" if field == "variant_image" else None))
    coll.update_one({"id": int(row_id)}, {"$set": values})
    _audit(actor, "inventory", row_id, "update", old=row, new=changes)


def update_product_content(row_ids, changes, actor):
    if not str(changes.get("model_name") or "").strip():
        raise ValueError("Model name is required.")
    if not row_ids:
        return
    phys = extract_physical_from_specs(changes["specifications"]) if changes.get("specifications") is not None else {}
    coll = _db()["inventory"]
    rows = [_clean(row) for row in coll.find({"id": {"$in": [int(rid) for rid in row_ids]}})]
    operations = []
    audits = []
    audit_ids = _ids("audit_log", len(rows))
    for row, audit_id in zip(rows, audit_ids):
        row_id = row["id"]
        values = {"updated_at": _sql.now(), "modified_by": _actor(actor)}
        for field in ("model_name", "capacity", "capacity_unit", "description", "amazon_about_this_item",
                      "whats_in_the_box", "source_url", "shopify_category"):
            if field in changes:
                values[field] = changes[field]
        if "model_name" in changes:
            values["search_terms"] = [str(row.get("sku") or "").casefold(), str(row.get("item_name") or "").casefold(),
                                      str(changes["model_name"] or "").casefold()]
            values["model_name_search"] = str(changes["model_name"] or "").casefold()
        if changes.get("specifications") is not None:
            values["specifications_json"] = json.dumps(changes["specifications"], ensure_ascii=False)
        for key in ("weight_grams", "weight_unit", "packed_length", "packed_width", "packed_height"):
            values[key] = changes.get(key) if changes.get(key) is not None else phys.get(key, row.get(key))
        operations.append(UpdateOne({"id": int(row_id)}, {"$set": values}))
        audits.append({"id": audit_id, "user_id": actor.get("id") if actor else None,
                       "username": _actor(actor), "entity_type": "inventory", "entity_id": row_id,
                       "action": "update_content", "old_value": None,
                       "new_value": _compact_audit_value(changes),
                       "created_at": _sql.now(), "created_by": _actor(actor)})
    if operations:
        coll.bulk_write(operations, ordered=False)
        _db()["audit_log"].insert_many(audits, ordered=True)


def audit_rows(limit=100, offset=0):
    coll = _db()["audit_log"]
    total = coll.count_documents({})
    fields = {"_id": 0, "id": 1, "username": 1, "entity_type": 1, "entity_id": 1,
              "action": 1, "old_value": 1, "new_value": 1, "created_at": 1, "created_by": 1}
    rows = list(coll.find({}, fields).sort("id", DESCENDING).skip(int(offset)).limit(int(limit)))
    return rows, total


def bulk_add_master(kind, records, actor):
    if kind not in _MASTER_KINDS:
        raise ValueError("Bulk import is not supported for sub-categories (use the form instead).")
    coll = _db()[kind]
    results, seen_names, seen_codes = [], set(), set()
    existing_names = {str(v).casefold() for v in coll.distinct("name")}
    existing_codes = {str(v).casefold() for v in coll.distinct("code")} if kind != "abbreviations" else set()
    pending = []
    for row_num, record in enumerate(records, start=2):
        name = str(record.get("name", "") or "").strip()
        code = str(record.get("code", "") or "").strip().upper()
        if not name or not code:
            results.append({"row": row_num, "name": name, "status": "Skipped", "detail": "Both name and code are required."}); continue
        if name.casefold() in seen_names:
            results.append({"row": row_num, "name": name, "status": "Skipped", "detail": "Duplicate name within CSV."}); continue
        if code.casefold() in seen_codes:
            results.append({"row": row_num, "name": name, "status": "Skipped", "detail": "Duplicate code within CSV."}); continue
        seen_names.add(name.casefold()); seen_codes.add(code.casefold())
        if name.casefold() in existing_names:
            results.append({"row": row_num, "name": name, "status": "Skipped", "detail": "Name already exists."}); continue
        if kind != "abbreviations" and code.casefold() in existing_codes:
            results.append({"row": row_num, "name": name, "status": "Skipped", "detail": "Code already exists."}); continue
        existing_names.add(name.casefold())
        existing_codes.add(code.casefold())
        pending.append((row_num, name, code))
        results.append({"row": row_num, "name": name, "status": "Imported", "detail": "Added successfully."})
    if pending:
        ids = _ids(kind, len(pending))
        audit_ids = _ids("audit_log", len(pending))
        timestamp = _sql.now()
        docs, audit_docs = [], []
        for (row_num, name, code), rid, audit_id in zip(pending, ids, audit_ids):
            doc = {"id": rid, "name": name, "code": code, "active": 1, "created_at": timestamp,
                   "updated_at": timestamp, "created_by": _actor(actor), "modified_by": None}
            if kind == "abbreviations": doc["priority"] = 0
            docs.append(doc)
            audit_docs.append({"id": audit_id, "user_id": actor.get("id") if actor else None,
                "username": _actor(actor), "entity_type": kind, "entity_id": rid, "action": "bulk_create",
                "old_value": None, "new_value": json.dumps({"name": name, "code": code}, ensure_ascii=False),
                "created_at": timestamp, "created_by": _actor(actor)})
        coll.insert_many(docs, ordered=True)
        _db()["audit_log"].insert_many(audit_docs, ordered=True)
    _clear_master_cache(kind)
    return results


def bulk_add_sub_categories(records, actor):
    db = _db(); coll = db["sub_categories"]
    cat_map = {row["name"].casefold(): row["id"] for row in db["categories"].find({"active": 1}, {"id": 1, "name": 1})}
    results, seen = [], set()
    existing_pairs = {(str(row.get("name", "")).casefold(), row.get("parent_id"))
                      for row in coll.find({}, {"name": 1, "parent_id": 1})}
    existing_names = {name for name, _ in existing_pairs}
    existing_codes = {str(value).casefold() for value in coll.distinct("code")}
    pending = []
    for row_num, record in enumerate(records, start=2):
        parent = str(record.get("parent", "") or "").strip(); name = str(record.get("name", "") or "").strip()
        code = str(record.get("code", "") or "").strip().upper()
        if not parent or not name or not code:
            results.append({"row": row_num, "parent": parent, "name": name, "status": "Skipped", "detail": "parent, name and code are all required."}); continue
        pid = cat_map.get(parent.casefold())
        if pid is None:
            results.append({"row": row_num, "parent": parent, "name": name, "status": "Skipped", "detail": f"Parent category '{parent}' not found in categories table."}); continue
        key = (parent.casefold(), name.casefold())
        if key in seen:
            results.append({"row": row_num, "parent": parent, "name": name, "status": "Skipped", "detail": "Duplicate (parent + name) within CSV."}); continue
        seen.add(key)
        if (name.casefold(), pid) in existing_pairs or name.casefold() in existing_names:
            results.append({"row": row_num, "parent": parent, "name": name, "status": "Skipped", "detail": "Sub-category already exists under this parent."}); continue
        if code.casefold() in existing_codes:
            results.append({"row": row_num, "parent": parent, "name": name, "status": "Skipped", "detail": f"Code '{code}' already exists."}); continue
        existing_pairs.add((name.casefold(), pid)); existing_names.add(name.casefold()); existing_codes.add(code.casefold())
        pending.append((row_num, parent, name, code, pid))
        results.append({"row": row_num, "parent": parent, "name": name, "status": "Imported", "detail": "Added successfully."})
    if pending:
        ids = _ids("sub_categories", len(pending)); audit_ids = _ids("audit_log", len(pending)); timestamp = _sql.now()
        docs, audit_docs = [], []
        for (_, parent, name, code, pid), rid, audit_id in zip(pending, ids, audit_ids):
            docs.append({"id": rid, "name": name, "code": code, "parent_id": pid, "active": 1,
                         "created_at": timestamp, "updated_at": timestamp, "created_by": _actor(actor), "modified_by": None})
            audit_docs.append({"id": audit_id, "user_id": actor.get("id") if actor else None,
                "username": _actor(actor), "entity_type": "sub_categories", "entity_id": rid,
                "action": "bulk_create", "old_value": None,
                "new_value": json.dumps({"parent": parent, "name": name, "code": code}, ensure_ascii=False),
                "created_at": timestamp, "created_by": _actor(actor)})
        coll.insert_many(docs, ordered=True)
        db["audit_log"].insert_many(audit_docs, ordered=True)
    return results


def inventory_suggestions(field, query=""):
    if field not in ("item_name", "model_name"):
        raise ValueError("Unsupported suggestion field")
    coll = _db()["inventory"]
    q = (query or "").strip()
    condition = {field: {"$exists": True, "$nin": [None, ""]}}
    if q:
        condition[field + "_search"] = {"$regex": "^" + re.escape(q.casefold())}
    limit = 10 if q else 200
    pipeline = [{"$match": condition}, {"$sort": {"updated_at": DESCENDING}}, {"$limit": 2000},
                {"$group": {"_id": "$" + field}},
                {"$addFields": {"_sort": {"$toLower": "$_id"}}},
                {"$sort": {"_sort": 1, "_id": 1}}, {"$limit": limit}]
    return [row["_id"] for row in coll.aggregate(pipeline) if str(row.get("_id", "")).strip()]


def sku_exists(sku):
    return _db()["inventory"].find_one({"sku": sku}, {"_id": 1}, collation=_CI) is not None


def update_shopify_status(row_ids, status):
    if row_ids:
        update = {"shopify_status": status, "shopify_pushed_at": _sql.now()}
        if status == "synced":
            update["shopify_previous_sku"] = None
        _db()["inventory"].update_many({"id": {"$in": [int(x) for x in row_ids]}},
                                       {"$set": update})


def mark_synced(id_to_qty):
    if not id_to_qty:
        return
    stamp = _sql.now()
    ops = [UpdateOne({"id": int(row_id)}, {"$set": {"shopify_status": "synced",
             "shopify_pushed_at": stamp, "shopify_synced_qty": int(qty), "shopify_previous_sku": None}})
           for row_id, qty in id_to_qty.items()]
    _db()["inventory"].bulk_write(ops, ordered=False)


def backfill_product_handles():
    coll = _db()["inventory"]
    categories = {row["id"]: row for row in _db()["categories"].find({}, {"id": 1, "code": 1})}
    subcats = {row["id"]: row for row in _db()["sub_categories"].find({}, {"id": 1, "code": 1})}
    brands = {row["id"]: row for row in _db()["brands"].find({}, {"id": 1, "code": 1})}
    abbr = list(_db()["abbreviations"].find({"active": 1}, {"name": 1, "code": 1, "priority": 1}))
    ops = []
    for row in coll.find({"$or": [{"product_handle": None}, {"product_handle": ""}, {"product_handle": {"$exists": False}}]}):
        cat = subcats.get(row.get("sub_category_id")) or categories.get(row.get("category_id")); brand = brands.get(row.get("brand_id"))
        if cat and brand:
            handle = generate_product_handle(cat.get("code", ""), brand.get("code", ""), row.get("item_name", ""), row.get("model_name", ""), abbr)
            ops.append(UpdateOne({"_id": row["_id"]}, {"$set": {"product_handle": handle}}))
    if ops: coll.bulk_write(ops, ordered=False)


def backfill_physical_from_specs():
    coll = _db()["inventory"]
    ops = []
    for row in coll.find({"$or": [{"weight_grams": None}, {"packed_length": None}]}):
        specs = _json_value(row.get("specifications_json"), {})
        phys = extract_physical_from_specs(specs)
        values = {}
        if row.get("weight_grams") is None and phys.get("weight_grams") is not None:
            values.update(weight_grams=phys["weight_grams"], weight_unit=phys.get("weight_unit"))
        if row.get("packed_length") is None and phys.get("packed_length") is not None:
            values.update(packed_length=phys["packed_length"], packed_width=phys.get("packed_width"), packed_height=phys.get("packed_height"))
        if values: ops.append(UpdateOne({"_id": row["_id"]}, {"$set": values}))
    if ops: coll.bulk_write(ops, ordered=False)
