"""THOREX AI database layer.

On Render (DATABASE_URL set): Supabase (Postgres) is used, exactly as before.
Setup (once, by the owner):
  1. Create a free project at supabase.com (e.g. name it thorex-ai).
  2. Project Settings -> Database -> Connection string -> copy the
     "Session pooler" URI (port 6543).
  3. In Render dashboard -> Environment, add DATABASE_URL = that URI.
     Never send the password/URI to anyone — paste it in Render yourself.
  4. Tables are created automatically on first start (init_db below).

Locally (no DATABASE_URL): everything is saved in a local_data.json file
next to this file, so `python main.py` works on a laptop with no database —
including saving the Gemini API key from the Settings panel.
IMPORTANT: local_data.json contains the saved API key. Never upload it to
GitHub or send it to anyone (it is listed in .gitignore).
"""
import json
import os
import threading
from datetime import datetime
from pathlib import Path

import psycopg2
import psycopg2.extras

# ---------------------------------------------------------------------------
# Local fallback store (only used when DATABASE_URL is not set)
# ---------------------------------------------------------------------------

_LOCAL_LOCK = threading.RLock()


def _local_mode():
    return not os.getenv("DATABASE_URL", "").strip()


def _local_store_path():
    override = os.getenv("THOREX_LOCAL_DATA_FILE", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().with_name("local_data.json")


def _empty_store():
    return {
        "users": {},
        "sessions": {},
        "messages": {},
        "settings": {},
        "daily_usage": {},
        "seq": 0,
    }


def _load_local():
    path = _local_store_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    store = _empty_store()
    if isinstance(data, dict):
        for key in store:
            if key in data:
                store[key] = data[key]
    return store


def _save_local(store):
    path = _local_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp_path, 0o600)  # the file can hold the API key; keep it private
    except OSError:
        pass
    tmp_path.replace(path)


def _now_str():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


# ---------------------------------------------------------------------------
# Postgres (Render / Supabase)
# ---------------------------------------------------------------------------

def get_db_connection():
    dsn = os.getenv("DATABASE_URL", "").strip()
    if not dsn:
        raise RuntimeError(
            "DATABASE_URL is not set. Add your Supabase connection string "
            "as DATABASE_URL in Render -> Environment (or in local .env)."
        )
    # Supabase requires SSL; the pooler URI works with sslmode=require.
    conn = psycopg2.connect(dsn, sslmode="require")
    return conn


def _cursor(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def init_db():
    """Create all tables if they don't exist. Safe to run on every start."""
    if _local_mode():
        with _LOCAL_LOCK:
            _save_local(_load_local())
        print(f"Local mode: using {_local_store_path().name} (no DATABASE_URL set).")
        return

    conn = get_db_connection()
    cursor = _cursor(conn)

    # Create users table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id VARCHAR(255) PRIMARY KEY,
        username VARCHAR(255) UNIQUE NOT NULL,
        email VARCHAR(255),
        password_hash VARCHAR(255) NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    # Create sessions table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS sessions (
        id VARCHAR(255) PRIMARY KEY,
        title VARCHAR(255),
        user_id VARCHAR(255),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    )
    """)

    # Create messages table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS messages (
        id VARCHAR(255) PRIMARY KEY,
        session_id VARCHAR(255),
        role VARCHAR(255),
        content TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (session_id) REFERENCES sessions (id) ON DELETE CASCADE
    )
    """)

    # Create settings table ("key"/"value" are quoted: key is a Postgres keyword)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS settings (
        "key" VARCHAR(255) PRIMARY KEY,
        "value" TEXT
    )
    """)

    # Create daily usage table (per-user chat limit, resets every midnight IST)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS daily_usage (
        identifier VARCHAR(255) NOT NULL,
        usage_date VARCHAR(10) NOT NULL,
        message_count INT NOT NULL DEFAULT 0,
        PRIMARY KEY (identifier, usage_date)
    )
    """)

    # Migrations for older databases (safe to run every start):
    # visitor_id keeps each guest's chats private to their own browser.
    cursor.execute("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS visitor_id VARCHAR(255)")
    # seq gives messages a reliable order (created_at can tie within one second).
    cursor.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS seq BIGSERIAL")

    conn.commit()
    conn.close()


