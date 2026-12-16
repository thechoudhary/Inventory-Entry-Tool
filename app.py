import streamlit as st
import streamlit.components.v1 as components
import pandas as pd
import json
import re
import io as _io
import os
import uuid
import hashlib
import time
# Reload the local API so code edits are picked up on reruns. The Mongo client
# itself lives in mongo_runtime.py, outside the reloaded module, and is reused.
import importlib
import db as _db_module
importlib.reload(_db_module)
from db import (
    init_db, authenticate, create_user, list_users, set_user_active,
    list_master, add_master, bulk_add_master, bulk_add_sub_categories, update_master,
    list_inventory, inventory_page, inventory_browser, inventory_filter_options, inventory_for_products,
    dashboard_inventory, dashboard_summary, preview_variants, preview_variants_batch, save_inventory_variants,
    update_inventory, update_variant_details, get_inventory_by_id, get_product_by_handle, audit_rows,
    change_password, admin_count, deactivate_master, inventory_suggestions,
    list_sub_categories, update_shopify_status, update_product_content, mark_synced,
    list_taxonomy_leaves, taxonomy_count, replace_taxonomy, search_taxonomy,
)
from sku import generate_sku, colour_code, extract_physical_from_specs
from urllib.parse import urlparse
from pathlib import Path
from amazon_integration import fetch_amazon_product

image_sorter_component = components.declare_component(
    "inventory_image_sorter", path=str(Path(__file__).parent / "image_sorter")
)
autocomplete_component = components.declare_component(
    "inventory_autocomplete", path=str(Path(__file__).parent / "autocomplete")
)

st.set_page_config(page_title="Inventory & SKU Manager", page_icon="📦", layout="wide")

@st.cache_resource(show_spinner=False)
def _initialize_database_once(selected_backend):
    # Streamlit reruns this module after every widget interaction. Schema setup
    # issues many remote MySQL requests, so initialize once per server process.
    init_db()
    return True

_selected_backend = _db_module._backend()
_initialize_database_once(_selected_backend)

# Make the selected storage visible so local runs can be distinguished from
# the hosted MySQL deployment at a glance.
if _db_module._backend() == "sqlite":
    _sqlite_path = Path(os.environ.get("SQLITE_PATH", "inventory.db")).resolve()
    st.sidebar.caption(f"Database: Local SQLite · `{_sqlite_path}`")
elif _selected_backend == "mongodb":
    try:
        _mongo_database_name = st.secrets.get("mongodb", {}).get("database", "")
    except Exception:
        _mongo_database_name = os.environ.get("MONGODB_DATABASE", "MongoDB")
    st.sidebar.caption(f"Database: MongoDB · `{_mongo_database_name or 'configured'}`")
else:
    st.sidebar.caption("Database: AWS MySQL")

# ── Auto-seed admin from Streamlit secrets (Cloud deployment) ─────────────
# Set [admin] username and password in the Streamlit Cloud secrets manager.
# On a fresh DB the admin is created automatically; no setup_admin.py needed.
@st.cache_resource(show_spinner=False)
def _seed_admin_once(selected_backend):
    try:
        sec = st.secrets.get("admin", {})
        username, password = sec.get("username", ""), sec.get("password", "")
        if selected_backend == "mongodb":
            # Use a targeted count rather than opening a full inventory query.
            has_admin = _db_module._mongo_database()["users"].count_documents(
                {"role": "admin", "active": 1}, limit=1
            ) > 0
        else:
            has_admin = admin_count() > 0
        if username and password and not has_admin:
            from db import create_initial_admin
            create_initial_admin(username, password)
    except Exception:
        pass  # secrets not configured or admin already exists — ignore silently
    return True

_seed_admin_once(_selected_backend)

# ── ScraperAPI key (needed on Streamlit Cloud to bypass Amazon IP blocks) ─────
# Add SCRAPERAPI_KEY = "your_key" to Streamlit Cloud secrets.
# Free tier: https://www.scraperapi.com (1,000 requests/month)
_SCRAPERAPI_KEY = ""
try:
    _SCRAPERAPI_KEY = (
        st.secrets.get("SCRAPERAPI_KEY", "")
        or st.secrets.get("scraper", {}).get("api_key", "")
    )
except Exception:
    pass

# ── Global CSS ─────────────────────────────────────────────────────────────
st.markdown("""<style>
:root {
  --c-primary: #2563eb; --c-primary-dark: #1d4ed8;
  --c-border: #e2e8f0; --c-surface: #f8fafc;
  --c-text: #0f172a; --c-muted: #64748b; --radius: 12px;
}
[data-testid="stAppViewContainer"] > .main { background: #f1f5f9; }
.main .block-container { padding-top: 2.5rem !important; padding-bottom: 3rem !important; max-width: 1200px; }

/* Sidebar */
[data-testid="stSidebar"] { background: #0f172a !important; border-right: 1px solid #1e293b; }
[data-testid="stSidebar"] p,[data-testid="stSidebar"] span,
[data-testid="stSidebar"] label,[data-testid="stSidebar"] div { color: #94a3b8 !important; }
[data-testid="stSidebar"] strong,[data-testid="stSidebar"] b { color: #f1f5f9 !important; }

/* Metrics */
[data-testid="metric-container"] {
  background:#fff !important; border:1px solid var(--c-border) !important;
  border-radius:var(--radius) !important; padding:1rem 1.25rem !important;
  box-shadow:0 1px 3px rgba(0,0,0,.05) !important;
  border-left:4px solid var(--c-primary) !important; border-top:none !important;
}
[data-testid="metric-container"] [data-testid="stMetricValue"] { font-size:1.75rem !important; font-weight:700 !important; color:var(--c-text) !important; }
[data-testid="metric-container"] [data-testid="stMetricLabel"] { font-size:0.68rem !important; font-weight:700 !important; text-transform:uppercase !important; letter-spacing:0.07em !important; color:var(--c-muted) !important; }

/* Buttons */
.stButton > button[kind="primary"], .stFormSubmitButton > button[kind="primary"] {
  background:var(--c-primary) !important; border:none !important;
  border-radius:8px !important; font-weight:600 !important; height:2.5rem !important;
}
.stButton > button[kind="primary"]:hover,.stFormSubmitButton > button[kind="primary"]:hover { background:var(--c-primary-dark) !important; }
.stButton > button[kind="secondary"] { border:1.5px solid var(--c-border) !important; border-radius:8px !important; background:#fff !important; }
.stDownloadButton > button { border-radius:8px !important; font-size:0.82rem !important; font-weight:600 !important; }

/* Forms / Expanders / Alerts */
[data-testid="stForm"] { background:#fff; border:1px solid var(--c-border); border-radius:var(--radius); padding:1.5rem 1.75rem; box-shadow:0 1px 3px rgba(0,0,0,.04); }
[data-testid="stExpander"] { border:1px solid var(--c-border) !important; border-radius:var(--radius) !important; background:#fff; }
[data-testid="stAlert"] { border-radius:8px !important; }
[data-testid="stDataFrame"] > div { border-radius:8px; overflow:hidden; }

/* Input labels */
.stTextInput label p,.stSelectbox label p,.stNumberInput label p,
.stMultiSelect label p,.stTextArea label p,.stFileUploader label p {
  font-size:0.72rem !important; font-weight:700 !important;
  letter-spacing:0.05em !important; text-transform:uppercase !important; color:#475569 !important;
}

/* Section dividers */
.erp-section { display:flex; align-items:center; gap:8px; padding:0.4rem 0 0.5rem; border-bottom:2px solid var(--c-border); margin:1.5rem 0 0.9rem; }
.erp-section-dot { width:7px; height:7px; border-radius:50%; background:var(--c-primary); flex-shrink:0; }
.erp-section-label { font-size:0.68rem; font-weight:700; letter-spacing:0.1em; text-transform:uppercase; color:#475569; }

/* Page header */
.erp-page-title { font-size:1.6rem; font-weight:700; color:var(--c-text); letter-spacing:-0.02em; margin:0 0 4px; }
.erp-page-subtitle { font-size:0.85rem; color:var(--c-muted); margin:0 0 1.5rem; }

/* Filter count */
.filter-count { font-size:0.75rem; color:var(--c-muted); margin:6px 0 -4px; font-weight:500; }
.amazon-header { background:#fff7ed; border:1px solid #fed7aa; border-radius:10px; padding:0.75rem 1.25rem; margin:0.75rem 0; display:flex; align-items:center; gap:10px; font-size:0.85rem; color:#9a3412; font-weight:600; }

/* Filter count */
.filter-count { font-size:0.75rem; color:var(--c-muted); margin:6px 0 -4px; font-weight:500; }
</style>""", unsafe_allow_html=True)


# ── Helpers ────────────────────────────────────────────────────────────────
def rerun(): st.rerun()
def logged_in(): return bool(st.session_state.get("user"))
def is_admin(): return logged_in() and st.session_state.user["role"] == "admin"

def require_admin():
    if not is_admin():
        st.error("You do not have permission to access this section.")
        st.stop()

def master_options(kind): return list_master(kind, active_only=True)


@st.cache_data(ttl=60, show_spinner=False)
def _cached_master(kind):
    return list_master(kind, active_only=True)


@st.cache_data(ttl=60, show_spinner=False)
def _cached_sub_categories(category_id):
    return list_sub_categories(category_id=category_id, active_only=True)


@st.cache_data(ttl=60, show_spinner=False)
def _cached_inventory_suggestions(field):
    return inventory_suggestions(field)


@st.cache_data(ttl=60, show_spinner=False)
def _cached_taxonomy_count():
    return taxonomy_count()


@st.cache_data(ttl=30, show_spinner=False)
def _cached_dashboard_summary(username):
    return dashboard_summary(username)


@st.cache_data(ttl=120, show_spinner=False)
def _cached_inventory_filter_options():
    return inventory_filter_options()


def _clear_add_inventory_caches():
    _cached_master.clear()
    _cached_sub_categories.clear()
    _cached_inventory_suggestions.clear()
    _cached_taxonomy_count.clear()
    _cached_inventory_filter_options.clear()

def option_labels(rows): return ["Select"] + [r["name"] for r in rows]


def _save_uploaded_image(uploaded) -> str:
    """Persist an uploaded image to static/uploads (content-hash filename) and
    return its local URL. The bytes are staged to Shopify only at push time."""
    _fhash = hashlib.md5(uploaded.getvalue()).hexdigest()
    _ext   = Path(uploaded.name).suffix.lower() or ".jpg"
    _fname = f"{_fhash}{_ext}"
    _udir  = Path(__file__).parent / "static" / "uploads"
    _udir.mkdir(parents=True, exist_ok=True)
    (_udir / _fname).write_bytes(uploaded.getvalue())
    return f"http://localhost:8501/app/static/uploads/{_fname}"


def _sync_taxonomy_from_dataset():
    """Download Shopify's published Standard Product Taxonomy and store its leaf
    categories. Returns the number of leaves loaded."""
    import requests, itertools
    url = "https://raw.githubusercontent.com/Shopify/product-taxonomy/main/dist/en/categories.json"
    data = requests.get(url, timeout=180).json()
    allcats = itertools.chain.from_iterable(v.get("categories", []) for v in data.get("verticals", []))
    leaves = [{"gid": c["id"], "name": c["name"], "full_name": c["full_name"]}
              for c in allcats if not c.get("children")]
    replace_taxonomy(leaves)
    _cached_taxonomy_count.clear()
    return len(leaves)


@st.cache_data(ttl=3600, show_spinner=False)
def _lookup_shopify_category(leaf: str):
    """Resolve a Shopify taxonomy leaf to its full path for live validation.
    Returns the full path string, '' if no match, or None if Shopify is unreachable.
    Cached per leaf for an hour so typing doesn't hammer the API."""
    leaf = (leaf or "").strip()
    if not leaf:
        return ""
    try:
        from shopify_integration import ShopifyClient
        cfg   = st.secrets.get("shopify", {})
        store = cfg.get("store", "") or ""
        token = cfg.get("access_token", "") or ""
        cid   = cfg.get("client_id", "") or ""
        csec  = cfg.get("client_secret", "") or ""
        if not store or (not token and not (cid and csec)):
            return None
        client = ShopifyClient(store, access_token=token, client_id=cid, client_secret=csec)
        q = """query($s: String!) { taxonomy { categories(first: 10, search: $s) {
                 nodes { name fullName isLeaf } } } }"""
        nodes = client.graphql(q, {"s": leaf})["taxonomy"]["categories"]["nodes"]
        key = leaf.casefold()
        exact = [n for n in nodes if n.get("isLeaf") and str(n.get("name", "")).casefold() == key]
        if exact:
            return exact[0]["fullName"]
        leafs = [n for n in nodes if n.get("isLeaf")]
        return (leafs[0]["fullName"] if leafs else (nodes[0]["fullName"] if nodes else ""))
    except Exception:
        return None


@st.dialog("Add image for a variant")
def _upload_image_dialog():
    _ctx = st.session_state.get("_upload_dialog_ctx", {})
    _var_labels = _ctx.get("var_labels", [])
    _pool_key   = _ctx.get("pool_key")
    _vimgs_key  = _ctx.get("vimgs_key")
    _ckey_key   = _ctx.get("ckey_key")
    _first_sku  = _ctx.get("first_sku")
    _draft      = _ctx.get("draft", {})

    if not _var_labels:
        st.info("No variants found.")
        return

    _vi_sel = st.selectbox("Assign to variant", _var_labels, key="_dlg_variant_sel")
    _uf = st.file_uploader(
        "Choose image from computer",
        type=["jpg", "jpeg", "png", "webp"],
        key="_dlg_file_uploader",
    )
    if _uf is not None:
        st.image(_uf, width=180)
        if st.button("✅ Add to product images", type="primary", key="_dlg_add_btn"):
            _fhash = hashlib.md5(_uf.getvalue()).hexdigest()
            _ext   = Path(_uf.name).suffix.lower() or ".jpg"
            _fname = f"{_fhash}{_ext}"
            _udir  = Path(__file__).parent / "static" / "uploads"
            _udir.mkdir(parents=True, exist_ok=True)
            (_udir / _fname).write_bytes(_uf.getvalue())
            _img_url   = f"http://localhost:8501/app/static/uploads/{_fname}"
            _cur_pool  = st.session_state.get(_pool_key, list(_draft.get("images", [])))
            if _img_url not in _cur_pool:
                _cur_pool = list(_cur_pool) + [_img_url]
            st.session_state[_pool_key]  = _cur_pool
            _vi_idx = _var_labels.index(_vi_sel) if _vi_sel in _var_labels else 0
            _vimgs  = st.session_state.get(_vimgs_key, {})
            _vimgs[_vi_idx] = _img_url
            st.session_state[_vimgs_key] = _vimgs
            st.session_state[_ckey_key]  = f"{_first_sku}_u{len(_cur_pool)}"
            st.rerun()


