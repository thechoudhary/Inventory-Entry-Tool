# Inventory Entry & SKU Management

A Streamlit inventory application with SQLite, MySQL, and MongoDB backend options; it includes login, admin/standard roles, master data, configurable abbreviations, SKU previews, multi-colour variants, quantity merging, search, editing, and audit history.

## Requirements
- Python 3.10+
- macOS, Windows or Linux

## Setup (macOS / Linux)
```bash
cd inventory_sku_app
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python setup_admin.py
streamlit run app.py
```

Open the local URL shown by Streamlit (normally `http://localhost:8501`).

## Windows launcher
On a Windows computer with Python 3.10+ installed, open the project folder and run `build_windows.bat`. It creates `dist\InventoryEntry.exe`. Copy that EXE into the project folder beside `app.py`, `requirements.txt`, and `.streamlit`; launch it to set up the environment and dependencies on first use, start the app, and open it in your browser. Keep the console window open while using the app; close it to stop the server.

Configure `.streamlit\secrets.toml` before launching, following the database instructions below. The launcher needs an internet connection on first launch to install Python dependencies.

## First-use checklist
1. Sign in with the administrator created by `setup_admin.py`.
2. Open **Manage** and add categories, brands, grades (if needed), colours and abbreviations.
3. Codes are used in SKU generation. Set explicit codes when business naming rules require them.
4. Use **Add Inventory** to enter a product, preview each colour variant and confirm.
5. The same SKU and matching defining attributes add to existing quantity; conflicting attributes are blocked.
6. Use **User Management** to create standard users.

## Current SKU rule
The current configurable pattern is `CATEGORY-BRAND-MODEL-COLOUR-GRADE`. Category, brand and grade use their master-data codes. Item/model words use exact configured abbreviation phrases first; otherwise digits are preserved and unmatched words longer than three characters fall back to their first three letters. Colour code is the configured colour code for each selected colour. This is a documented starting rule and should be adjusted to your approved SKU examples before production.

For multiple selected colours, this app creates one inventory record and one SKU. Selected colours are sorted alphabetically by colour name and their configured codes are concatenated into one colour segment (for example, Blue=BLU and Red=RED gives `BLURED`). Quantity applies to the combined-colour product record.

## Database
The configured backend is selected by `[app].database_backend` in `.streamlit/secrets.toml`. This project defaults to MongoDB; the MySQL connection settings are also available when selecting `mysql`:

```toml
[mysql]
host = "inventory-db.c7g2sq0e88r0.ap-southeast-2.rds.amazonaws.com"
port = 3306
database = "inventory" # Must already exist in the RDS instance.
username = "inventory_app"
password = "your actual password"
```

The RDS security group must allow inbound MySQL traffic (port 3306) from the app host. Startup creates the application tables and applies non-destructive column migrations. Existing data in `inventory.db` is not copied automatically; export/import it separately before switching if it must be retained.

To run against a local SQLite file instead, pass the backend parameter to Streamlit:

```bash
streamlit run app.py -- --db sqlite
```

This uses `inventory.db` in the project directory by default. To select a different SQLite file, set `SQLITE_PATH` before starting the app (for example, `SQLITE_PATH=/path/to/inventory.db streamlit run app.py -- --db sqlite`). You can select a backend with `streamlit run app.py -- --db sqlite|mysql|mongodb` or `INVENTORY_DB=sqlite|mysql|mongodb`; command-line selection takes precedence, then the environment variable, then `[app].database_backend`. The admin setup script follows the same backend and `SQLITE_PATH` settings.

To run on MongoDB, configure a separate database in `.streamlit/secrets.toml`:

```toml
[app]
database_backend = "mongodb" # mysql, sqlite, or mongodb

[mongodb]
uri = "your MongoDB connection URI"
database = "inventory_app"
```

Then start the app with `streamlit run app.py` or explicitly select MongoDB with `streamlit run app.py -- --db mongodb`. You can also use `INVENTORY_DB=mongodb`. The app creates its table-named collections on first use. To populate the clean MongoDB database from the MySQL host configured in secrets, first run `venv/bin/python sync_mysql_to_mongodb.py --mongo-database inventory_app`.

MongoDB mode now uses native MongoDB queries and targeted document updates; it does not copy collections into an in-memory SQLite snapshot. The app creates indexes for the common lookup, sort, and audit paths, and taxonomy choices are searched on demand so the full taxonomy is not loaded into the browser session. MySQL and SQLite continue to use their SQL implementations. MongoDB allocates integer application IDs through an internal `_counters` collection; MongoDB `_id` values remain unchanged.

To copy the old MongoDB database `inventory` into the clean target database configured under `[mongodb].database`, assign fresh sequential integer `id` values, generate new MongoDB `_id` values, and remap inventory/audit references, preview first:

```bash
venv/bin/python migrate_mongodb_with_fresh_ids.py
```

If the preview reports no ambiguous references or unique-key conflicts, apply it with:

```bash
venv/bin/python migrate_mongodb_with_fresh_ids.py --apply
```

### Sync local SQLite data to MySQL

Preview the tables and row counts first:

```bash
python sync_sqlite_to_mysql.py --source inventory.db --dry-run
```

Then upsert the local data into the configured online MySQL database:

```bash
python sync_sqlite_to_mysql.py --source inventory.db
```