def create_user(user_id: str, username: str, email: str, password_hash: str):
    if _local_mode():
        with _LOCAL_LOCK:
            store = _load_local()
            store["users"][user_id] = {
                "id": user_id, "username": username, "email": email,
                "password_hash": password_hash, "created_at": _now_str(),
            }
            _save_local(store)
        return
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute(
        "INSERT INTO users (id, username, email, password_hash, created_at) VALUES (%s, %s, %s, %s, %s)",
        (user_id, username, email, password_hash, _now_str())
    )
    conn.commit()
    conn.close()


def get_user_by_username(username: str):
    if _local_mode():
        with _LOCAL_LOCK:
            for user in _load_local()["users"].values():
                if user.get("username") == username:
                    return dict(user)
        return None
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute("SELECT id, username, email, password_hash, created_at FROM users WHERE username = %s", (username,))
    row = cursor.fetchone()
    conn.close()
    return row


def get_user_by_id(user_id: str):
    if _local_mode():
        with _LOCAL_LOCK:
            user = _load_local()["users"].get(user_id)
            if not user:
                return None
            return {k: user.get(k) for k in ("id", "username", "email", "created_at")}
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute("SELECT id, username, email, created_at FROM users WHERE id = %s", (user_id,))
    row = cursor.fetchone()
    conn.close()
    return row


def get_sessions(user_id: str = None, visitor_id: str = None):
    if _local_mode():
        with _LOCAL_LOCK:
            rows = list(_load_local()["sessions"].values())
        if user_id:
            rows = [r for r in rows if r.get("user_id") == user_id]
        elif visitor_id:
            # Guests only ever see chats created from their own browser cookie.
            rows = [r for r in rows if r.get("visitor_id") == visitor_id]
        else:
            rows = []
        rows.sort(key=lambda r: (r.get("created_at") or "", r.get("seq") or 0), reverse=True)
        return [{"id": r["id"], "title": r.get("title"), "created_at": r.get("created_at")} for r in rows]
    conn = get_db_connection()
    cursor = _cursor(conn)
    if user_id:
        cursor.execute("SELECT id, title, created_at FROM sessions WHERE user_id = %s ORDER BY created_at DESC", (user_id,))
    elif visitor_id:
        # Guests only ever see chats created from their own browser cookie.
        cursor.execute("SELECT id, title, created_at FROM sessions WHERE visitor_id = %s ORDER BY created_at DESC", (visitor_id,))
    else:
        cursor.execute("SELECT id, title, created_at FROM sessions WHERE 1 = 0")
    sessions = cursor.fetchall()
    conn.close()
    return sessions


def create_session(session_id: str, title: str = "New Conversation", user_id: str = None, visitor_id: str = None):
    if _local_mode():
        with _LOCAL_LOCK:
            store = _load_local()
            store["seq"] += 1
            store["sessions"][session_id] = {
                "id": session_id, "title": title, "user_id": user_id,
                "visitor_id": visitor_id, "created_at": _now_str(), "seq": store["seq"],
            }
            _save_local(store)
        return
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute(
        "INSERT INTO sessions (id, title, user_id, visitor_id, created_at) VALUES (%s, %s, %s, %s, %s)",
        (session_id, title, user_id, visitor_id, _now_str())
    )
    conn.commit()
    conn.close()


def update_session_title(session_id: str, title: str):
    if _local_mode():
        with _LOCAL_LOCK:
            store = _load_local()
            if session_id in store["sessions"]:
                store["sessions"][session_id]["title"] = title
                _save_local(store)
        return
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute("UPDATE sessions SET title = %s WHERE id = %s", (title, session_id))
    conn.commit()
    conn.close()


def get_session(session_id: str):
    """One session row (id, title, user_id, visitor_id) or None. Used for ownership checks."""
    if _local_mode():
        with _LOCAL_LOCK:
            row = _load_local()["sessions"].get(session_id)
            if not row:
                return None
            return {k: row.get(k) for k in ("id", "title", "user_id", "visitor_id")}
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute("SELECT id, title, user_id, visitor_id FROM sessions WHERE id = %s", (session_id,))
    row = cursor.fetchone()
    conn.close()
    return row


def delete_session(session_id: str):
    if _local_mode():
        with _LOCAL_LOCK:
            store = _load_local()
            store["sessions"].pop(session_id, None)
            store["messages"] = {
                mid: m for mid, m in store["messages"].items()
                if m.get("session_id") != session_id
            }
            _save_local(store)
        return
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute("DELETE FROM messages WHERE session_id = %s", (session_id,))
    cursor.execute("DELETE FROM sessions WHERE id = %s", (session_id,))
    conn.commit()
    conn.close()