def selected_id(rows, selected_name):
    for r in rows:
        if r["name"] == selected_name:
            return r["id"]
    return None

def clean_amazon_url(value):
    value = str(value or "").strip()
    match = re.search(r"https?://[^\s)\]]+", value)
    return match.group(0).replace("\\&","&").replace("\\_","_") if match else value

def sec(label, icon=""):
    st.markdown(
        f'<div class="erp-section"><span class="erp-section-dot"></span>'
        f'<span class="erp-section-label">{icon} {label}</span></div>',
        unsafe_allow_html=True)

def page_header(title, subtitle=""):
    st.markdown(
        f'<div class="erp-page-title">{title}</div>'
        + (f'<div class="erp-page-subtitle">{subtitle}</div>' if subtitle else ""),
        unsafe_allow_html=True)

def validate_prices(mrp, selling, purchase, prefix=""):
    """Raise ValueError if price order is violated. Skips zeros."""
    if mrp > 0 and selling > 0 and mrp < selling:
        raise ValueError(f"{prefix}MRP (₹{mrp:.0f}) must be ≥ Selling Price (₹{selling:.0f}).")
    if selling > 0 and purchase > 0 and selling < purchase:
        raise ValueError(f"{prefix}Selling Price (₹{selling:.0f}) must be ≥ Purchase Price (₹{purchase:.0f}).")

def normalize_amazon_data(data):
    specs = data.get("specifications", {}) or {}
    if isinstance(specs, str):
        try: specs = json.loads(specs)
        except Exception: specs = {"Specifications": specs}
    images = data.get("images", []) or []
    cleaned = []
    for u in images:
        url = clean_amazon_url(u)
        if url and url not in cleaned: cleaned.append(url)
    about = data.get("amazon_about_this_item", "") or ""
    if isinstance(about, list): about = json.dumps(about, ensure_ascii=False, indent=2)

    # Parse weight and packed dimensions from specs (shared, robust parser)
    _phys = extract_physical_from_specs(specs if isinstance(specs, dict) else {})
    weight_grams  = _phys["weight_grams"]
    weight_unit   = _phys["weight_unit"]
    packed_length = _phys["packed_length"]
    packed_width  = _phys["packed_width"]
    packed_height = _phys["packed_height"]

    # Parse what's in the box
    whats_in_the_box = str(data.get("whats_in_the_box") or "").strip()
    if not whats_in_the_box:
        for bkey in ("Included Components", "What's in the box", "In the Box", "Box Contents", "Whats in the box"):
            val = specs.get(bkey) or ""
            if val:
                whats_in_the_box = str(val)
                break

    return {
        "amazon_asin":            str(data.get("asin", "")         or ""),
        "amazon_title":           str(data.get("title", "")        or ""),
        "amazon_price":           str(data.get("price", "")        or ""),
        "amazon_rating":          str(data.get("rating", "")       or "").strip(),
        "amazon_reviews":         str(data.get("reviews", "")      or ""),
        "amazon_availability":    str(data.get("availability", "") or ""),
        "description":            str(data.get("description", "")  or ""),
        "amazon_about_this_item": str(about),
        "specifications": specs if isinstance(specs, dict) else {},
        "images": cleaned,
        "whats_in_the_box": whats_in_the_box,
        "weight_grams":  weight_grams,
        "weight_unit":   weight_unit,
        "packed_length": packed_length,
        "packed_width":  packed_width,
        "packed_height": packed_height,
    }

def _safe_json(val, fallback="[]"):
    if not isinstance(val, str): return json.loads(fallback)
    try: return json.loads(val or fallback)
    except Exception: return json.loads(fallback)

def _safe_str(val, fallback=""):
    return val if isinstance(val, str) else fallback

def build_shopify_rows(inv_rows):
    """Build a Shopify product import CSV grouped by product (Handle).

    Shopify requires all variants of the same product to share the same Handle.
    Product-level columns (Title, Body, Vendor, Tags …) appear only on the
    first row of each product group; subsequent rows carry only Handle + variant
    columns.  Images are distributed one-per-row; extra images beyond the number
    of variants get image-only rows at the end of the group.
    """
    from collections import OrderedDict

    def _make_handle(title):
        h = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
        return h or "product"

    # Step 1 — group by product_handle (stable product id = SKU without colour/grade).
    # Fall back to item_name for any legacy rows that have no handle yet.
    by_handle: OrderedDict = OrderedDict()
    for item in inv_rows:
        key = _safe_str(item.get("product_handle", "")).strip() \
            or _make_handle(_safe_str(item.get("item_name", "")))
        if key not in by_handle:
            by_handle[key] = []
        by_handle[key].append(item)

    # Step 2 — handle is the product_handle itself (already unique per product)
    products: OrderedDict = OrderedDict()
    for key, variants in by_handle.items():
        name = _safe_str(variants[0].get("item_name", ""))
        # Shopify handles must be lowercase slugs
        h = key.lower()
        products[h] = {"name": name, "handle": h, "variants": variants}

    rows = []

    for handle, product in products.items():
        variants = product["variants"]
        first    = variants[0]
        name_s   = product["name"]

        desc      = _safe_str(first.get("description"))
        seo_title = _safe_str(first.get("amazon_title")) or name_s

        # Tags: store + brand (Title case) + category + sub-category + all grades
        tag_parts = ["Bettr Stores"]
        _brand_tag = " ".join(w.capitalize() for w in _safe_str(first.get("brand")).split())
        if _brand_tag:
            tag_parts.append(_brand_tag)
        for _tf in ("category", "sub_category"):
            val = _safe_str(first.get(_tf))
            if val:
                tag_parts.append(val)
        for _v in variants:
            g = _safe_str(_v.get("grade"))
            if g and g not in tag_parts:
                tag_parts.append(g)
        tags = ", ".join(tag_parts)

        specs_raw = first.get("specifications_json") or "{}"
        try:
            specs_dict = json.loads(specs_raw) if isinstance(specs_raw, str) else (specs_raw or {})
            specs_str  = "\n".join(f"{k}: {v}" for k, v in specs_dict.items()) if specs_dict else ""
        except Exception:
            specs_str = ""

        # Collect all product images (union across all variants, deduplicated)
        all_images: list = []
        seen_imgs:  set  = set()
        for _v in variants:
            for img in _safe_json(_v.get("images_json"), "[]"):
                if img and img not in seen_imgs:
                    all_images.append(img)
                    seen_imgs.add(img)

        img_cursor = 0

        for v_idx, item in enumerate(variants):
            colours      = _safe_json(item.get("colours_json"), "[]")
            opt2_name    = "Color" if colours else ""
            opt2_value   = "; ".join(c.lower() for c in colours) if colours else ""
            color_meta   = "; ".join(c.lower() for c in colours) if colours else ""
            is_first_row = (v_idx == 0)

            cur_img     = all_images[img_cursor] if img_cursor < len(all_images) else ""
            cur_img_pos = img_cursor + 1          if img_cursor < len(all_images) else ""

            rows.append({
                "Handle":        handle,
                # Product-level columns — only on the first row of this product
                "Title":         name_s   if is_first_row else "",
                "Body (HTML)":   desc     if is_first_row else "",
                "Vendor":        _safe_str(first.get("brand"))        if is_first_row else "",
                "Type":          _safe_str(first.get("sub_category")) if is_first_row else "",
                "Tags":          tags     if is_first_row else "",
                "Published":     "TRUE"   if is_first_row else "",
                "Gift Card":     "FALSE"  if is_first_row else "",
                "Status":        "active" if is_first_row else "",
                "SEO Title":     seo_title  if is_first_row else "",
                "SEO Description": desc[:320] if is_first_row else "",
                "Key Features (product.metafields.custom.key_features)":
                    _safe_str(first.get("amazon_about_this_item")) if is_first_row else "",
                "Model  (product.metafields.custom.model)":
                    re.sub(r"\s{2,}", " ", re.sub(r"\b(?:19|20)\d{2}\b", "", _safe_str(first.get("model_name")))).strip(" -,/") if is_first_row else "",
                "Specifications (product.metafields.custom.specifications)":
                    specs_str if is_first_row else "",
                "What's Inside the Box (product.metafields.custom.whats_in_the_box)":
                    _safe_str(first.get("whats_in_the_box")) if is_first_row else "",
                # Option columns — on every variant row
                "Option1 Name":  "Grade",
                "Option1 Value": _safe_str(item.get("grade")) or "Default Title",
                "Option2 Name":  opt2_name,
                "Option2 Value": opt2_value,
                "Option2 Linked To": "",
                # Variant columns
                "Variant SKU":                  _safe_str(item.get("sku")),
                "Variant Inventory Qty":        item.get("quantity", 0),
                "Variant Price":                _safe_str(item.get("selling_price")) or "0",
                "Variant Compare At Price":     _safe_str(item.get("osp")),
                "Variant Inventory Tracker":    "shopify",
                "Variant Inventory Policy":     "deny",
                "Variant Fulfillment Service":  "manual",
                "Variant Requires Shipping":    "TRUE",
                "Variant Taxable":              "FALSE",
                "Variant HS Code":              _safe_str(item.get("hs_code")),
                "Variant Packed Dimension Unit": "cm",
                "Variant Grams":        item.get("weight_grams") or "",
                "Variant Weight Unit":  _safe_str(item.get("weight_unit")),
                "Variant Packed Length": item.get("packed_length") or "",
                "Variant Packed Width":  item.get("packed_width") or "",
                "Variant Packed Height": item.get("packed_height") or "",
                # Per-variant metafields
                "OSP (product.metafields.custom.osp)":              _safe_str(item.get("osp")),
                "Color (product.metafields.shopify.color-pattern)": color_meta,
                "Warehouse Location (product.metafields.custom.warehouse_location)": _safe_str(item.get("warehouse_location")),
                "Cost per item": _safe_str(item.get("purchase_price")),
                # Variant Image — pins a specific product-level image to this variant
                "Variant Image": item.get("variant_image") or "",
                # One image per row
                "Image Src":      cur_img,
                "Image Position": cur_img_pos,
                "Image Alt Text": name_s if cur_img else "",
            })

            if img_cursor < len(all_images):
                img_cursor += 1

        # Extra image-only rows for remaining images after all variants are covered
        while img_cursor < len(all_images):
            rows.append({
                "Handle":         handle,
                "Image Src":      all_images[img_cursor],
                "Image Position": img_cursor + 1,
                "Image Alt Text": f"{name_s} {img_cursor + 1}",
            })
            img_cursor += 1

    return pd.DataFrame(rows)


