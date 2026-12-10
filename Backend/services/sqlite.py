from contextlib import contextmanager
import json
import sqlite3
import os
import re
import threading
import time
from pathlib import Path
from config import GOOGLE_SHEETS_SYNC

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BACKEND_DIR / "sqliteDB" / "DineIQ_Database.db"
DEFAULT_SCHEMA_PATH = BACKEND_DIR / "sqliteDB" / "schema.sql"
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

OUTBOX_TABLE_TO_SHEET = {
    "customers": "Customer_Auth",
    "customer_auth": "Customer_Auth",
    "menu": "Menu",
    "orders": "Orders",
    "order_items": "Order_Items",
    "customer_preferences": "Customer_Preferences",
    "customer_activities": "Customer_Activities",
    "customer_insights": "Customer_Insights",
    "reviews": "Customer_Reviews",
    "chats": "Chats",
    "campaigns": "Campaigns",
}

OUTBOX_TABLE_PK = {
    "customers": "customer_id",
    "customer_auth": "customer_id",
    "menu": "item_id",
    "orders": "order_id",
    "order_items": "order_item_id",
    "customer_preferences": "customer_id",
    "customer_activities": "id",
    "customer_insights": "customer_id",
    "reviews": "review_id",
    "chats": "chat_id",
    "campaigns": "campaign_id",
}


def validate_sql_identifier(identifier: str) -> str:
    """Validate SQL table/column identifier against strict alphanumeric+underscore pattern."""
    if not isinstance(identifier, str) or not _IDENT_RE.match(identifier):
        raise ValueError(f"Invalid SQL identifier: {identifier!r}")
    return identifier


