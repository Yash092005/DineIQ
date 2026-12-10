import os
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.sqlite import DEFAULT_DB_PATH, SQLiteClient


class TestSQLitePhase1(unittest.TestCase):
    def test_default_path_is_absolute_backend_db(self):
        self.assertTrue(DEFAULT_DB_PATH.is_absolute())
        self.assertEqual(DEFAULT_DB_PATH, (BACKEND_DIR / "sqliteDB" / "DineIQ_Database.db").resolve())

    def test_memory_db_and_pragmas(self):
        db = SQLiteClient(db_path=":memory:")
        try:
            self.assertTrue(db.ensure_schema())
            self.assertFalse(db.ensure_schema())
            fk = db.fetch_one("PRAGMA foreign_keys")
            self.assertEqual(fk["foreign_keys"], 1)
            tables = {
                r["name"]
                for r in db.fetch_all(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            self.assertIn("master", tables)
            self.assertIn("master_auth", tables)
            self.assertIn("menu", tables)
        finally:
            db.close()

    def test_file_uri_db_does_not_create_literal_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                uri = "file:dineiq_phase1_mem?mode=memory&cache=shared"
                db = SQLiteClient(db_path=uri)
                try:
                    self.assertTrue(db.ensure_schema())
                    self.assertFalse(any(name.startswith("file:") for name in os.listdir(tmp)))
                    fk = db.fetch_one("PRAGMA foreign_keys")
                    self.assertEqual(fk["foreign_keys"], 1)
                finally:
                    db.close()
            finally:
                os.chdir(old_cwd)

    def test_ensure_schema_is_atomic_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_db = os.path.join(tmp, "atomic.db")
            bad_schema = os.path.join(tmp, "bad_schema.sql")
            with open(bad_schema, "w", encoding="utf-8") as f:
                f.write(
                    "CREATE TABLE first_ok (id TEXT PRIMARY KEY);\n"
                    "CREATE TABLE broken_table (id TEXT PRIMARY KEY, ;\n"
                )

            db = SQLiteClient(db_path=temp_db)
            try:
                with self.assertRaises(Exception):
                    db.ensure_schema(schema_path=bad_schema)

                tables = db.fetch_all(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
                self.assertEqual(tables, [])
            finally:
                db.close()

    def test_existing_database_is_never_modified_and_menu_active_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_db = os.path.join(tmp, "existing.db")
            prev_env = os.environ.get("DB_PATH")
            os.environ["DB_PATH"] = temp_db
            try:
                db = SQLiteClient()
                try:
                    self.assertEqual(db.db_path, temp_db)
                    self.assertTrue(db.ensure_schema())

                    db.insert("menu", {"item_id": "M1", "name": "Item 1", "is_active": "ACTIVE"}, queue_for_sync=False)
                    db.insert("menu", {"item_id": "M2", "name": "Item 2", "is_active": "INACTIVE"}, queue_for_sync=False)
                    db.insert("master", {"master_id": "master_0001", "name": "Master", "email": "m@test.com", "phone": "100"}, queue_for_sync=False)
                    db.insert("master_auth", {"master_id": "master_0001", "otp_hash": "abc", "otp_expires_at": "999"}, queue_for_sync=False)

                    # Second ensure_schema call must be a no-op and preserve data
                    self.assertFalse(db.ensure_schema())
                    self.assertEqual(len(db.fetch_all("SELECT * FROM menu")), 2)
                    self.assertEqual(len(db.fetch_all("SELECT * FROM master")), 1)
                finally:
                    db.close()
            finally:
                if prev_env is None:
                    os.environ.pop("DB_PATH", None)
                else:
                    os.environ["DB_PATH"] = prev_env


if __name__ == "__main__":
    unittest.main()

