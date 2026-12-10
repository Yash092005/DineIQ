from contextlib import contextmanager
import sqlite3
import os
import re
import threading
from pathlib import Path
from config import GOOGLE_SHEETS_SYNC

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BACKEND_DIR / "sqliteDB" / "DineIQ_Database.db"
DEFAULT_SCHEMA_PATH = BACKEND_DIR / "sqliteDB" / "schema.sql"
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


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
        
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(query, values)
            rowcount = cursor.rowcount
            cursor.close()
            
        if GOOGLE_SHEETS_SYNC and queue_for_sync and rowcount > 0:
            event = {
                "table": safe_table,
                "action": "INSERT",
                "data": data
            }
            with self.lock:
                if self._tx_depth > 0:
                    self._tx_sync_buffer.append(event)
                else:
                    self.sync_queue.append(event)
            
        return rowcount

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
        
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(query, values)
            rowcount = cursor.rowcount
            cursor.close()
            
        if GOOGLE_SHEETS_SYNC and queue_for_sync and rowcount > 0:
            event = {
                "table": safe_table,
                "action": "UPDATE",
                "data": data,
                "condition": condition
            }
            with self.lock:
                if self._tx_depth > 0:
                    self._tx_sync_buffer.append(event)
                else:
                    self.sync_queue.append(event)
            
        return rowcount

    def close(self):
        """Close the database connection."""
        self.conn.close()