The script initializes/migrates the MySQL schema and syncs every table in the SQLite file. Existing rows are updated; missing rows are inserted. It maps existing users, master data, and inventory by username, name, or SKU so related records keep their references if database IDs differ. Online-only rows are left in place. SQLite is authoritative for matching rows, so its values replace the online values for those rows. Configure MySQL credentials in `.streamlit/secrets.toml` or with `MYSQL_HOST`, `MYSQL_PORT`, `MYSQL_DATABASE`, `MYSQL_USER`, and `MYSQL_PASSWORD` environment variables. Use `--source` to sync a different SQLite file.

If an admin account already exists but its password hash came from an earlier MySQL build, reset it with `python setup_admin.py --reset-password admin` and follow the prompts. Password hashes now use a compact encoding that fits the MySQL column.

### Sync local SQLite data to MongoDB

Set `MONGODB_URI` in the environment or add a quoted `uri` under `[mongodb]` in `.streamlit/secrets.toml`, then preview the local tables:

```bash
venv/bin/python sync_sqlite_to_mongodb.py --source inventory.db --database inventory --dry-run
```

After confirming the source and database name, run the upsert:

```bash
venv/bin/python sync_sqlite_to_mongodb.py --source inventory.db --database inventory
```

The script creates one same-named MongoDB collection for every SQLite table. It uses each table's primary key as MongoDB `_id` and upserts the row fields, so rerunning it updates matching documents. For a table without a primary key, it uses SQLite `rowid`; `schema_version` is treated as a singleton. Documents that exist only in MongoDB are left in place. The database name is required because the URI may not specify one. Set `--source` to use another SQLite file.

To sync MySQL to MongoDB, run `sync_mysql_to_mongodb.py`. It reads the MySQL host, port, database, username, and password from `[mysql]` in `.streamlit/secrets.toml`. It uses exactly the MySQL host currently configured there; check that host before running if you need a specific source database:

```bash
venv/bin/python sync_mysql_to_mongodb.py \
  --mongo-database inventory \
  --check-connections
```

`--check-connections` tests both databases without changing data. After both report `OK`, preview the source tables and their upsert keys:

```bash
venv/bin/python sync_mysql_to_mongodb.py \
  --mongo-database inventory \
  --dry-run
```

The upsert selector is MongoDB `_id`. Before choosing `_id`, the script looks for an existing document by these business keys so records from an earlier SQLite sync with different numeric IDs still match:

| MySQL table | Existing-document match key(s) | Fallback `_id` for a new document |
| --- | --- | --- |
| `users` | `username` | MySQL primary key |
| `categories`, `sub_categories`, `brands`, `grades`, `colours`, `abbreviations` | `name` or `code` (if both match different documents, sync stops with an error) | MySQL primary key |
| `inventory` | `sku` | MySQL primary key |
| Other tables | No business-key lookup | MySQL primary key |
| `schema_version` without a primary key | Singleton `_id` of `singleton` | `singleton` |

For a match, the document is updated with `$set`; if no match exists, it is inserted. The run output lists each table's key rule. MongoDB-only documents remain in place. Use `--dry-run` first to preview source row counts and the key rule for each table, then remove `--dry-run` to write.

## Important limitations
- Standard users can view and add inventory. Editing existing records, master data, user management and audit history are admin-only.
- This is a useful small-team starter app, not a hardened public-facing enterprise service. Use HTTPS, persistent storage and access controls if hosting it on a network.
- Multi-user concurrent writes are protected with SQLite transactions and unique SKU constraints, but evaluate PostgreSQL for sustained concurrent use.
- Passwords use Python's built-in scrypt password hashing.
- The app does not scrape source URLs or connect to Shopify/Zoho.


## Bulk master-data import
In **Manage**, choose a master-data type and upload a CSV with `name` and `code` columns. Header matching is case-insensitive, so `Name,CODE` is accepted. Both values are required. Duplicate names or codes are skipped case-insensitively, and the result reports which rows were imported or skipped. For abbreviations, `name` is the original word/phrase and `code` is its abbreviation.

Example:
```csv
name,code
Electronics,ELE
Home Appliances,HA
Clothing,CLT
```


Inventory records also support an optional LOT Number, which is stored separately from the generated SKU.


## Recent Add Inventory updates

- Added integer **OST** and **Capacity**, plus a capacity-unit dropdown.
- Item name and model name have searchable suggestions from existing inventory records.
- When a new SKU has an Amazon/source URL, the app calls your existing scraper and opens a review step before saving.
- Amazon title, ASIN, price, rating, review count, availability, description, “About this item”, and specifications can be reviewed/edited. Images are shown as thumbnails without displaying their URLs; drag and drop image tiles to reorder them, remove unwanted images, or use the + tile to add an image URL.
- Amazon metadata, specifications and ordered image URLs are stored in the existing SQLite `inventory` table. Existing database files are migrated non-destructively.

### Connect your existing Amazon scraper

Place your existing scraper module at `amazon_scraper.py` beside `app.py`. It should expose `extract_amazon_product(product_url)` (sync or async) or `fetch_product_details(product_url)` and return a dictionary with keys such as `asin`, `url`, `title`, `price`, `rating`, `reviews`, `availability`, `description`, `amazon_about_this_item`, `specifications` (dictionary), and `images` (list of image URLs). The adapter is in `amazon_integration.py`.

Install dependencies and the Playwright browser if your scraper uses Playwright:

```bash
pip install -r requirements.txt
playwright install chromium
```

If the scraper module is not present, the app still permits manual entry and image URL ordering; it displays a warning instead of blocking the inventory workflow. Amazon details are fetched only when the generated SKU is not already present.
