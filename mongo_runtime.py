"""MongoDB clients and index state shared across Streamlit script reruns."""
import threading

from pymongo import MongoClient

_LOCK = threading.RLock()
_CLIENTS = {}
_PINGED = set()
_INDEXES_READY = set()


def get_database(uri, database_name, ca_file):
    key = (uri, database_name)
    with _LOCK:
        client = _CLIENTS.get(uri)
        if client is None:
            client = MongoClient(uri, tlsCAFile=ca_file, serverSelectionTimeoutMS=15000)
            _CLIENTS[uri] = client
        database = client[database_name]
        if key not in _PINGED:
            client.admin.command("ping")
            _PINGED.add(key)
        if key not in _INDEXES_READY:
            unique_indexes = {
                "users": ("username",),
                "categories": ("name", "code"),
                "sub_categories": ("name", "code"),
                "brands": ("name", "code"),
                "grades": ("name", "code"),
                "colours": ("name", "code"),
                "abbreviations": ("name",),
                "inventory": ("sku",),
            }
            for collection_name, fields in unique_indexes.items():
                for field in fields:
                    database[collection_name].create_index(
                        [(field, 1)], unique=True, sparse=True
                    )
            _INDEXES_READY.add(key)
        return database