def save_message(message_id: str, session_id: str, role: str, content: str):
    if _local_mode():
        with _LOCAL_LOCK:
            store = _load_local()
            store["seq"] += 1
            store["messages"][message_id] = {
                "id": message_id, "session_id": session_id, "role": role,
                "content": content, "created_at": _now_str(), "seq": store["seq"],
            }
            _save_local(store)
        return
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute(
        "INSERT INTO messages (id, session_id, role, content, created_at) VALUES (%s, %s, %s, %s, %s)",
        (message_id, session_id, role, content, _now_str())
    )
    conn.commit()
    conn.close()


def get_messages(session_id: str):
    if _local_mode():
        with _LOCAL_LOCK:
            rows = [m for m in _load_local()["messages"].values()
                    if m.get("session_id") == session_id]
        rows.sort(key=lambda m: m.get("seq") or 0)
        return [{k: m.get(k) for k in ("id", "session_id", "role", "content", "created_at")}
                for m in rows]
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute(
        "SELECT id, session_id, role, content, created_at FROM messages WHERE session_id = %s ORDER BY seq ASC",
        (session_id,)
    )
    messages = cursor.fetchall()
    conn.close()
    return messages


def save_setting(key: str, value: str):
    if isinstance(value, str):
        value = value.strip()
    if _local_mode():
        # No database locally: keep settings (e.g. the Gemini API key from
        # the Settings panel) in local_data.json next to this file.
        with _LOCAL_LOCK:
            store = _load_local()
            store["settings"][key] = value
            _save_local(store)
        return
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute(
        'INSERT INTO settings ("key", "value") VALUES (%s, %s) '
        'ON CONFLICT ("key") DO UPDATE SET "value" = EXCLUDED."value"',
        (key, value)
    )
    conn.commit()
    conn.close()


def get_setting(key: str) -> str:
    if _local_mode():
        with _LOCAL_LOCK:
            return _load_local()["settings"].get(key)
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute('SELECT "value" FROM settings WHERE "key" = %s', (key,))
    row = cursor.fetchone()
    conn.close()
    return row["value"] if row else None


def _usage_key(identifier: str, date_str: str) -> str:
    return f"{identifier}|{date_str}"


def get_daily_count(identifier: str, date_str: str) -> int:
    """How many chats this identifier (user:xxx or guest:yyy) used on date_str (YYYY-MM-DD)."""
    if _local_mode():
        with _LOCAL_LOCK:
            return int(_load_local()["daily_usage"].get(_usage_key(identifier, date_str), 0))
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute("SELECT message_count FROM daily_usage WHERE identifier = %s AND usage_date = %s", (identifier, date_str))
    row = cursor.fetchone()
    conn.close()
    return row["message_count"] if row else 0


def increment_daily_count(identifier: str, date_str: str):
    """Add 1 to today's chat count. Atomic, so parallel requests cannot lose a count."""
    if _local_mode():
        with _LOCAL_LOCK:
            store = _load_local()
            key = _usage_key(identifier, date_str)
            store["daily_usage"][key] = int(store["daily_usage"].get(key, 0)) + 1
            _save_local(store)
        return
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute(
        "INSERT INTO daily_usage (identifier, usage_date, message_count) VALUES (%s, %s, 1) "
        "ON CONFLICT (identifier, usage_date) DO UPDATE SET message_count = daily_usage.message_count + 1",
        (identifier, date_str)
    )
    conn.commit()
    conn.close()


def decrement_daily_count(identifier: str, date_str: str):
    """Give one chat back (used when the AI call itself fails, so the user is not charged)."""
    if _local_mode():
        with _LOCAL_LOCK:
            store = _load_local()
            key = _usage_key(identifier, date_str)
            store["daily_usage"][key] = max(int(store["daily_usage"].get(key, 0)) - 1, 0)
            _save_local(store)
        return
    conn = get_db_connection()
    cursor = _cursor(conn)
    cursor.execute(
        "UPDATE daily_usage SET message_count = GREATEST(message_count - 1, 0) "
        "WHERE identifier = %s AND usage_date = %s",
        (identifier, date_str)
    )
    conn.commit()
    conn.close()