def _shopify_push_ui(push_rows):
    """Run the Shopify push and render results.
    Returns {"synced_ids": [...], "failed_ids": [...]} so callers can update DB.
    """
    sku_to_id  = {str(r.get("sku","")).strip(): r["id"] for r in push_rows if r.get("sku") and r.get("id")}
    # Snapshot the quantity at push time so synced_qty advances to exactly what we
    # pushed, not whatever the row holds later (guards a concurrent top-up).
    sku_to_qty = {str(r.get("sku","")).strip(): int(r.get("quantity") or 0) for r in push_rows if r.get("sku")}
    synced_qty_by_id, synced_status_only_ids, failed_ids = {}, [], []
    try:
        from shopify_integration import ShopifyClient, ShopifyAPIError
        _sh_cfg       = st.secrets.get("shopify", {})
        _sh_store     = _sh_cfg.get("store", "") or ""
        _sh_token     = _sh_cfg.get("access_token", "") or ""
        _sh_client_id = _sh_cfg.get("client_id", "") or ""
        _sh_secret    = _sh_cfg.get("client_secret", "") or ""
        if not _sh_store or (not _sh_token and not (_sh_client_id and _sh_secret)):
            st.error("Shopify credentials not configured. Add `[shopify]` store + client_id + client_secret to Streamlit secrets.")
            return {"synced_qty_by_id": {}, "synced_status_only_ids": [], "failed_ids": list(sku_to_id.values())}
        client = ShopifyClient(_sh_store, access_token=_sh_token, client_id=_sh_client_id, client_secret=_sh_secret)
        # One push occupies the synchronous Streamlit request for at most three minutes.
        client._operation_deadline = time.monotonic() + 180

        # Locally-uploaded images live at http://localhost:.../static/uploads/… which
        # Shopify's servers can't fetch. At push time, upload their bytes to Shopify's
        # staging bucket and swap the URL for the ingestable resourceUrl. A stable alt
        # (content-hash filename) lets re-pushes dedup instead of duplicating.
        _LOCAL_MARKER   = "/static/uploads/"
        _uploads_dir    = Path(__file__).parent / "static" / "uploads"
        _stage_cache    = {}   # local_url -> resourceUrl (upload each file once per push)
        alt_overrides   = {}   # resourceUrl -> stable alt
        def _resolve_img(url):
            if not isinstance(url, str) or _LOCAL_MARKER not in url:
                return url
            if url in _stage_cache:
                return _stage_cache[url]
            fname = url.split(_LOCAL_MARKER, 1)[1].split("?")[0]
            fpath = _uploads_dir / fname
            if not fpath.exists():
                st.caption(f"  ⚠ local image not found, skipped: {fname}")
                return url
            try:
                _low  = fname.lower()
                _mime = ("image/png" if _low.endswith(".png")
                         else "image/webp" if _low.endswith(".webp") else "image/jpeg")
                resource_url = client.stage_upload(fpath.read_bytes(), fname, _mime)
            except Exception as _e:
                st.caption(f"  ⚠ image upload failed for {fname}: {_e}")
                return url
            _stage_cache[url]            = resource_url
            alt_overrides[resource_url]  = "img_local_" + fname.rsplit(".", 1)[0]
            return resource_url

        def _rewrite_row_images(row):
            try:
                _imgs = json.loads(row.get("images_json") or "[]")
            except Exception:
                _imgs = []
            if isinstance(_imgs, list) and _imgs:
                row["images_json"] = json.dumps([_resolve_img(u) for u in _imgs])
            if row.get("variant_image"):
                row["variant_image"] = _resolve_img(row["variant_image"])

        def _group_key(r):
            h = str(r.get("product_handle", "")).strip().casefold()
            if h:
                return (h,)
            return (
                str(r.get("item_name","")).casefold().strip(),
                str(r.get("model_name","")).casefold().strip(),
                str(r.get("brand","")).casefold().strip(),
            )

        groups = {}
        for row in push_rows:
            # Delta to add to Shopify = units received since the last successful push.
            row["inventory_delta"] = int(row.get("quantity") or 0) - int(row.get("shopify_synced_qty") or 0)
            _rewrite_row_images(row)
            k = _group_key(row)
            groups.setdefault(k, []).append(row)
        group_list = list(groups.values())

        st.info(f"Pushing {len(push_rows)} SKU(s) as {len(group_list)} product(s) to Shopify…")
        prog = st.progress(0)
        results, errors = [], []
        for idx, group in enumerate(group_list):
            if time.monotonic() >= client._operation_deadline:
                errors.extend({"skus": str(r.get("sku", "?")), "error": "Push time budget reached; retry this product.", "group": [r]}
                              for pending in group_list[idx:] for r in pending)
                break
            try:
                res = client.upsert_product_group(group, alt_overrides=alt_overrides)
                results.append(res)
            except Exception as exc:
                skus = ", ".join(str(r.get("sku","?")) for r in group)
                errors.append({"skus": skus, "error": str(exc), "group": group})
            prog.progress((idx + 1) / len(group_list))

        prog.empty()
        if results:
            total_created = sum(len(r["created"]) for r in results)
            total_updated = sum(len(r["updated"]) for r in results)
            st.success(f"Done — {len(results)} product(s) pushed · {total_created} SKU(s) created · {total_updated} SKU(s) updated.")
            for r in results:
                parts = []
                if r["created"]: parts.append(f"🆕 created: {', '.join(r['created'])}")
                if r["updated"]: parts.append(f"✏️ updated: {', '.join(r['updated'])}")
                img = r["images"]
                parts.append(f"images +{img['added']}/skip {img['skipped']}")
                st.markdown(f"[View product]({r['product_url']}) — {' · '.join(parts)}")
                if r.get("inventory_notes"):
                    for sku, note in r["inventory_notes"].items():
                        st.caption(f"  ⚠ inventory {sku}: {note}")
                inv_ok    = set(s.strip() for s in r.get("inventory_ok", []))
                inv_notes = r.get("inventory_notes", {}) or {}
                for sku in r["created"] + r["updated"]:
                    skey = sku.strip()
                    rid = sku_to_id.get(skey)
                    if not rid:
                        continue
                    _note = str(inv_notes.get(skey, ""))
                    if skey in inv_ok:
                        # Inventory actually applied → mark synced AND advance
                        # shopify_synced_qty to what we pushed (delta baseline).
                        synced_qty_by_id[rid] = sku_to_qty.get(skey, 0)
                    elif _note.startswith("skipped"):
                        # Product/variant IS on Shopify but inventory was skipped
                        # (write_inventory scope off). Mark synced for visibility, but
                        # DON'T advance synced_qty — so once the scope is granted the
                        # pending quantity still syncs as a delta.
                        synced_status_only_ids.append(rid)
                    else:
                        # A real inventory error — mark failed; delta preserved.
                        failed_ids.append(rid)
        if errors:
            st.error(f"{len(errors)} product(s) failed:")
            for e in errors:
                st.markdown(f"- **{e['skus']}**: {e['error']}")
                for row in e.get("group", []):
                    rid = sku_to_id.get(str(row.get("sku","")).strip())
                    if rid:
                        failed_ids.append(rid)
    except ImportError:
        st.error("shopify_integration.py not found.")
        failed_ids = list(sku_to_id.values())
    return {"synced_qty_by_id": synced_qty_by_id,
            "synced_status_only_ids": synced_status_only_ids,
            "failed_ids": failed_ids}


# ── Auth gate ───────────────────────────────────────────────────────────────
if not logged_in():
    _, col, _ = st.columns([1, 1.4, 1])
    with col:
        st.markdown('<br>', unsafe_allow_html=True)
        st.markdown(
            '<div style="text-align:center;font-size:2.5rem;margin-bottom:0.5rem">📦</div>'
            '<div style="text-align:center;font-size:1.5rem;font-weight:700;color:#0f172a;margin-bottom:0.25rem">Inventory Manager</div>'
            '<div style="text-align:center;font-size:0.85rem;color:#64748b;margin-bottom:1.5rem">Sign in to manage your products and SKUs</div>',
            unsafe_allow_html=True)
        with st.form("login"):
            username  = st.text_input("Username")
            password  = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Sign in", type="primary", use_container_width=True)
        if submitted:
            user = authenticate(username.strip(), password)
            if user:
                st.session_state.user = user
                rerun()
            else:
                st.error("Invalid username or password.")
        st.caption("Admin credentials are set via Streamlit secrets or the `setup_admin.py` script.")
    st.stop()


# ── Sidebar ─────────────────────────────────────────────────────────────────
user = st.session_state.user
with st.sidebar:
    st.markdown(
        '<div style="padding:0.5rem 0 1.25rem">'
        '<div style="font-size:1.1rem;font-weight:700;color:#f8fafc;letter-spacing:-0.01em">📦 Inventory Manager</div>'
        '</div>', unsafe_allow_html=True)
    st.markdown(
        f'<div style="background:#1e293b;border-radius:10px;padding:0.75rem 1rem;margin-bottom:1rem">'
        f'<div style="font-size:0.65rem;font-weight:700;letter-spacing:0.08em;text-transform:uppercase;color:#475569;margin-bottom:2px">Signed in as</div>'
        f'<div style="font-size:0.95rem;font-weight:600;color:#f1f5f9">{user["username"]}</div>'
        f'<div style="font-size:0.72rem;color:#64748b;margin-top:2px">'
        f'{"🔑 Admin" if user["role"] == "admin" else "👤 Standard"}'
        f'</div></div>', unsafe_allow_html=True)

    pages = ["Dashboard", "Inventory", "Add Inventory", "Manage Shopify"]
    if is_admin():
        pages += ["Manage", "User Management", "Audit History"]

    if "nav_page" not in st.session_state:
        st.session_state.nav_page = "Dashboard" if is_admin() else "Add Inventory"
    if st.session_state.nav_page not in pages:
        st.session_state.nav_page = pages[0]

    page = st.radio("Navigation", pages,
                    index=pages.index(st.session_state.nav_page),
                    key="nav_radio", label_visibility="collapsed")
    st.session_state.nav_page = page
    st.markdown('<div style="height:1rem"></div>', unsafe_allow_html=True)
    if st.button("Sign out", use_container_width=True):
        st.session_state.clear(); rerun()


# ── Dashboard ────────────────────────────────────────────────────────────────
if page == "Dashboard":
    page_header("Dashboard", "Overview of your inventory.")

    # Admins can scope the dashboard to one inventory creator. Standard users
    # only see their own report when using the dashboard.
    report_user = "All users"
    if is_admin():
        user_names = sorted({str(row["username"]) for row in list_users()})
        report_user = st.selectbox("Dashboard report", ["All users"] + user_names,
                                   key="dashboard_report_user")
    else:
        report_user = str(user.get("username", ""))

    summary = _cached_dashboard_summary(report_user)

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Inventory Records", summary["records"])
    c2.metric("Total Units", summary["units"])
    c3.metric("Unique SKUs", summary["unique_skus"])
    c4.metric("Products Added Today", summary["products_today"])
    c5.metric("Zero-stock", summary["zero_stock"])

    sec("RECENT ACTIVITY")
    if not summary["recent"]:
        st.info("No inventory yet. Use **Add Inventory** to create your first item.")
    else:
        recent = pd.DataFrame(summary["recent"])
        show   = [c for c in ["sku","item_name","brand","sub_category","category","quantity",
                               "selling_price","created_by","modified_by","updated_at"] if c in recent.columns]
        st.dataframe(recent[show], use_container_width=True, hide_index=True, column_config={
            "sku":           st.column_config.TextColumn("SKU"),
            "item_name":     st.column_config.TextColumn("Item Name", width="large"),
            "brand":         st.column_config.TextColumn("Brand"),
            "sub_category":  st.column_config.TextColumn("Sub-Category"),
            "category":      st.column_config.TextColumn("Category"),
            "quantity":      st.column_config.NumberColumn("Qty", format="%d"),
            "selling_price": st.column_config.NumberColumn("Sell Price (₹)", format="%.0f"),
            "created_by":    st.column_config.TextColumn("Created By"),
            "modified_by":   st.column_config.TextColumn("Modified By"),
            "updated_at":    st.column_config.DatetimeColumn("Last Updated", format="DD MMM YYYY, HH:mm"),
        })


