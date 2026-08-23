"""Storage layer — ONE document API, two backends.

When MONGO_URL is set (Meridian preview with a managed workspace database, or a deployed
stack) every collection lives in real MongoDB. Without it (local dev, tests) the same API
runs on an embedded sqlite file. Build EVERY feature on these helpers — never import
sqlite3 or pymongo directly in feature code — and persistence works in both worlds.

API (all synchronous; FastAPI runs sync endpoints in its threadpool):

    insert(col, doc)            -> doc (with a string "id")
    find(col, flt, sort=("field", -1), limit=50) -> [doc, ...]
    find_one(col, flt)          -> doc | None
    update(col, flt, changes)   -> matched count
    delete(col, flt)            -> deleted count
    count(col, flt)             -> int

Filters are plain equality dicts ({"email": "x"}); documents are JSON-serializable dicts.
"""

import json
import os
import sqlite3
import threading
import uuid
from pathlib import Path

MONGO_URL = (os.environ.get("MONGO_URL") or "").strip()
DB_PATH = Path(__file__).resolve().parent.parent / "data.db"

_mongo_db = None
_sqlite_lock = threading.Lock()


def using_mongo() -> bool:
    return bool(MONGO_URL)


def _mongo():
    global _mongo_db
    if _mongo_db is None:
        from pymongo import MongoClient

        client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=8000)
        try:
            _mongo_db = client.get_default_database()
        except Exception:
            # MONGO_URL without a path component (mongodb://host:port) carries no default
            # database name — name it ourselves so the app boots instead of crashing.
            _mongo_db = client[os.environ.get("MONGO_DB") or "cloudlaunch_studio"]
    return _mongo_db


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    if using_mongo():
        return  # collections are created on first write
    with _sqlite_lock, _conn() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS documents ("
            "collection TEXT NOT NULL, id TEXT NOT NULL, doc TEXT NOT NULL, "
            "PRIMARY KEY (collection, id))"
        )


def _matches(doc: dict, flt: dict | None) -> bool:
    return all(doc.get(k) == v for k, v in (flt or {}).items())


def insert(col: str, doc: dict) -> dict:
    doc = {**doc}
    doc.setdefault("id", uuid.uuid4().hex)
    if using_mongo():
        _mongo()[col].insert_one({**doc})
        return doc
    with _sqlite_lock, _conn() as conn:
        conn.execute("INSERT OR REPLACE INTO documents (collection, id, doc) VALUES (?, ?, ?)",
                     (col, doc["id"], json.dumps(doc)))
    return doc


def find(col: str, flt: dict | None = None, sort: tuple[str, int] | None = None,
         limit: int = 200) -> list[dict]:
    if using_mongo():
        cur = _mongo()[col].find(flt or {}, {"_id": 0})
        if sort:
            cur = cur.sort(sort[0], sort[1])
        return list(cur.limit(limit))
    with _sqlite_lock, _conn() as conn:
        rows = conn.execute("SELECT doc FROM documents WHERE collection = ?", (col,)).fetchall()
    docs = [json.loads(r["doc"]) for r in rows]
    docs = [d for d in docs if _matches(d, flt)]
    if sort:
        docs.sort(key=lambda d: (d.get(sort[0]) is None, d.get(sort[0])), reverse=sort[1] < 0)
    return docs[:limit]


def find_one(col: str, flt: dict | None = None) -> dict | None:
    if using_mongo():
        return _mongo()[col].find_one(flt or {}, {"_id": 0})
    hits = find(col, flt, limit=1)
    return hits[0] if hits else None


def update(col: str, flt: dict, changes: dict) -> int:
    if using_mongo():
        return _mongo()[col].update_many(flt, {"$set": changes}).matched_count
    matched = 0
    with _sqlite_lock, _conn() as conn:
        rows = conn.execute("SELECT id, doc FROM documents WHERE collection = ?", (col,)).fetchall()
        for row in rows:
            doc = json.loads(row["doc"])
            if _matches(doc, flt):
                doc.update(changes)
                conn.execute("UPDATE documents SET doc = ? WHERE collection = ? AND id = ?",
                             (json.dumps(doc), col, row["id"]))
                matched += 1
    return matched


def delete(col: str, flt: dict) -> int:
    if using_mongo():
        return _mongo()[col].delete_many(flt).deleted_count
    deleted = 0
    with _sqlite_lock, _conn() as conn:
        rows = conn.execute("SELECT id, doc FROM documents WHERE collection = ?", (col,)).fetchall()
        for row in rows:
            if _matches(json.loads(row["doc"]), flt):
                conn.execute("DELETE FROM documents WHERE collection = ? AND id = ?", (col, row["id"]))
                deleted += 1
    return deleted


def count(col: str, flt: dict | None = None) -> int:
    if using_mongo():
        return _mongo()[col].count_documents(flt or {})
    return len(find(col, flt, limit=10_000_000))


# Legacy sqlite handle for code that still speaks SQL directly — prefer the document API.
def get_conn() -> sqlite3.Connection:
    return _conn()