class SQLiteClient:
    """
    Singleton class to manage SQLite connection in WAL mode.
    Maintains a single connection to DineIQ_Database.db.
    """
    def __init__(self, db_path: str | None = None):
        resolved_path = db_path or os.getenv("DB_PATH") or str(DEFAULT_DB_PATH)
        self.db_path = resolved_path

        is_uri = self.db_path.startswith("file:")
        if self.db_path != ":memory:" and not is_uri:
            parent_dir = os.path.dirname(os.path.abspath(self.db_path))
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)

        # Using check_same_thread=False because FastAPI routes run in different worker threads,
        # but SQLite is safe in WAL mode if we manage transactions correctly.
        self.conn = sqlite3.connect(
            self.db_path,
            uri=is_uri,
            check_same_thread=False,
            isolation_level=None # Autocommit mode
        )
        self.conn.row_factory = sqlite3.Row
        self._setup_pragmas()
        
        # Re-entrant thread lock for thread-safe operations & nested transaction calls
        self.lock = threading.RLock()
        
        # In-memory queue for progressive sync
        # Items are dicts: {"table": str, "action": "INSERT"|"UPDATE"|"DELETE", "data": dict, "condition": dict}
        self.sync_queue = []
        self._tx_depth = 0
        self._tx_sync_buffer = []

    @contextmanager
    def transaction(self):
        """
        Execute multiple SQLite operations atomically under BEGIN IMMEDIATE.
        Commits on clean exit and rolls back on any exception.
        Sync events queued inside the transaction are only flushed on commit.
        """
        with self.lock:
            is_outer = self._tx_depth == 0
            self._tx_depth += 1
            if is_outer:
                self._tx_sync_buffer = []
                self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self
                if is_outer:
                    self.conn.execute("COMMIT")
                    if self._tx_sync_buffer:
                        self.sync_queue.extend(self._tx_sync_buffer)
                        self._tx_sync_buffer = []
            except Exception:
                if is_outer:
                    self._tx_sync_buffer = []
                    try:
                        self.conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            finally:
                self._tx_depth -= 1

    def ensure_schema(self, schema_path: str | None = None) -> bool:
        """
        Safely and atomically initialize schema on a brand-new/empty database only.
        Never drops, deletes, or runs migrations on an existing populated database.
        Returns True if schema was applied, False if tables already existed.
        """
        target_schema = Path(schema_path) if schema_path else DEFAULT_SCHEMA_PATH
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
            existing_tables = cursor.fetchall()

            if existing_tables:
                cursor.close()
                return False

            schema_sql = target_schema.read_text(encoding="utf-8")
            statements = []
            buffer = ""
            for line in schema_sql.splitlines(keepends=True):
                stripped = line.strip()
                if not buffer and (not stripped or stripped.startswith("--")):
                    continue
                buffer += line
                if sqlite3.complete_statement(buffer):
                    stmt = buffer.strip()
                    if stmt and not stmt.upper().startswith("PRAGMA"):
                        statements.append(stmt)
                    buffer = ""
            if buffer.strip() and not buffer.strip().upper().startswith("PRAGMA"):
                statements.append(buffer.strip())

            try:
                cursor.execute("BEGIN")
                for stmt in statements:
                    cursor.execute(stmt)
                cursor.execute("COMMIT")
            except Exception:
                try:
                    cursor.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                cursor.close()

            self._setup_pragmas()
            return True

    def ensure_sync_outbox(self) -> None:
        """Idempotently create the sync_outbox table and indexes on existing DBs."""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS sync_outbox (
                    outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    table_name TEXT NOT NULL,
                    sheet_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    record_id TEXT DEFAULT '',
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_at INTEGER NOT NULL DEFAULT 0,
                    worker_id TEXT DEFAULT '',
                    lease_expires_at INTEGER NOT NULL DEFAULT 0,
                    ambiguous_outcome INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_sync_outbox_claim "
                "ON sync_outbox(status, next_retry_at, sheet_name, outbox_id)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_sync_outbox_lease "
                "ON sync_outbox(status, lease_expires_at)"
            )
            cursor.close()

    @contextmanager
    def read_snapshot(self):
        """
        Open an explicit SQLite WAL read transaction to capture a consistent
        cross-process snapshot, then release it before external network I/O.
        """
        with self.lock:
            started_read_tx = False
            if self._tx_depth == 0:
                self.conn.execute("BEGIN")
                started_read_tx = True
            try:
                yield self
            finally:
                if started_read_tx:
                    try:
                        self.conn.execute("COMMIT")
                    except sqlite3.Error:
                        try:
                            self.conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass

    def _setup_pragmas(self):
        cursor = self.conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA busy_timeout=5000;")
        cursor.close()

    def next_sequential_id(
        self,
        table: str,
        id_column: str,
        prefix: str,
        width: int = 4,
    ) -> str:
        """
        Compute the next sequential prefixed ID (e.g. Cust_0001, Cust_10000)
        using numeric ordering. Must be called inside an active transaction()
        block when paired with an INSERT so allocation + insert are atomic.
        """
        safe_table = validate_sql_identifier(table)
        safe_col = validate_sql_identifier(id_column)
        prefix_len = len(prefix)
        like_pattern = prefix.replace("_", "\\_") + "%"

        with self.lock:
            row = self.fetch_one(
                f"SELECT MAX(CAST(SUBSTR({safe_col}, ?) AS INTEGER)) AS max_num "
                f"FROM {safe_table} WHERE {safe_col} LIKE ? ESCAPE '\\'",
                (prefix_len + 1, like_pattern),
            )
            next_num = int(row["max_num"]) + 1 if row and row["max_num"] is not None else 1
            while True:
                candidate = f"{prefix}{next_num:0{width}d}"
                exists = self.fetch_one(
                    f"SELECT 1 FROM {safe_table} WHERE {safe_col} = ?",
                    (candidate,),
                )
                if not exists:
                    return candidate
                next_num += 1

    def fetch_all(self, query: str, params: tuple = ()) -> list[dict]:
        """Fetch all rows for a query and return as a list of dicts."""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(query, params)
            rows = cursor.fetchall()
            cursor.close()
            return [dict(row) for row in rows]

    def fetch_one(self, query: str, params: tuple = ()) -> dict | None:
        """Fetch a single row for a query and return as a dict."""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(query, params)
            row = cursor.fetchone()
            cursor.close()
            return dict(row) if row else None

    def execute(self, query: str, params: tuple = ()) -> int:
        """Execute a query and return the number of affected rows."""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(query, params)
            rowcount = cursor.rowcount
            cursor.close()
            return rowcount

    def _normalize_outbox_event(
        self,
        table: str,
        action: str,
        data: dict | None = None,
        condition: dict | None = None,
        lastrowid: int | None = None,
    ) -> dict:
        sheet_name = OUTBOX_TABLE_TO_SHEET[table]
        pk_col = OUTBOX_TABLE_PK.get(table, "")
        source = data or condition or {}
        record_id = ""
        if pk_col and pk_col in source and source[pk_col] is not None:
            record_id = str(source[pk_col])
        elif pk_col == "id" and lastrowid:
            record_id = str(lastrowid)
        elif condition:
            record_id = str(next(iter(condition.values()), ""))

        # customers owns Customer_Auth row creation; customer_auth writes normalize to UPDATE
        norm_table = "customers" if table == "customer_auth" else table
        norm_action = "UPDATE" if table == "customer_auth" and action == "INSERT" else action

        payload = {"data": data or {}, "condition": condition or {}}
        return {
            "table_name": norm_table,
            "sheet_name": sheet_name,
            "action": norm_action,
            "record_id": record_id,
            "payload_json": json.dumps(payload, default=str),
        }

    def _enqueue_outbox_unlocked(self, event: dict) -> None:
        now = int(time.time())
        cursor = self.conn.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO sync_outbox (
                    table_name, sheet_name, action, record_id, payload_json,
                    status, attempts, next_retry_at, worker_id, lease_expires_at,
                    ambiguous_outcome, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'PENDING', 0, 0, '', 0, 0, '', ?, ?)
                """,
                (
                    event["table_name"],
                    event["sheet_name"],
                    event["action"],
                    event["record_id"],
                    event["payload_json"],
                    now,
                    now,
                ),
            )
        finally:
            cursor.close()

    def insert(self, table: str, data: dict, queue_for_sync: bool = True) -> int:
        """
        Helper to insert a single dict into a table.
        """
        safe_table = validate_sql_identifier(table)
        safe_cols = [validate_sql_identifier(k) for k in data.keys()]
        columns = ", ".join(safe_cols)
        placeholders = ", ".join(["?"] * len(data))
        query = f"INSERT INTO {safe_table} ({columns}) VALUES ({placeholders})"
        values = tuple(data.values())
        should_sync = bool(GOOGLE_SHEETS_SYNC and queue_for_sync and safe_table in OUTBOX_TABLE_TO_SHEET)

        def _do_insert() -> int:
            cursor = self.conn.cursor()
            cursor.execute(query, values)
            rowcount = cursor.rowcount
            lastrowid = cursor.lastrowid
            cursor.close()
            if should_sync and rowcount > 0:
                outbox_event = self._normalize_outbox_event(
                    safe_table, "INSERT", data=data, lastrowid=lastrowid
                )
                self._enqueue_outbox_unlocked(outbox_event)
                mem_event = {
                    "table": safe_table,
                    "action": "INSERT",
                    "data": data,
                }
                if self._tx_depth > 0:
                    self._tx_sync_buffer.append(mem_event)
                else:
                    self.sync_queue.append(mem_event)
            return rowcount

        if should_sync and self._tx_depth == 0:
            with self.transaction():
                return _do_insert()
        with self.lock:
            return _do_insert()

    def update(self, table: str, data: dict, condition: dict, queue_for_sync: bool = True) -> int:
        """
        Helper to update rows in a table.
        condition defines the WHERE clause with ANDs.
        """
        safe_table = validate_sql_identifier(table)
        safe_data_cols = [validate_sql_identifier(k) for k in data.keys()]
        safe_cond_cols = [validate_sql_identifier(k) for k in condition.keys()]
        set_clause = ", ".join([f"{k} = ?" for k in safe_data_cols])
        where_clause = " AND ".join([f"{k} = ?" for k in safe_cond_cols])
        query = f"UPDATE {safe_table} SET {set_clause} WHERE {where_clause}"
        values = tuple(data.values()) + tuple(condition.values())
        should_sync = bool(GOOGLE_SHEETS_SYNC and queue_for_sync and safe_table in OUTBOX_TABLE_TO_SHEET)

        def _do_update() -> int:
            cursor = self.conn.cursor()
            cursor.execute(query, values)
            rowcount = cursor.rowcount
            cursor.close()
            if should_sync and rowcount > 0:
                outbox_event = self._normalize_outbox_event(
                    safe_table, "UPDATE", data=data, condition=condition
                )
                self._enqueue_outbox_unlocked(outbox_event)
                mem_event = {
                    "table": safe_table,
                    "action": "UPDATE",
                    "data": data,
                    "condition": condition,
                }
                if self._tx_depth > 0:
                    self._tx_sync_buffer.append(mem_event)
                else:
                    self.sync_queue.append(mem_event)
            return rowcount

        if should_sync and self._tx_depth == 0:
            with self.transaction():
                return _do_update()
        with self.lock:
            return _do_update()

    def delete(self, table: str, condition: dict, queue_for_sync: bool = True) -> int:
        """
        Helper to delete rows in a table matching condition (ANDed).
        Atomically enqueues a DELETE outbox event when Google Sheets sync is enabled.
        """
        if not condition:
            raise ValueError("delete() requires a non-empty condition dict")
        safe_table = validate_sql_identifier(table)
        safe_cond_cols = [validate_sql_identifier(k) for k in condition.keys()]
        where_clause = " AND ".join([f"{k} = ?" for k in safe_cond_cols])
        query = f"DELETE FROM {safe_table} WHERE {where_clause}"
        values = tuple(condition.values())
        should_sync = bool(GOOGLE_SHEETS_SYNC and queue_for_sync and safe_table in OUTBOX_TABLE_TO_SHEET)

        def _do_delete() -> int:
            cursor = self.conn.cursor()
            cursor.execute(query, values)
            rowcount = cursor.rowcount
            cursor.close()
            if should_sync and rowcount > 0:
                outbox_event = self._normalize_outbox_event(
                    safe_table, "DELETE", condition=condition
                )
                self._enqueue_outbox_unlocked(outbox_event)
                mem_event = {
                    "table": safe_table,
                    "action": "DELETE",
                    "condition": condition,
                }
                if self._tx_depth > 0:
                    self._tx_sync_buffer.append(mem_event)
                else:
                    self.sync_queue.append(mem_event)
            return rowcount

        if should_sync and self._tx_depth == 0:
            with self.transaction():
                return _do_delete()
        with self.lock:
            return _do_delete()

    def close(self):
        """Close the database connection."""
        self.conn.close()