# ── Inventory ────────────────────────────────────────────────────────────────
elif page == "Inventory":
    page_header("Inventory", "Search, filter and manage inventory records.")

    if st.session_state.get("inv_push_rows"):
        _push_rows = st.session_state.pop("inv_push_rows")
        _status = _shopify_push_ui(_push_rows)
        if _status["synced_qty_by_id"]:
            mark_synced(_status["synced_qty_by_id"])
        if _status.get("synced_status_only_ids"):
            update_shopify_status(_status["synced_status_only_ids"], "synced")
        if _status["failed_ids"]:
            update_shopify_status(_status["failed_ids"], "failed")

    opts = _cached_inventory_filter_options()
    categories = [r["name"] for r in _cached_master("categories")]
    subcategories = [r["name"] for r in _cached_sub_categories(None)]
    brands = [r["name"] for r in _cached_master("brands")]
    grades = [r["name"] for r in _cached_master("grades")]
    sec("SEARCH & FILTER")
    search = st.text_input("Search", placeholder="Starts with SKU, item name or model", key="inv_search",
                           on_change=lambda: st.session_state.update(inv_prod_page=0, inv_var_page=0))
    f1, f2, f3, f4, f5 = st.columns(5)
    category = f1.selectbox("Category", ["All"] + categories, key="inv_category",
                            on_change=lambda: st.session_state.update(inv_prod_page=0, inv_var_page=0))
    sub_cat = f2.selectbox("Sub-Category", ["All"] + subcategories, key="inv_subcategory",
                           on_change=lambda: st.session_state.update(inv_prod_page=0, inv_var_page=0))
    brand = f3.selectbox("Brand", ["All"] + brands, key="inv_brand",
                         on_change=lambda: st.session_state.update(inv_prod_page=0, inv_var_page=0))
    grade = f4.selectbox("Grade", ["All"] + grades, key="inv_grade",
                         on_change=lambda: st.session_state.update(inv_prod_page=0, inv_var_page=0))
    colour = f5.selectbox("Colour", ["All"] + opts["colours"], key="inv_colour",
                           on_change=lambda: st.session_state.update(inv_prod_page=0, inv_var_page=0))
    g1, g2, g3 = st.columns(3)
    product_id = g1.text_input("Product ID", key="inv_product_id",
                               on_change=lambda: st.session_state.update(inv_prod_page=0, inv_var_page=0)) or "All"
    created_date = g2.selectbox("Created On", ["All"] + opts["dates"], key="inv_created_date",
                                on_change=lambda: st.session_state.update(inv_prod_page=0, inv_var_page=0))
    source_url = g3.selectbox("Source URL", ["All", "Has URL", "No URL"], key="inv_source_url",
                              on_change=lambda: st.session_state.update(inv_prod_page=0, inv_var_page=0))
    view = st.radio("View", ["Products", "Variants"], horizontal=True, key="inv_view",
                    help="Choose Variants to edit individual SKU quantities, prices, and lot numbers.")
    product_status = st.selectbox("Shopify Status", ["All", "✅ Sync", "◐ Modified", "Not Sync"],
                                  key="inv_product_status", disabled=(view == "Variants"))
    variant_status = st.selectbox("Variant Shopify Status", ["All", "Synced", "Modified", "Failed", "Not pushed"],
                                  key="inv_variant_status", disabled=(view == "Products"))
    filters = {"search": search, "category": category, "sub_category": sub_cat, "brand": brand,
               "grade": grade, "colour": colour, "product_id": product_id,
               "created_date": created_date, "source_url": source_url,
               "shopify_product_status": product_status,
               "shopify_status": {"Synced": "synced", "Modified": "modified", "Failed": "failed", "Not pushed": "not_pushed"}.get(variant_status)}
    is_products = view == "Products"
    # Keep bulk selection scoped to the active filter set; otherwise changing a
    # filter could leave invisible products selected for a later Shopify push.
    selection_scope = repr((search, category, sub_cat, brand, grade, colour, product_id,
                            created_date, source_url, product_status, variant_status, view))
    if st.session_state.get("inv_selection_scope") != selection_scope:
        st.session_state["inv_selected_products"] = {}
        st.session_state["inv_selection_scope"] = selection_scope
    page_key = "inv_prod_page" if is_products else "inv_var_page"
    page_no = int(st.session_state.get(page_key, 0))
    page_rows, total_rows, metrics = inventory_browser(filters, "products" if is_products else "variants", page_no, 25)
    total_pages = max(1, (total_rows + 24) // 25)
    if page_no >= total_pages:
        st.session_state[page_key] = max(0, total_pages - 1)
        rerun()

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Matching Records", metrics["records"])
    k2.metric("Matching Units", metrics["units"])
    k3.metric("In Stock", metrics["in_stock"])
    k4.metric("Out of Stock", metrics["out_stock"])
    st.caption(f"{total_rows} {'products' if is_products else 'variants'} · page {page_no + 1} of {total_pages}")

    if not page_rows:
        st.info("No inventory records match these filters.")
    elif is_products:
        selection = st.session_state.setdefault("inv_selected_products", {})
        page_data = []
        source_by_product = {row["product_id"]: row for row in page_rows}
        for row in page_rows:
            page_data.append({"Select": row["product_id"] in selection, "product_id": row["product_id"],
                "item_name": row.get("item_name", ""), "model_name": row.get("model_name", ""),
                "brand": row.get("brand", ""), "category": row.get("category", ""),
                "sub_category": row.get("sub_category", ""), "variants": row.get("variants", 0),
                "total_qty": row.get("total_qty", 0), "Shopify Status": row.get("product_status", "Not Sync")})
        edited = st.data_editor(pd.DataFrame(page_data), hide_index=True, use_container_width=True,
            key=f"inv_products_{page_no}_{hash(str(filters))}", column_config={
                "Select": st.column_config.CheckboxColumn("Select"),
                "product_id": st.column_config.TextColumn("Product ID", disabled=True),
                "item_name": st.column_config.TextColumn("Item", disabled=True),
                "model_name": st.column_config.TextColumn("Model", disabled=True),
                "brand": st.column_config.TextColumn("Brand", disabled=True),
                "category": st.column_config.TextColumn("Category", disabled=True),
                "sub_category": st.column_config.TextColumn("Sub-Category", disabled=True),
                "variants": st.column_config.NumberColumn("Variants", disabled=True),
                "total_qty": st.column_config.NumberColumn("Total Qty", disabled=True),
                "Shopify Status": st.column_config.TextColumn("Shopify Status", disabled=True)})
        for row in page_data:
            key = row["product_id"]
            chosen = bool(edited.loc[edited["product_id"] == key, "Select"].iloc[0])
            if chosen:
                source = source_by_product[key]
                selection[key] = {"handle": source.get("product_handle"), "name": source.get("item_name"), "id": source.get("id")}
            else:
                selection.pop(key, None)
        st.session_state["inv_selected_products"] = selection
        c1, c2, c3 = st.columns([1.4, 1, 1.6])
        if c1.button(f"🚀 Push selected ({len(selection)})", disabled=not selection, key="inv_push_selected"):
            handles = [v["handle"] for v in selection.values() if v.get("handle")]
            names = [v["name"] for v in selection.values() if not v.get("handle")]
            ids = [v["id"] for v in selection.values() if v.get("id")]
            st.session_state["inv_push_rows"] = inventory_for_products(handles, ids, names)
            rerun()
        c2.caption("Select products on any page; push loads all their variants.")
        with st.expander("Edit product content"):
            if page_rows:
                edit_pid = st.selectbox("Product", [r["product_id"] for r in page_rows], key=f"inv_edit_pid_{page_no}")
                selected_product = next(r for r in page_rows if r["product_id"] == edit_pid)
                full_product = inventory_for_products(
                    [selected_product["product_handle"]] if selected_product.get("product_handle") else [],
                    [selected_product["id"]] if selected_product.get("id") else [],
                    [] if selected_product.get("product_handle") else [selected_product.get("item_name", "")])
                if full_product:
                    rep = full_product[0]
                    locked = selected_product.get("product_status") != "Not Sync"
                    if locked:
                        st.info("Content is locked because this product already has a Shopify variant.")
                    with st.form(f"inv_content_form_{rep['id']}"):
                        a, b, c = st.columns([2, 1, 1])
                        edit_model = a.text_input("Model name *", rep.get("model_name") or "", disabled=locked)
                        edit_capacity = b.number_input("Capacity", min_value=0.0, value=float(rep.get("capacity") or 0), disabled=locked)
                        units = ["Select", "L", "mL", "kg", "g", "GB", "TB", "W", "kW", "Ah", "mAh", "pieces", "other"]
                        current_unit = rep.get("capacity_unit") or "Select"
                        edit_unit = c.selectbox("Capacity unit", units, index=units.index(current_unit) if current_unit in units else 0, disabled=locked)
                        edit_desc = st.text_area("Description", rep.get("description") or "", disabled=locked)
                        edit_about = st.text_area("About this item", rep.get("amazon_about_this_item") or "", disabled=locked)
                        edit_box = st.text_area("What's in the box", rep.get("whats_in_the_box") or "", disabled=locked)
                        edit_specs = st.text_area("Specifications JSON", json.dumps(_safe_json(rep.get("specifications_json"), "{}"), indent=2), disabled=locked)
                        edit_source = st.text_input("Source URL", rep.get("source_url") or "", disabled=locked)
                        edit_category = st.text_input("Shopify category", rep.get("shopify_category") or "", disabled=locked)
                        save_content = st.form_submit_button("Save product content", disabled=locked)
                    if save_content and not locked:
                        try:
                            if not edit_model.strip():
                                raise ValueError("Model name is required.")
                            specs = json.loads(edit_specs or "{}")
                            if not isinstance(specs, dict): raise ValueError("Specifications must be a JSON object.")
                            if edit_source.strip() and urlparse(clean_amazon_url(edit_source)).scheme not in ("http", "https"):
                                raise ValueError("Source URL must start with http:// or https://")
                            update_product_content([int(r["id"]) for r in full_product], {
                                "model_name": edit_model.strip(), "capacity": edit_capacity or None,
                                "capacity_unit": edit_unit if edit_unit != "Select" else None,
                                "description": edit_desc, "amazon_about_this_item": edit_about,
                                "whats_in_the_box": edit_box.strip() or None, "specifications": specs,
                                "source_url": clean_amazon_url(edit_source) if edit_source.strip() else None,
                                "shopify_category": edit_category.strip() or None}, user)
                            st.success("Product content saved."); rerun()
                        except Exception as exc:
                            st.error(str(exc))
    else:
        var_df = pd.DataFrame(page_rows)
        if "colours_json" in var_df:
            var_df["colours"] = var_df["colours_json"].apply(lambda v: ", ".join(_safe_json(v, "[]")) if isinstance(_safe_json(v, "[]"), list) else "")
        var_df["Stock Status"] = var_df["quantity"].apply(lambda q: "Out of Stock" if q == 0 else ("Low Stock" if q <= 3 else "In Stock"))
        show = [c for c in ["sku", "product_id", "item_name", "model_name", "brand", "grade", "colours", "colour_code",
            "quantity", "Stock Status", "mrp", "purchase_price", "selling_price", "shopify_status", "created_at"] if c in var_df]
        original_by_sku = {str(r.get("sku")): r for r in page_rows}
        edit_rows = var_df[[c for c in ["sku", "product_id", "item_name", "model_name", "brand", "grade", "quantity",
            "mrp", "purchase_price", "selling_price", "osp", "lot_number", "shopify_status"] if c in var_df]].copy()
        variant_config = {c: st.column_config.NumberColumn(c, disabled=False) for c in ["quantity", "mrp", "purchase_price", "selling_price", "osp"] if c in edit_rows}
        for c in edit_rows.columns:
            if c not in variant_config and c != "lot_number":
                variant_config[c] = st.column_config.TextColumn(c, disabled=True)
        edited_variants = st.data_editor(edit_rows, hide_index=True, use_container_width=True,
            key=f"inv_variants_{page_no}_{hash(str(filters))}_{st.session_state.get('inv_variant_editor_nonce', 0)}",
            column_config=variant_config)
        with st.expander("✏️ Edit variant details", expanded=False):
            _variant_skus = [str(row.get("sku", "")) for row in page_rows]
            _edit_sku = st.selectbox(
                "Choose variant",
                _variant_skus,
                format_func=lambda sku: f"{sku} · {original_by_sku[sku].get('item_name', '')}",
                key=f"inv_variant_detail_sku_{page_no}_{hash(str(filters))}",
            )
            _selected_variant = original_by_sku[_edit_sku]
            _grade_rows = _cached_master("grades")
            _grade_by_id = {int(row["id"]): row for row in _grade_rows}
            _current_grade_id = _selected_variant.get("grade_id")
            _grade_options = [None] + sorted(_grade_by_id)
            if _current_grade_id is not None and int(_current_grade_id) not in _grade_options:
                _grade_options.append(int(_current_grade_id))
            _grade_by_id.setdefault(int(_current_grade_id), {"name": _selected_variant.get("grade") or "Inactive grade"}) if _current_grade_id is not None else None
            _current_colours = _safe_json(_selected_variant.get("colours_json"), "[]")
            if not isinstance(_current_colours, list):
                _current_colours = []
            _colour_rows = _cached_master("colours")
            _colour_names = sorted({row["name"] for row in _colour_rows} | set(_current_colours), key=str.casefold)
            with st.form(f"inv_variant_detail_form_{_selected_variant['id']}"):
                _e1, _e2, _e3 = st.columns(3)
                _edit_quantity = _e1.number_input(
                    "Quantity", min_value=0, step=1,
                    value=int(_selected_variant.get("quantity") or 0))
                _edit_lot = _e2.text_input("Lot number", value=_selected_variant.get("lot_number") or "")
                _edit_grade_id = _e3.selectbox(
                    "Grade *", _grade_options,
                    index=_grade_options.index(int(_current_grade_id)) if _current_grade_id is not None else 0,
                    format_func=lambda gid: "Select a grade *" if gid is None else _grade_by_id.get(gid, {}).get("name", "Unknown grade"),
                    key=f"inv_variant_grade_{_selected_variant['id']}")
                _edit_colours = st.multiselect(
                    "Colours *", _colour_names, default=_current_colours,
                    key=f"inv_variant_colours_{_selected_variant['id']}")
                st.caption(f"SKU: {_edit_sku} · SKU updates automatically when you save a grade or colour change.")
                _e4, _e5, _e6, _e7 = st.columns(4)
                _edit_mrp = _e4.number_input("MRP", min_value=0.0, step=0.01, format="%.2f",
                    value=float(_selected_variant.get("mrp") or 0))
                _edit_purchase = _e5.number_input("Purchase price", min_value=0.0, step=0.01, format="%.2f",
                    value=float(_selected_variant.get("purchase_price") or 0))
                _edit_selling = _e6.number_input("Selling price", min_value=0.0, step=0.01, format="%.2f",
                    value=float(_selected_variant.get("selling_price") or 0))
                _edit_osp = _e7.number_input("OSP", min_value=0.0, step=0.01, format="%.2f",
                    value=float(_selected_variant.get("osp") or 0))
                _save_variant = st.form_submit_button("Save variant", type="primary")
            if _save_variant:
                try:
                    if _edit_grade_id is None:
                        raise ValueError("Grade is required.")
                    if not _edit_colours:
                        raise ValueError("Select at least one colour.")
                    _updated_sku = update_variant_details(int(_selected_variant["id"]), {
                    "quantity": int(_edit_quantity), "lot_number": _edit_lot.strip() or None,
                    "mrp": _edit_mrp or None, "purchase_price": _edit_purchase or None,
                    "selling_price": _edit_selling or None, "osp": _edit_osp or None,
                    "grade_id": _edit_grade_id, "colour_names": _edit_colours,
                    }, user)
                    st.success(f"Saved changes. Current SKU: {_updated_sku}")
                    rerun()
                except Exception as _variant_error:
                    st.error(str(_variant_error))
        if st.button("Save variant changes", key="inv_save_variants"):
            changed = 0
            for _, row in edited_variants.iterrows():
                original = original_by_sku.get(str(row["sku"]))
                if not original: continue
                changes = {}
                for key in ("quantity", "mrp", "purchase_price", "selling_price", "osp", "lot_number"):
                    if key not in row: continue
                    value, old_value = row[key], original.get(key)
                    if pd.isna(value) and (old_value is None or pd.isna(old_value)): continue
                    if value != old_value:
                        value = None if pd.isna(value) else (value.item() if hasattr(value, "item") else value)
                        changes[key] = value
                if changes:
                    update_variant_details(int(original["id"]), changes, user); changed += 1
            st.session_state["inv_variant_editor_nonce"] = st.session_state.get("inv_variant_editor_nonce", 0) + 1
            st.success(f"Updated {changed} variant(s).")
            rerun()

    p1, p2, p3 = st.columns([1, 3, 1])
    if p1.button("← Previous", disabled=page_no <= 0, key="inv_prev"):
        st.session_state[page_key] = page_no - 1; rerun()
    p2.caption(f"Page {page_no + 1} / {total_pages}")
    if p3.button("Next →", disabled=page_no >= total_pages - 1, key="inv_next"):
        st.session_state[page_key] = page_no + 1; rerun()

    export_key = (search, category, sub_cat, brand, grade, colour, product_id, created_date, source_url,
                  product_status if is_products else variant_status, view)
    if st.session_state.get("inv_export_key") != export_key:
        st.session_state.pop("inv_export_payloads", None)
        st.session_state["inv_export_key"] = export_key
    if st.button("Prepare full filtered exports", key="inv_prepare_exports"):
        with st.spinner("Preparing exports for the matching records…"):
            export_records = []
            if is_products and product_status != "All":
                page = 0
                handles, names, ids = [], [], []
                while True:
                    products, count, _ = inventory_browser(filters, "products", page, 100, include_all=True)
                    for row in products:
                        if row.get("product_handle"): handles.append(row["product_handle"])
                        else: names.append(row.get("item_name", "")); ids.append(row.get("id"))
                    page += 1
                    if page * 100 >= count: break
                export_records = inventory_for_products(handles, ids, names)
            else:
                page = 0
                while True:
                    batch, count, _ = inventory_browser(filters, "variants", page, 100, include_all=True)
                    export_records.extend(batch)
                    page += 1
                    if page * 100 >= count: break
            export_df = pd.DataFrame(export_records)
            shopify_export = build_shopify_rows(export_records)
            buf = _io.BytesIO(); export_df.to_excel(buf, index=False, engine="openpyxl")
            st.session_state["inv_export_payloads"] = {
                "csv": export_df.to_csv(index=False).encode("utf-8"), "xlsx": buf.getvalue(),
                "shopify": shopify_export.to_csv(index=False).encode("utf-8")}
    payloads = st.session_state.get("inv_export_payloads")
    if payloads:
        e1, e2, e3 = st.columns(3)
        e1.download_button("⬇ Full CSV", payloads["csv"], "inventory_export.csv", "text/csv", key="inv_export_csv")
        e2.download_button("⬇ Full Excel", payloads["xlsx"], "inventory_export.xlsx",
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", key="inv_export_xlsx")
        e3.download_button("⬇ Full Shopify CSV", payloads["shopify"], "shopify_import.csv", "text/csv", key="inv_export_shopify")


# ── Add Inventory ─────────────────────────────────────────────────────────────
elif page == "Add Inventory":
    page_header("Add Inventory", "Fill in product details, then fetch Amazon data and confirm to save.")

    cats    = _cached_master("categories")
    brands  = _cached_master("brands")
    grades  = _cached_master("grades")
    colours = _cached_master("colours")
    if not cats or not brands:
        st.warning("An administrator must add at least one active category and brand in **Manage** before inventory can be added.")

    # Form counter — incremented on save to reset all widgets
    if "add_form_counter" not in st.session_state:
        st.session_state.add_form_counter = 0
    fc = st.session_state.add_form_counter

    # ── PRODUCT IDENTITY ──────────────────────────────────────────────────────
    sec("PRODUCT IDENTITY")
    ai1, ai2 = st.columns(2)

    def _ac_field(col, key_name, label, placeholder):
        cur_text  = st.session_state.get(f"{key_name}_{fc}", "")
        all_suggs = _cached_inventory_suggestions(key_name)   # full list — JS filters locally
        with col:
            val = autocomplete_component(
                label=label, placeholder=placeholder,
                value=cur_text, suggestions=all_suggs,
                key=f"{key_name}_ac_{fc}",
                default={"text": "", "selected": False},
            )
        if isinstance(val, dict) and val.get("selected"):
            new_text = val.get("text", "")
            if new_text != cur_text:
                st.session_state[f"{key_name}_{fc}"] = new_text
                rerun()
        # Capture text typed directly even when not selected from dropdown
        if isinstance(val, dict) and val.get("text") and not val.get("selected"):
            st.session_state[f"{key_name}_{fc}"] = val["text"]
        return st.session_state.get(f"{key_name}_{fc}", "")

    item_name  = _ac_field(ai1, "item_name",  "Item Name *", "e.g. Washing Machine, Air Cooler")
    model_name = _ac_field(ai2, "model_name", "Model Name *", "e.g. Magic Clean 8kg, MAGCLE80")

    # Shopify category (leaf) — single mandatory dropdown of last-node names.
    shopify_category, shopify_category_id = "", ""
    if _cached_taxonomy_count() == 0:
        st.warning("Shopify taxonomy isn't synced yet — an admin can sync it in **Manage → Shopify Taxonomy**.")
    else:
        # One autocomplete field; each keystroke queries a bounded result set
        # from the database and the component displays suggestions underneath.
        _tax_query_key = f"shopcat_search_{fc}"
        _tax_selected_key = f"shopcat_selected_{fc}"
        _tax_results_key = f"shopcat_results_{fc}"
        _tax_component_key = f"shopcat_ac_{fc}"
        _tax_latest = st.session_state.get(_tax_component_key)
        _tax_query = st.session_state.get(_tax_query_key, "")
        _tax_component_value = (st.session_state.get(_tax_selected_key) or {}).get("label", _tax_query)
        if isinstance(_tax_latest, dict):
            _latest_text = str(_tax_latest.get("text", ""))
            if _tax_latest.get("selected"):
                _previous_match = st.session_state.get(_tax_results_key, {}).get(_latest_text)
                if _previous_match:
                    st.session_state[_tax_selected_key] = _previous_match
                _tax_component_value = _latest_text
            else:
                st.session_state.pop(_tax_selected_key, None)
                _tax_query = _latest_text
                _tax_component_value = _latest_text
                st.session_state[_tax_query_key] = _tax_query
        _tax_matches = search_taxonomy(_tax_query, limit=50) if len(_tax_query.strip()) >= 2 else []
        # Suggestions show only the leaf name. If Shopify has duplicate leaf
        # names, use the shortest full path to choose a stable category ID.
        _tax_by_label = {}
        for _tax_row in _tax_matches:
            _leaf = str(_tax_row["name"])
            _existing_leaf = _tax_by_label.get(_leaf)
            if not _existing_leaf or len(_tax_row.get("full_name", "")) < len(_existing_leaf.get("full_name", "")):
                _tax_by_label[_leaf] = _tax_row
        _tax_labels = list(_tax_by_label)
        st.session_state[_tax_results_key] = {
            label: {"gid": row["gid"], "name": row["name"],
                    "full_name": row["full_name"], "label": label}
            for label, row in _tax_by_label.items()
        }
        _tax_value = autocomplete_component(
            label="Search Shopify category *",
            placeholder="Start typing a category name…",
            value=_tax_component_value,
            suggestions=_tax_labels,
            server_search=True,
            key=_tax_component_key,
            default={"text": "", "selected": False},
        )
        if isinstance(_tax_value, dict):
            _new_tax_query = str(_tax_value.get("text", ""))
            if _tax_value.get("selected"):
                _chosen = _tax_by_label.get(_new_tax_query)
                if _chosen:
                    st.session_state[_tax_selected_key] = {
                        "gid": _chosen["gid"], "name": _chosen["name"],
                        "full_name": _chosen["full_name"], "label": _new_tax_query,
                    }
            else:
                st.session_state.pop(_tax_selected_key, None)
                st.session_state[_tax_query_key] = _new_tax_query
        _selected_tax = st.session_state.get(_tax_selected_key) or {}
        if _selected_tax.get("gid"):
            shopify_category_id = _selected_tax["gid"]
            shopify_category = _selected_tax["name"]

    # ── PRODUCT CLASSIFICATION ────────────────────────────────────────────────
    sec("PRODUCT CLASSIFICATION")
    ac1, ac2, ac3, ac4, ac5 = st.columns(5)
    category_name   = ac1.selectbox("Category *",   option_labels(cats),  key=f"cat_{fc}")
    selected_cat_id = selected_id(cats, category_name)
    sub_cats        = _cached_sub_categories(selected_cat_id) if selected_cat_id else []
    if not sub_cats:
        sub_cat_name = ac2.selectbox(
            "Sub-category",
            ["— select category first —" if not selected_cat_id else "— none configured —"],
            disabled=True, key=f"subcat_{fc}")
    else:
        sub_cat_name = ac2.selectbox("Sub-category", ["Select"] + [r["name"] for r in sub_cats],
                                     key=f"subcat_{fc}")
    brand_name    = ac3.selectbox("Brand *",      option_labels(brands), key=f"brand_{fc}")
    capacity      = ac4.number_input("Capacity", min_value=0.0, step=0.1, value=None,
                                     placeholder="0.00", format="%.2f", key=f"cap_{fc}")
    capacity_unit = ac5.selectbox("Capacity Unit",
                                  ["Select","L","mL","kg","g","GB","TB","W","kW","Ah","mAh","pieces","other"],
                                  key=f"unit_{fc}")

    # ── VARIANT CLASSIFICATION ────────────────────────────────────────────────
    sec("VARIANT CLASSIFICATION")

    if f"vrow_ids_{fc}" not in st.session_state:
        st.session_state[f"vrow_ids_{fc}"] = [0]
        st.session_state[f"vrow_nxt_{fc}"] = 1

    vrow_ids = st.session_state[f"vrow_ids_{fc}"]

    for row_idx, rid in enumerate(list(vrow_ids)):
        if row_idx > 0:
            st.markdown('<hr style="margin:0.5rem 0 0.25rem;border-color:#e2e8f0">', unsafe_allow_html=True)
        vh_l, vh_r = st.columns([9, 1])
        vh_l.markdown(
            f'<div style="font-size:0.72rem;font-weight:700;color:#2563eb;'
            f'text-transform:uppercase;letter-spacing:0.08em;margin-bottom:0.15rem">'
            f'Variant {row_idx + 1}</div>',
            unsafe_allow_html=True)
        if len(vrow_ids) > 1:
            if vh_r.button("✕ Remove", key=f"v_rm_{rid}_{fc}"):
                st.session_state[f"vrow_ids_{fc}"].remove(rid)
                rerun()
        va1, va2, va3 = st.columns([1.5, 1.5, 3])
        va1.text_input("LOT No",   placeholder="LOT-001",           key=f"v_lot_{rid}_{fc}")
        va2.selectbox("Grade *",   option_labels(grades),            key=f"v_grade_{rid}_{fc}")
        va3.multiselect("Colours *", [r["name"] for r in colours],  key=f"v_cols_{rid}_{fc}")
        vb1, vb2, vb3, vb4, vb5 = st.columns(5)
        vb1.number_input("Quantity *",   min_value=1,   step=1,   value=1,   key=f"v_qty_{rid}_{fc}")
        vb2.number_input("MRP (₹)",      min_value=0.0, step=1.0, value=None, placeholder="0.00", format="%.2f", key=f"v_mrp_{rid}_{fc}")
        vb3.number_input("Purchase (₹)", min_value=0.0, step=1.0, value=None, placeholder="0.00", format="%.2f", key=f"v_pur_{rid}_{fc}")
        vb4.number_input("Selling (₹)",  min_value=0.0, step=1.0, value=None, placeholder="0.00", format="%.2f", key=f"v_sell_{rid}_{fc}")
        vb5.number_input("OSP (₹)",      min_value=0.0, step=1.0, value=None, placeholder="0.00", format="%.2f", key=f"v_osp_{rid}_{fc}")
        vc1, vc2 = st.columns(2)
        vc1.text_input("HS Code", placeholder="6-digit (optional)", max_chars=10, key=f"v_hs_{rid}_{fc}")
        vc2.selectbox("Warehouse Location *", ["BS01-Retail", "BS01-WH01", "BS01-WH02"],
                      index=1, key=f"v_wh_{rid}_{fc}")

    st.markdown('<div style="height:0.25rem"></div>', unsafe_allow_html=True)
    if st.button("＋  Add variant", key=f"v_add_{fc}"):
        nxt = st.session_state[f"vrow_nxt_{fc}"]
        st.session_state[f"vrow_ids_{fc}"].append(nxt)
        st.session_state[f"vrow_nxt_{fc}"] = nxt + 1
        rerun()

    # ── SOURCE / AMAZON ───────────────────────────────────────────────────────
    sec("SOURCE / AMAZON")
    st.markdown(
        '<div class="amazon-header">🛒  Paste an Amazon product URL — the tool will fetch title, description, specs and images automatically.</div>',
        unsafe_allow_html=True)
    source_url = st.text_input("Amazon / Source URL", placeholder="https://www.amazon.in/dp/...", key=f"src_{fc}")

    st.markdown('<div style="height:0.5rem"></div>', unsafe_allow_html=True)

    # Collect variant inputs before button (widgets already rendered above)
    _vrow_ids_now = st.session_state.get(f"vrow_ids_{fc}", [0])
    _variant_inputs = [
        {
            "lot_number":       (st.session_state.get(f"v_lot_{_r}_{fc}",  "") or "").strip(),
            "grade_name":       st.session_state.get(f"v_grade_{_r}_{fc}", "Select"),
            "selected_colours": st.session_state.get(f"v_cols_{_r}_{fc}",  []) or [],
            "quantity":         int(st.session_state.get(f"v_qty_{_r}_{fc}",  1) or 1),
            "mrp":              float(st.session_state.get(f"v_mrp_{_r}_{fc}", 0.0) or 0.0),
            "purchase":         float(st.session_state.get(f"v_pur_{_r}_{fc}", 0.0) or 0.0),
            "selling":          float(st.session_state.get(f"v_sell_{_r}_{fc}", 0.0) or 0.0),
            "osp":              float(st.session_state.get(f"v_osp_{_r}_{fc}", 0.0) or 0.0),
            "hs_code":          (st.session_state.get(f"v_hs_{_r}_{fc}", "") or "").strip(),
            "warehouse_location": st.session_state.get(f"v_wh_{_r}_{fc}", "BS01-WH01"),
        }
        for _r in _vrow_ids_now
    ]

    if st.button("🔍  Fetch Amazon details & preview SKU", type="primary",
                 disabled=bool(st.session_state.get("add_preview"))):
        if not item_name.strip() or not model_name.strip() or category_name == "Select" or brand_name == "Select":
            st.error("Item name, model name, category and brand are required before fetching.")
        elif not shopify_category.strip():
            st.error("Shopify Category is required (enter the leaf, e.g. 'Washing Machines').")
        elif source_url and urlparse(clean_amazon_url(source_url)).scheme not in ("http","https"):
            st.error("Source URL must start with http:// or https://")
        else:
            try:
                for _idx, _vi in enumerate(_variant_inputs):
                    if _vi["grade_name"] == "Select":
                        raise ValueError(f"Variant {_idx + 1}: Grade is required.")
                    if not _vi["selected_colours"]:
                        raise ValueError(f"Variant {_idx + 1}: Select at least one colour.")
                    validate_prices(_vi["mrp"], _vi["selling"], _vi["purchase"],
                                    prefix=f"Variant {_idx + 1}: ")
                    _hs = (_vi.get("hs_code") or "").strip()
                    if _hs and not re.fullmatch(r"\d{6,13}", _hs):
                        raise ValueError(f"Variant {_idx + 1}: HS Code must be 6–13 digits (numbers only).")

                # Guard against duplicate variant rows (same grade + colours): they
                # generate the same SKU and would silently merge/double-count.
                _combo_seen = set()
                for _idx, _vi in enumerate(_variant_inputs):
                    _combo = (_vi["grade_name"], tuple(sorted(c.casefold() for c in _vi["selected_colours"])))
                    if _combo in _combo_seen:
                        raise ValueError(f"Variant {_idx + 1} duplicates another row's grade + colour — "
                                         "combine them into one row or change the grade/colour.")
                    _combo_seen.add(_combo)

                sub_cat_id = selected_id(sub_cats, sub_cat_name) if sub_cats and sub_cat_name not in (
                    "Select", "— none configured —", "— select category first —") else None

                all_variants = []
                _batch_inputs = [{
                    "grade_id": selected_id(grades, vi["grade_name"]) if vi["grade_name"] != "Select" else None,
                    "selected_colours": vi["selected_colours"], "quantity": vi["quantity"]}
                    for vi in _variant_inputs]
                _batch_previews = preview_variants_batch(item_name.strip(), model_name.strip(),
                    selected_cat_id, sub_cat_id, selected_id(brands, brand_name), _batch_inputs, user)
                for _vi, _v, _batch in zip(_variant_inputs, _batch_previews, _batch_inputs):
                    _g_id = _batch["grade_id"]
                    _v["grade_id"]       = _g_id
                    _v["grade_name"]     = _vi["grade_name"] if _vi["grade_name"] != "Select" else "—"
                    _v["mrp"]            = _vi["mrp"] or None
                    _v["purchase_price"] = _vi["purchase"] or None
                    _v["selling_price"]  = _vi["selling"] or None
                    _v["lot_number"]     = _vi["lot_number"] or None
                    _v["osp"]            = _vi["osp"] or None
                    _v["hs_code"]        = _vi.get("hs_code") or None
                    _v["warehouse_location"] = _vi.get("warehouse_location") or None
                    all_variants.append(_v)

                # Default amazon data
                amazon_data = {"amazon_asin":"","amazon_title":"","amazon_price":"","amazon_rating":"",
                               "amazon_reviews":"","amazon_availability":"","description":"",
                               "amazon_about_this_item":"","specifications":{},"images":[],
                               "whats_in_the_box":""}
                draft_capacity      = float(capacity) if capacity else None
                draft_capacity_unit = capacity_unit if capacity_unit != "Select" else None

                # If the PRODUCT already exists (by handle), we already have all its
                # content — reuse it and skip the Amazon fetch entirely.
                _handle = all_variants[0].get("product_handle") if all_variants else None
                _existing_product = get_product_by_handle(_handle)
                product_exists = bool(_existing_product)
                draft_shopify_category = (shopify_category or "").strip() or None
                draft_shopify_category_id = (shopify_category_id or "").strip() or None
                if product_exists and _existing_product.get("shopify_category"):
                    draft_shopify_category = _existing_product.get("shopify_category")
                    draft_shopify_category_id = _existing_product.get("shopify_category_id")

                if product_exists:
                    _ex = _existing_product
                    _specs = {}
                    try: _specs = json.loads(_ex.get("specifications_json") or "{}")
                    except Exception: pass
                    _images = []
                    try: _images = json.loads(_ex.get("images_json") or "[]")
                    except Exception: pass
                    amazon_data = {
                        "amazon_asin":            _ex.get("amazon_asin") or "",
                        "amazon_title":           _ex.get("amazon_title") or "",
                        "amazon_price":           _ex.get("amazon_price") or "",
                        "amazon_rating":          _ex.get("amazon_rating") or "",
                        "amazon_reviews":         _ex.get("amazon_reviews") or "",
                        "amazon_availability":    _ex.get("amazon_availability") or "",
                        "description":            _ex.get("description") or "",
                        "amazon_about_this_item": _ex.get("amazon_about_this_item") or "",
                        "specifications":         _specs,
                        "images":                 _images,
                        "whats_in_the_box":       _ex.get("whats_in_the_box") or "",
                    }
                    draft_capacity      = _ex.get("capacity")      if _ex.get("capacity") is not None else draft_capacity
                    draft_capacity_unit = _ex.get("capacity_unit") or draft_capacity_unit
                    _n_new = sum(1 for _v in all_variants if _v.get("current_quantity", 0) == 0)
                    st.success(
                        f"Existing product found ({_handle}) — reusing its saved details. "
                        + (f"Upload one image for each of the {_n_new} new variant(s) below."
                           if _n_new else "All selected variants already exist; just confirm the stock update."))
                else:
                    _any_new = any(_v.get("current_quantity", 0) == 0 for _v in all_variants)
                    if source_url and _any_new:
                        try:
                            with st.spinner("Fetching product details from Amazon — this may take up to 60 seconds…"):
                                raw_amazon = fetch_amazon_product(clean_amazon_url(source_url), proxy_api_key=_SCRAPERAPI_KEY or None)
                            scrape_err = raw_amazon.get("error", "")
                            if scrape_err:
                                st.warning(f"Amazon fetch issue: {scrape_err} — You can enter details manually.")
                            else:
                                amazon_data = normalize_amazon_data(raw_amazon)
                                st.success("Amazon details fetched. Review and edit below before saving.")
                        except Exception as _scrape_err:
                            st.warning(f"Amazon fetch failed: {_scrape_err} — You can enter details manually.")

                st.session_state.add_preview = {
                    "variants": all_variants,
                    "item_name": item_name.strip(), "model_name": model_name.strip(),
                    "product_handle": _handle,
                    "product_exists": product_exists,
                    "category_id": selected_cat_id, "sub_category_id": sub_cat_id,
                    "brand_id": selected_id(brands, brand_name),
                    "capacity": draft_capacity, "capacity_unit": draft_capacity_unit,
                    "shopify_category": draft_shopify_category,
                    "shopify_category_id": draft_shopify_category_id,
                    "source_url": clean_amazon_url(source_url) if source_url else None,
                    **amazon_data,
                }
            except Exception as e:
                st.error(str(e))

    # ── Review & save ─────────────────────────────────────────────────────────
    draft = st.session_state.get("add_preview")
    if draft:
        st.markdown('<hr style="margin:2rem 0 1rem;border-color:#e2e8f0">', unsafe_allow_html=True)
        variants     = draft["variants"]
        any_conflict = any(v.get("conflict", False) for v in variants)
        first_sku    = variants[0]["sku"]
        product_exists = bool(draft.get("product_exists"))

        # ── SKU summary tiles ─────────────────────────────────────────────────
        for _v in variants:
            if _v.get("conflict"):
                _icon, _msg = "⛔", "Attribute conflict — resolve and re-fetch"
                _bg, _border = "#fef2f2", "#fca5a5"
            elif _v.get("current_quantity", 0) > 0:
                _icon = "📦"
                _msg  = f"Add {_v['quantity_to_add']} to existing stock ({_v['current_quantity']} units)"
                _bg, _border = "#eff6ff", "#93c5fd"
            else:
                _icon = "✅"
                _msg  = f"New SKU — {_v['quantity_to_add']} unit(s)"
                _bg, _border = "#f0fdf4", "#86efac"
            st.markdown(
                f'<div style="background:{_bg};border:1px solid {_border};border-radius:8px;'
                f'padding:0.55rem 1rem;margin-bottom:0.3rem;display:flex;align-items:center;gap:0.75rem">'
                f'<span style="font-size:1.1rem">{_icon}</span>'
                f'<span style="font-family:monospace;font-weight:700;font-size:0.9rem">{_v["sku"]}</span>'
                f'<span style="font-size:0.82rem;color:#475569">{_msg}</span>'
                f'</div>',
                unsafe_allow_html=True)

        if any_conflict:
            st.error("⛔ One or more SKUs have attribute conflicts and cannot be saved.")

        # ── Product details ───────────────────────────────────────────────────
        sec("REVIEW — PRODUCT DETAILS")
        if product_exists:
            st.caption("🔒 Existing product — identity and shared details are locked; reusing saved data.")
        rv1, rv2 = st.columns(2)
        review_item_name  = rv1.text_input("Item name *", value=draft["item_name"],  key=f"rv_item_{first_sku}", disabled=product_exists)
        review_model_name = rv2.text_input("Model name",  value=draft["model_name"], key=f"rv_model_{first_sku}", disabled=product_exists)
        rc1, rc2 = st.columns(2)
        _unit_opts    = ["Select","L","mL","kg","g","GB","TB","W","kW","Ah","mAh","pieces","other"]
        _exist_unit   = draft.get("capacity_unit") or "Select"
        review_capacity  = rc1.number_input("Capacity", min_value=0.0, step=0.1,
                                            value=draft.get("capacity"), placeholder="0.00", format="%.2f",
                                            key=f"rv_cap_{first_sku}", disabled=product_exists)
        review_cap_unit  = rc2.selectbox("Capacity Unit", _unit_opts,
                                         index=_unit_opts.index(_exist_unit) if _exist_unit in _unit_opts else 0,
                                         key=f"rv_unit_{first_sku}", disabled=product_exists)
        review_source_url = st.text_input("Source URL", value=draft.get("source_url") or "",
                                          key=f"rv_src_{first_sku}", disabled=product_exists)
        review_shopify_category = st.text_input("Shopify Category (last node)",
                                          value=draft.get("shopify_category") or "",
                                          key=f"rv_shopcat_{first_sku}", disabled=True,
                                          help="Chosen in the form above; the full taxonomy path is sent on push.")

        # ── Per-variant review cards ──────────────────────────────────────────
        sec("REVIEW — VARIANT DETAILS")
        _rv_edits = []
        _variant_uploads = {}   # variant_idx → uploaded image (existing-product flow)
        for _i, _v in enumerate(variants):
            _is_conflict = _v.get("conflict", False)
            _card_bg     = "#fef2f2" if _is_conflict else "#f8fafc"
            st.markdown(
                f'<div style="background:{_card_bg};border:1px solid #e2e8f0;border-radius:10px;'
                f'padding:0.75rem 1rem 0.25rem;margin-bottom:0.5rem">'
                f'<div style="font-size:0.7rem;font-weight:700;color:#2563eb;text-transform:uppercase;'
                f'letter-spacing:0.08em;margin-bottom:0.4rem">'
                f'Variant {_i + 1} — {_v["sku"]}'
                f'<span style="font-weight:400;color:#64748b;margin-left:0.75rem">'
                f'Grade: {_v.get("grade_name","—")} · Colours: {_v.get("colours","—")}</span>'
                f'</div></div>',
                unsafe_allow_html=True)
            _c1, _c2 = st.columns(2)
            _rv_lot = _c1.text_input("LOT No",   value=_v.get("lot_number") or "", key=f"rv_lot_{_i}_{first_sku}")
            _rv_qty = _c2.number_input("Quantity", min_value=1, step=1,
                                       value=int(_v.get("quantity_to_add") or 1),
                                       key=f"rv_qty_{_i}_{first_sku}")
            _p1, _p2, _p3, _p4 = st.columns(4)
            _rv_mrp  = _p1.number_input("MRP (₹)",      min_value=0.0, step=1.0, format="%.2f",
                                        value=_v.get("mrp"), placeholder="0.00",
                                        key=f"rv_mrp_{_i}_{first_sku}")
            _rv_pur  = _p2.number_input("Purchase (₹)", min_value=0.0, step=1.0, format="%.2f",
                                        value=_v.get("purchase_price"), placeholder="0.00",
                                        key=f"rv_pur_{_i}_{first_sku}")
            _rv_sell = _p3.number_input("Selling (₹)",  min_value=0.0, step=1.0, format="%.2f",
                                        value=_v.get("selling_price"), placeholder="0.00",
                                        key=f"rv_sel_{_i}_{first_sku}")
            _rv_osp  = _p4.number_input("OSP (₹)",      min_value=0.0, step=1.0, format="%.2f",
                                        value=_v.get("osp"), placeholder="0.00",
                                        key=f"rv_osp_{_i}_{first_sku}")
            # Existing product → a per-variant photo is only needed for COLOUR variants.
            # Grade-only variants (no colour) reuse the shared product image.
            if product_exists:
                _has_colour = str(_v.get("colours", "—")).strip() not in ("", "—") \
                              or str(_v.get("colour_code", "—")).strip() not in ("", "—")
                if _v.get("current_quantity", 0) > 0:
                    st.caption("📦 Existing variant — image unchanged, just adding stock.")
                elif not _has_colour:
                    st.caption("🎞 Grade-only variant — reuses the shared product image (no separate photo needed).")
                else:
                    _vimg_key = f"rv_vimg_{_i}_{first_sku}"
                    _has_img  = st.session_state.get(_vimg_key) is not None
                    st.markdown(
                        f'<div style="background:{"#ecfdf5" if _has_img else "#fff7ed"};'
                        f'border:1px solid {"#6ee7b7" if _has_img else "#fb923c"};border-radius:8px;'
                        f'padding:0.5rem 0.8rem;margin:0.3rem 0;font-size:0.82rem;font-weight:700;'
                        f'color:{"#065f46" if _has_img else "#9a3412"}">'
                        f'{"✅ Image added for this colour variant" if _has_img else "📷 Colour variant — upload a photo below"}'
                        f'</div>', unsafe_allow_html=True)
                    _up = st.file_uploader(f"Image for Variant {_i + 1} ({_v['sku']}) *",
                                           type=["jpg","jpeg","png","webp"],
                                           key=_vimg_key)
                    if _up is not None:
                        st.image(_up, width=140)
                        _variant_uploads[_i] = _up
            _rv_edits.append({
                "lot_number":     _rv_lot, "quantity_to_add": int(_rv_qty),
                "mrp":            _rv_mrp or None, "purchase_price": _rv_pur or None,
                "selling_price":  _rv_sell or None, "osp": _rv_osp or None,
            })

        # ── Amazon / product content ──────────────────────────────────────────
        sec("REVIEW — PRODUCT CONTENT" + ("  ·  reused from existing product (read-only)" if product_exists else ""))
        ra1, ra2 = st.columns(2)
        review_asin  = ra1.text_input("ASIN",         value=draft.get("amazon_asin",""),  key=f"rv_asin_{first_sku}", disabled=product_exists)
        review_title = ra2.text_input("Amazon title", value=draft.get("amazon_title",""), key=f"rv_atitle_{first_sku}", disabled=product_exists)
        ra3, ra4, ra5 = st.columns(3)
        review_amazon_price = ra3.text_input("Amazon price",  value=draft.get("amazon_price",""),  key=f"rv_aprice_{first_sku}", disabled=product_exists)
        review_rating       = ra4.text_input("Rating",        value=draft.get("amazon_rating",""), key=f"rv_rating_{first_sku}", disabled=product_exists)
        review_reviews      = ra5.text_input("Reviews count", value=draft.get("amazon_reviews",""),key=f"rv_reviews_{first_sku}", disabled=product_exists)
        review_avail        = st.text_input("Availability",   value=draft.get("amazon_availability",""), key=f"rv_avail_{first_sku}", disabled=product_exists)
        review_desc         = st.text_area("Description",     value=draft.get("description",""),   height=140, key=f"rv_desc_{first_sku}", disabled=product_exists)
        review_about        = st.text_area("About this item", value=draft.get("amazon_about_this_item",""), height=120, key=f"rv_about_{first_sku}", disabled=product_exists)
        specs_text          = st.text_area("Specifications (JSON)",
                                           value=json.dumps(draft.get("specifications",{}), ensure_ascii=False, indent=2),
                                           height=160, key=f"rv_specs_{first_sku}", disabled=product_exists)
        review_whats_in_box = st.text_area("What's inside the box", value=draft.get("whats_in_the_box",""), height=80, key=f"rv_witb_{first_sku}", disabled=product_exists)

        _vimgs_key = f"up_vimgs_{first_sku}"
        if not product_exists:
            sec("REVIEW — PRODUCT IMAGES")
            st.caption("Drag to reorder · First image is the cover · Hover a tile to remove · Click 📁 Add image to upload a local photo")

            # Maintain an image pool (Amazon images + locally uploaded) in session_state
            _pool_key  = f"img_pool_{first_sku}"
            _ckey_key  = f"img_ckey_{first_sku}"
            if _pool_key not in st.session_state:
                st.session_state[_pool_key]  = list(draft.get("images", []))
                st.session_state[_ckey_key]  = first_sku
                st.session_state[_vimgs_key] = {}  # variant_idx → image_url

            # Build variant labels before the component so we can pass them as context
            _var_labels = [
                f"Variant {_vi + 1} — {_vv.get('grade_name', '—')}"
                + (f" — {_vv.get('colours', '—')}" if _vv.get("colours", "—") != "—" else "")
                for _vi, _vv in enumerate(variants)
            ]

            edited_images = image_sorter_component(
                images=st.session_state[_pool_key],
                component_key=st.session_state[_ckey_key],
                default=st.session_state[_pool_key],
                key=f"rv_imgs_{st.session_state[_ckey_key]}",  # key changes with ckey → breaks stale action cache
            )
            # Component returns a list on normal edit, or {action:"upload_open"} when the
            # 📁 button is clicked.
            if isinstance(edited_images, dict) and edited_images.get("action") == "upload_open":
                st.session_state["_upload_dialog_ctx"] = {
                    "var_labels": _var_labels,
                    "pool_key":   _pool_key,
                    "vimgs_key":  _vimgs_key,
                    "ckey_key":   _ckey_key,
                    "first_sku":  first_sku,
                    "draft":      draft,
                }
                # Preserve current image list sent with the action
                _imgs_from_action = edited_images.get("images")
                if isinstance(_imgs_from_action, list):
                    st.session_state[_pool_key] = _imgs_from_action
                # Bump ckey NOW so the next render uses a different widget key and won't
                # see the stale {action:"upload_open"} cached value again.
                _dlg_n = st.session_state.get(f"_dlg_n_{first_sku}", 0) + 1
                st.session_state[f"_dlg_n_{first_sku}"] = _dlg_n
                st.session_state[_ckey_key] = f"{first_sku}_dlg{_dlg_n}"
                _upload_image_dialog()
            elif isinstance(edited_images, list):
                st.session_state[_pool_key] = edited_images
        else:
            sec("REVIEW — PRODUCT IMAGES  ·  existing (reused)")
            _ex_imgs = [u for u in (draft.get("images") or []) if isinstance(u, str) and u.strip()]
            if _ex_imgs:
                st.caption(f"{len(_ex_imgs)} existing product image(s) — reused automatically. "
                           "Add a per-variant photo above for each new variant.")
                try:
                    st.image(_ex_imgs[:8], width=90)
                except Exception:
                    st.caption("(image previews unavailable; they'll still attach on push)")
            else:
                st.caption("No shared product images on record — the per-variant photos above will be used.")
            edited_images = None


        st.markdown('<div style="height:0.75rem"></div>', unsafe_allow_html=True)
        col_save, col_cancel, _ = st.columns([1.5, 1, 4])
        if col_save.button("✅  Confirm & save", type="primary", disabled=any_conflict):
            try:
                if not review_item_name.strip():
                    raise ValueError("Item name is required.")
                if not review_model_name.strip():
                    raise ValueError("Model name is required.")
                if review_source_url.strip() and urlparse(clean_amazon_url(review_source_url)).scheme not in ("http","https"):
                    raise ValueError("Source URL must start with http:// or https://")
                specs = json.loads(specs_text or "{}")
                if not isinstance(specs, dict):
                    raise ValueError("Specifications must be a JSON object.")
                for _i, _ed in enumerate(_rv_edits):
                    validate_prices(
                        float(_ed.get("mrp") or 0),
                        float(_ed.get("selling_price") or 0),
                        float(_ed.get("purchase_price") or 0),
                        prefix=f"Variant {_i + 1}: ")

                if product_exists:
                    # Existing product: a photo is required only for NEW COLOUR variants;
                    # grade-only/existing variants reuse the shared product image.
                    _missing, _saved_imgs = [], {}
                    for _i, _v in enumerate(variants):
                        if _v.get("current_quantity", 0) > 0:
                            continue
                        _has_colour = str(_v.get("colours", "—")).strip() not in ("", "—") \
                                      or str(_v.get("colour_code", "—")).strip() not in ("", "—")
                        _up = _variant_uploads.get(_i)
                        if _up is not None:
                            _saved_imgs[_i] = _save_uploaded_image(_up)
                        elif _has_colour:
                            _missing.append(_i + 1)
                    if _missing:
                        raise ValueError(f"Upload an image for the colour variant(s): {', '.join(map(str, _missing))}.")
                    for _i, _v in enumerate(draft["variants"]):
                        if _i < len(_rv_edits):
                            _v.update(_rv_edits[_i])
                        if _i in _saved_imgs:
                            _v["variant_image"] = _saved_imgs[_i]
                    # draft already holds the existing product's content & images.
                else:
                    _saved_vimgs = st.session_state.get(_vimgs_key, {})
                    for _i, _v in enumerate(draft["variants"]):
                        if _i < len(_rv_edits):
                            _v.update(_rv_edits[_i])
                        _v["variant_image"] = _saved_vimgs.get(_i, "")
                    _final_imgs = edited_images if isinstance(edited_images, list) else st.session_state.get(_pool_key, draft.get("images", []))
                    ordered_images = []
                    for img_url in _final_imgs:
                        url = clean_amazon_url(img_url)
                        if url and urlparse(url).scheme in ("http","https") and url not in ordered_images:
                            ordered_images.append(url)
                    draft.update({
                        "item_name": review_item_name.strip(), "model_name": review_model_name.strip(),
                        "capacity": float(review_capacity) if review_capacity else None,
                        "capacity_unit": review_cap_unit if review_cap_unit != "Select" else None,
                        "source_url": clean_amazon_url(review_source_url) if review_source_url.strip() else None,
                        "shopify_category": draft.get("shopify_category"),
                        "shopify_category_id": draft.get("shopify_category_id"),
                        "amazon_asin": review_asin.strip(), "amazon_title": review_title.strip(),
                        "amazon_price": review_amazon_price.strip(), "amazon_rating": review_rating.strip(),
                        "amazon_reviews": review_reviews.strip(), "amazon_availability": review_avail.strip(),
                        "description": review_desc, "amazon_about_this_item": review_about,
                        "specifications": specs, "images": ordered_images,
                        "whats_in_the_box": review_whats_in_box.strip() or None,
                    })

                result = save_inventory_variants(draft, user)
                _clear_add_inventory_caches()
                for msg in result: st.success(msg)
                st.session_state.pop("add_preview", None)
                st.session_state.add_form_counter = fc + 1
                rerun()
            except Exception as e:
                st.error(f"Could not save: {e}")
        if col_cancel.button("✕  Cancel"):
            st.session_state.pop("add_preview", None); rerun()



# ── Manage ────────────────────────────────────────────────────────────────────
elif page == "Manage":
    require_admin()
    page_header("Manage Master Data",
                "Configure categories, sub-categories, brands, grades, colours and SKU abbreviations.")

    sec("SHOPIFY TAXONOMY")
    _tax_n = taxonomy_count()
    tcol1, tcol2 = st.columns([2, 1])
    tcol1.caption(f"{_tax_n:,} Shopify leaf categories stored — used by the Add Inventory category dropdown."
                  if _tax_n else "No Shopify taxonomy stored yet — sync it so the category dropdown works.")
    with tcol2:
        if st.button("🔄 Sync Shopify taxonomy", use_container_width=True):
            with st.spinner("Downloading Shopify's product taxonomy (~80 MB)…"):
                try:
                    _n = _sync_taxonomy_from_dataset()
                    st.success(f"Synced {_n:,} leaf categories.")
                    rerun()
                except Exception as e:
                    st.error(f"Taxonomy sync failed: {e}")

    kind_labels = {
        "categories":     "Categories",
        "sub_categories": "Sub-Categories",
        "brands":         "Brands",
        "grades":         "Grades",
        "colours":        "Colours",
        "abbreviations":  "Abbreviations",
    }
    kind = st.selectbox("Data type", list(kind_labels.keys()), format_func=lambda x: kind_labels[x])
    rows = list_sub_categories(category_id=None, active_only=False) if kind == "sub_categories" else list_master(kind, active_only=False)

    sec("ADD NEW RECORD")
    with st.form("add_master"):
        if kind == "abbreviations":
            original    = st.text_input("Original word or phrase *")
            replacement = st.text_input("Abbreviation (code) *")
            priority    = st.number_input("Priority (higher wins ties)", min_value=0, value=0, step=1)
            name, code, parent_id_add = original.strip(), replacement.strip().upper(), None
        elif kind == "sub_categories":
            cats_all      = list_master("categories", active_only=True)
            parent_choice = st.selectbox("Parent category *", option_labels(cats_all), key="add_sc_parent")
            parent_id_add = selected_id(cats_all, parent_choice) if parent_choice != "Select" else None
            mg1, mg2 = st.columns(2)
            name     = mg1.text_input("Sub-category name *")
            code     = mg2.text_input("Code *", placeholder="e.g. FTLWM").strip().upper()
            priority = 0
        else:
            mg1, mg2 = st.columns(2)
            name     = mg1.text_input("Name *")
            code     = mg2.text_input("Code *", placeholder="e.g. WM, ACO — required").strip().upper()
            priority, parent_id_add = 0, None
        add_btn = st.form_submit_button("Add record", type="primary")
    if add_btn:
        try:
            if not name.strip(): raise ValueError("Name is required.")
            if not code:         raise ValueError("Code is required.")
            add_master(kind, name.strip(), code, int(priority), user, parent_id=parent_id_add)
            _clear_add_inventory_caches()
            st.success("Record added.")
            rerun()
        except Exception as e:
            st.error(str(e))

    sec("BULK IMPORT")
    if kind == "sub_categories":
        st.caption("Upload a CSV with columns: `parent`, `name`, `code` — sub-categories are only added when the parent category exists.")
        _sc_required = ["parent", "name", "code"]
    else:
        st.caption("Upload a CSV with columns: `name` and `code` (both required).")
        _sc_required = ["name", "code"]
    uploaded_csv = st.file_uploader("Choose CSV file", type=["csv"], key=f"master_csv_{kind}")
    if uploaded_csv is not None:
        try:
            import io
            import_df = pd.read_csv(uploaded_csv, dtype=str, keep_default_na=False)
            norm_cols = {str(c).strip().casefold(): c for c in import_df.columns}
            missing = [r for r in _sc_required if r not in norm_cols]
            if missing:
                st.error(f"CSV is missing required column(s): {', '.join('`' + m + '`' for m in missing)}")
            else:
                rename_map = {norm_cols[r]: r for r in _sc_required}
                import_df  = import_df.rename(columns=rename_map)[_sc_required]
                st.dataframe(import_df.head(20), use_container_width=True, hide_index=True)
                st.caption(f"{len(import_df)} row(s) found.")
                if st.button("Import", type="primary", key=f"import_csv_{kind}"):
                    if kind == "sub_categories":
                        results = bulk_add_sub_categories(import_df.to_dict(orient="records"), user)
                    else:
                        results = bulk_add_master(kind, import_df.to_dict(orient="records"), user)
                    _clear_add_inventory_caches()
                    result_df = pd.DataFrame(results)
                    imported  = int((result_df["status"]=="Imported").sum()) if not result_df.empty else 0
                    skipped   = int((result_df["status"]=="Skipped").sum()) if not result_df.empty else 0
                    st.success(f"Import finished: {imported} imported, {skipped} skipped.")
                    st.session_state[f"import_results_{kind}"] = result_df.to_dict(orient="records")
                    rerun()
        except Exception as e:
            st.error(f"Could not read CSV: {e}")
    prev = st.session_state.get(f"import_results_{kind}")
    if prev:
        st.dataframe(pd.DataFrame(prev), use_container_width=True, hide_index=True)

    sec("EXISTING RECORDS")
    if rows:
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        if kind == "sub_categories":
            opts = {f"{r['name']} ({r['category_name']}) — {r['code']} (ID {r['id']})": r for r in rows}
        else:
            opts = {f"{r['name']} — {r.get('code') or ''} (ID {r['id']})": r for r in rows}
        selected = st.selectbox("Select record to update / deactivate", ["— select —"] + list(opts.keys()))
        if selected != "— select —":
            row = opts[selected]
            with st.form("update_master"):
                if kind == "sub_categories":
                    cats_all      = list_master("categories", active_only=True)
                    cur_parent    = next((c for c in cats_all if c["id"] == row["parent_id"]), None)
                    parent_opts   = option_labels(cats_all)
                    parent_idx    = parent_opts.index(cur_parent["name"]) if cur_parent and cur_parent["name"] in parent_opts else 0
                    new_par_name  = st.selectbox("Parent category *", parent_opts, index=parent_idx)
                    new_parent_id = selected_id(cats_all, new_par_name) if new_par_name != "Select" else row["parent_id"]
                    mu1, mu2 = st.columns(2)
                    new_name = mu1.text_input("Sub-category name *", row["name"])
                    new_code = mu2.text_input("Code *", row.get("code") or "")
                else:
                    new_parent_id = None
                    mu1, mu2 = st.columns(2)
                    new_name = mu1.text_input("Name *", row["name"])
                    new_code = mu2.text_input("Code *", row.get("code") or "")
                active  = st.checkbox("Active", value=bool(row["active"]))
                upd_btn = st.form_submit_button("Save changes", type="primary")
            if upd_btn:
                try:
                    update_master(kind, row["id"], new_name.strip(), new_code.strip().upper(), active, user, parent_id=new_parent_id)
                    _clear_add_inventory_caches()
                    st.success("Record updated.")
                    rerun()
                except Exception as e:
                    st.error(str(e))
    else:
        st.info("No records configured yet.")


# ── User Management ───────────────────────────────────────────────────────────
elif page == "User Management":
    require_admin()
    page_header("User Management", "Create accounts and manage access.")
    sec("CREATE USER")
    with st.form("create_user"):
        cu1,cu2,cu3 = st.columns(3)
        username  = cu1.text_input("Username")
        password  = cu2.text_input("Temporary password", type="password")
        role      = cu3.selectbox("Role", ["standard","admin"])
        submitted = st.form_submit_button("Create user", type="primary")
    if submitted:
        try:
            create_user(username.strip(), password, role, user)
            st.success("User created.")
            rerun()
        except Exception as e:
            st.error(str(e))

    sec("EXISTING USERS")
    users = list_users()
    if users:
        st.dataframe(pd.DataFrame(users), use_container_width=True, hide_index=True)
        opts     = {f"{u['username']} ({u['role']}) — ID {u['id']}": u for u in users}
        selected = st.selectbox("Select user to activate/deactivate", ["— select —"] + list(opts.keys()))
        if selected != "— select —":
            target  = opts[selected]
            desired = st.checkbox("Account active", value=bool(target["active"]), key=f"active_{target['id']}")
            if st.button("Save account status", type="primary"):
                try:
                    set_user_active(target["id"], desired, user)
                    st.success("Account status updated.")
                    rerun()
                except Exception as e:
                    st.error(str(e))


# ── Audit History ─────────────────────────────────────────────────────────────
elif page == "Audit History":
    require_admin()
    page_header("Audit History", "Full log of every create, update and status change.")
    _AUDIT_PAGE_SIZE = 100
    if "audit_page" not in st.session_state:
        st.session_state.audit_page = 0
    rows, total = audit_rows(limit=_AUDIT_PAGE_SIZE, offset=st.session_state.audit_page * _AUDIT_PAGE_SIZE)
    start = st.session_state.audit_page * _AUDIT_PAGE_SIZE + 1
    end   = min((st.session_state.audit_page + 1) * _AUDIT_PAGE_SIZE, total)
    st.caption(f"Showing {start}–{end} of {total} events")
    if rows:
        df_audit = pd.DataFrame(rows)
        st.dataframe(df_audit, use_container_width=True, hide_index=True)
        st.download_button("⬇ Download this page as CSV",
                           df_audit.to_csv(index=False).encode("utf-8"),
                           f"audit_history_page{st.session_state.audit_page+1}.csv", "text/csv")
    else:
        st.info("No audit events recorded yet.")
    nav1,_,nav3 = st.columns([1,4,1])
    with nav1:
        if st.session_state.audit_page > 0:
            if st.button("← Previous"):
                st.session_state.audit_page -= 1; rerun()
    with nav3:
        if end < total:
            if st.button("Next →"):
                st.session_state.audit_page += 1; rerun()


# ── Manage Shopify ────────────────────────────────────────────────────────────
elif page == "Manage Shopify":
    page_header("Manage Shopify", "Review the full Shopify CSV, select SKUs and push to Shopify.")

    # Handle push BEFORE loading inventory so the table shows updated status
    if st.session_state.get("shopify_manage_push_rows"):
        _push_rows = st.session_state.pop("shopify_manage_push_rows")
        _status = _shopify_push_ui(_push_rows)
        if _status["synced_qty_by_id"]:
            mark_synced(_status["synced_qty_by_id"])
        if _status.get("synced_status_only_ids"):
            update_shopify_status(_status["synced_status_only_ids"], "synced")
        if _status["failed_ids"]:
            update_shopify_status(_status["failed_ids"], "failed")

    _manage_filters = {
        "search": st.session_state.get("sm_search", ""),
        "grade": st.session_state.get("sm_grade", "All"),
        "brand": st.session_state.get("sm_brand", "All"),
        "status": {"✅ Synced": "synced", "◐ Modified": "modified", "❌ Failed": "failed", "— Not pushed": "not_pushed"}.get(st.session_state.get("sm_status", "All")),
    }
    _manage_page = int(st.session_state.get("sm_page", 0))
    inv, _manage_total = inventory_page(_manage_filters, _manage_page, 50)
    if not inv:
        st.info("No inventory found. Add items via **Add Inventory** first.")
        st.stop()

    df_all = pd.DataFrame(inv)

    sec("FILTERS")
    fc1, fc2, fc3, fc4 = st.columns(4)
    search_q = fc1.text_input("Search (SKU / item / brand)", placeholder="Starts with…", key="sm_search",
                              on_change=lambda: st.session_state.update(sm_page=0))
    grade_opts  = ["All"] + [r["name"] for r in list_master("grades")]
    brand_opts  = ["All"] + [r["name"] for r in list_master("brands")]
    status_opts = ["All", "✅ Synced", "◐ Modified", "❌ Failed", "— Not pushed"]
    sel_grade  = fc2.selectbox("Grade",           grade_opts,  key="sm_grade", on_change=lambda: st.session_state.update(sm_page=0))
    sel_brand  = fc3.selectbox("Brand",           brand_opts,  key="sm_brand", on_change=lambda: st.session_state.update(sm_page=0))
    sel_status = fc4.selectbox("Shopify Status",  status_opts, key="sm_status", on_change=lambda: st.session_state.update(sm_page=0))

    filtered = df_all.copy()
    if search_q:
        q = search_q.casefold()
        mask = (
            filtered["sku"].astype(str).str.casefold().str.contains(q, na=False)
            | filtered["item_name"].astype(str).str.casefold().str.contains(q, na=False)
            | filtered["brand"].astype(str).str.casefold().str.contains(q, na=False)
        )
        filtered = filtered[mask]
    if sel_grade != "All":
        filtered = filtered[filtered["grade"] == sel_grade]
    if sel_brand != "All":
        filtered = filtered[filtered["brand"] == sel_brand]
    if sel_status != "All":
        _status_map = {"✅ Synced": "synced", "◐ Modified": "modified", "❌ Failed": "failed", "— Not pushed": None}
        _sv = _status_map[sel_status]
        if _sv is None:
            filtered = filtered[filtered["shopify_status"].isna() | (filtered["shopify_status"] == "")]
        else:
            filtered = filtered[filtered["shopify_status"] == _sv]

    _manage_pages = max(1, (_manage_total + 49) // 50)
    st.caption(f"Showing {len(filtered)} rows on page {_manage_page + 1} of {_manage_pages} · {_manage_total} matching records. CSV preview and selection are for this page.")

    if filtered.empty:
        st.info("No records match the current filters.")
        st.stop()

    filtered_records = filtered.to_dict(orient="records")

    # ── Shopify CSV preview (full format) ─────────────────────────────────────
    _page_handles = {str(r.get("product_handle") or "").strip() for r in filtered_records if str(r.get("product_handle") or "").strip()}
    _page_loose = [r for r in filtered_records if not str(r.get("product_handle") or "").strip()]
    shopify_csv_records = inventory_for_products(
        _page_handles, [r["id"] for r in _page_loose],
        [r.get("item_name", "") for r in _page_loose])
    shopify_df = build_shopify_rows(shopify_csv_records)

    sec("SHOPIFY CSV PREVIEW  ·  complete products represented on this page")
    st.caption(
        f"{len(shopify_df)} rows · {shopify_df['Handle'].nunique()} product(s) · "
        "Product-level fields appear only on first row of each product group — scroll right to see all columns."
    )
    st.dataframe(
        shopify_df,
        use_container_width=True,
        hide_index=True,
        height=500,
    )
    if _manage_pages > 1:
        mp1, mp2, mp3 = st.columns([1, 3, 1])
        if mp1.button("← Previous", disabled=_manage_page <= 0, key="sm_prev"):
            st.session_state["sm_page"] = _manage_page - 1
            rerun()
        mp2.caption(f"Page {_manage_page + 1} / {_manage_pages}")
        if mp3.button("Next →", disabled=_manage_page >= _manage_pages - 1, key="sm_next"):
            st.session_state["sm_page"] = _manage_page + 1
            rerun()

    # ── Selection ─────────────────────────────────────────────────────────────
    def _status_label(s):
        if s == "synced":   return "✅ Synced"
        if s == "modified": return "◐ Modified"
        if s == "failed":   return "❌ Failed"
        return "— Not pushed"

    def _first_img(r):
        imgs = json.loads(r.get("images_json") or "[]") if isinstance(r.get("images_json"), str) else (r.get("images_json") or [])
        return imgs[0] if imgs else ""

    sec("SELECT  ·  tick rows to include in push")
    sel_rows = []
    for r in filtered_records:
        sel_rows.append({
            "_id":            r["id"],
            "Select":         False,
            "Shopify Status": _status_label(r.get("shopify_status")),
            "Product ID":     r.get("product_handle") or "",
            "SKU":            r.get("sku") or "",
            "Image":          _first_img(r),
            "Item Name":      r.get("item_name") or "",
            "Model":          r.get("model_name") or "",
            "Brand":          r.get("brand") or "",
            "Grade":          r.get("grade") or "",
            "Qty":            int(r.get("quantity") or 0),
            "Price (₹)":      float(r.get("selling_price") or 0),
            "OSP (₹)":        float(r.get("osp") or 0),
        })
    sel_edit_df = pd.DataFrame(sel_rows)
    edited_sel_df = st.data_editor(
        sel_edit_df,
        height=400,
        column_config={
            "_id":            st.column_config.NumberColumn("ID",             disabled=True),
            "Select":         st.column_config.CheckboxColumn("Select",        default=False),
            "Shopify Status": st.column_config.TextColumn("Shopify Status",   disabled=True, width="small"),
            "Product ID":     st.column_config.TextColumn("Product ID",       disabled=True, width="medium"),
            "SKU":            st.column_config.TextColumn("SKU",              disabled=True, width="medium"),
            "Image":          st.column_config.ImageColumn("Image",           width="small"),
            "Item Name":      st.column_config.TextColumn("Item Name",        disabled=True, width="large"),
            "Model":          st.column_config.TextColumn("Model",            disabled=True),
            "Brand":          st.column_config.TextColumn("Brand",            disabled=True),
            "Grade":          st.column_config.TextColumn("Grade",            disabled=True, width="small"),
            "Qty":            st.column_config.NumberColumn("Qty",            disabled=True, format="%d"),
            "Price (₹)":      st.column_config.NumberColumn("Price (₹)",     disabled=True, format="%.0f"),
            "OSP (₹)":        st.column_config.NumberColumn("OSP (₹)",       disabled=True, format="%.0f"),
        },
        column_order=["Select", "Shopify Status", "Product ID", "Image", "SKU", "Item Name", "Model", "Brand", "Grade", "Qty", "Price (₹)", "OSP (₹)"],
        hide_index=True,
        use_container_width=True,
        key="shopify_sel_editor",
    )

    selected_df = edited_sel_df[edited_sel_df["Select"] == True]
    n_selected = len(selected_df)
    st.caption(f"{n_selected} row(s) selected" if n_selected else "No rows selected — tick checkboxes to select.")

    id_to_row = {r["id"]: r for r in inv}

    def _build_push_rows(source_df):
        # productSet upserts the WHOLE product, so we must push every variant that
        # shares a selected row's product_handle — not just the ticked SKUs — or
        # Shopify would drop the omitted sibling variants.
        want_handles = set()
        loose_ids = set()
        for _, er in source_df.iterrows():
            r = id_to_row.get(int(er["_id"]))
            if not r:
                continue
            h = str(r.get("product_handle") or "").strip()
            if h:
                want_handles.add(h)
            else:
                loose_ids.add(r["id"])
        return inventory_for_products(want_handles, loose_ids)

    sec("ACTIONS")
    act1, act2, act3 = st.columns([1.2, 1.5, 1.5])
    with act1:
        st.download_button(
            "⬇ Download Shopify CSV",
            shopify_df.to_csv(index=False).encode("utf-8"),
            "shopify_import.csv", "text/csv",
            use_container_width=True,
        )
    with act2:
        push_label = f"🚀 Push Selected ({n_selected})" if n_selected else "🚀 Push Selected"
        if st.button(push_label, type="primary", use_container_width=True, disabled=(n_selected == 0)):
            st.session_state["shopify_manage_push_rows"] = _build_push_rows(selected_df)
            rerun()
    with act3:
        if st.button("🚀 Push All on Page", use_container_width=True):
            st.session_state["shopify_manage_push_rows"] = _build_push_rows(edited_sel_df)
            rerun()
