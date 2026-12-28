import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class TestStartupPhase2(unittest.TestCase):
    def test_fastapi_starts_without_ai_or_sheets_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_db = os.path.join(tmp, "startup_test.db")
            env_keys = [
                "DB_PATH",
                "GEMINI_API_KEY_MENU",
                "GEMINI_API_KEY_CHAT_INSIGHTS",
                "GEMINI_API_KEY_DIETARY_INSIGHTS",
                "GEMINI_API_KEY_COMMON",
                "GEMINI_MODEL",
                "GROQ_API_KEY",
                "SPREADSHEET_ID",
                "SERVICE_ACCOUNT_FILE",
                "PYTHON_DOTENV_DISABLED",
            ]
            saved_env = {k: os.environ.get(k) for k in env_keys}
            try:
                for k in env_keys:
                    os.environ.pop(k, None)

                os.environ["PYTHON_DOTENV_DISABLED"] = "1"
                os.environ["DB_PATH"] = temp_db

                # Freshly import dependencies & main with clean env
                for mod in list(sys.modules):
                    if mod == "main" or mod.startswith(("routes.", "agents.", "services.")):
                        sys.modules.pop(mod, None)

                import main as app_main
                importlib.reload(app_main)
                from services.dependencies import sqlite_db, gemini_common, groq_common

                try:
                    with TestClient(app_main.app) as client:
                        r_health = client.get("/health")
                        self.assertEqual(r_health.status_code, 200)
                        self.assertEqual(r_health.json(), {"status": "ok"})

                        r_root = client.get("/")
                        self.assertEqual(r_root.status_code, 200)

                        # Public core SQLite endpoint works with zero AI/Sheets keys
                        r_coupons = client.get("/coupons")
                        self.assertEqual(r_coupons.status_code, 200)

                        # Protected endpoints enforce auth (401 without token)
                        self.assertEqual(client.get(
                            "/dashboard/analytics/summary").status_code, 401)
                        self.assertEqual(client.get(
                            "/kitchen/orders").status_code, 401)

                        r_staff = client.post(
                            "/auth/staff/login", json={"method": "email", "value": "nobody@test.com"})
                        self.assertEqual(r_staff.status_code, 200)
                        staff_body = r_staff.json()
                        self.assertEqual(staff_body["status"], "otp_sent")
                        self.assertNotIn("email", staff_body)
                        self.assertNotIn("name", staff_body)
                        self.assertNotIn("role", staff_body)
                        self.assertNotIn("access_token", staff_body)

                    # Verify kitchen columns exist after startup
                    order_cols = {r["name"] for r in sqlite_db.fetch_all(
                        "PRAGMA table_info(orders)")}
                    item_cols = {r["name"] for r in sqlite_db.fetch_all(
                        "PRAGMA table_info(order_items)")}
                    self.assertIn("instructions", order_cols)
                    self.assertIn("status", item_cols)
                    self.assertIn("special_instructions", item_cols)

                    # Lazy AI clients still raise ValueError only when invoked without keys
                    with self.assertRaises(ValueError):
                        gemini_common.call_gemini_with_retry("hello")
                    with self.assertRaises(ValueError):
                        groq_common.call_groq_with_retry("hello")

                    # Insert a row and restart lifespan to verify existing data is preserved
                    sqlite_db.insert("menu", {
                                     "item_id": "KEEP_1", "name": "Keep Dish", "is_active": "ACTIVE"}, queue_for_sync=False)
                    with TestClient(app_main.app) as client2:
                        self.assertEqual(client2.get(
                            "/health").status_code, 200)
                    rows = sqlite_db.fetch_all(
                        "SELECT * FROM menu WHERE item_id = 'KEEP_1'")
                    self.assertEqual(len(rows), 1)
                finally:
                    sqlite_db.close()
            finally:
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_startup_migrations_use_active_sqlite_db_after_dependency_reload(self):
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            saved_db_path = os.environ.get("DB_PATH")
            try:
                # 1. Boot app against first temp DB and close it
                os.environ["DB_PATH"] = os.path.join(tmp1, "db1.db")
                for mod in list(sys.modules):
                    if mod == "main" or mod.startswith(("routes.", "agents.", "services.")):
                        sys.modules.pop(mod, None)

                import main as app_main_1
                from services.dependencies import sqlite_db as db1
                with TestClient(app_main_1.app) as c1:
                    self.assertEqual(c1.get("/health").status_code, 200)
                db1.close()

                # 2. Reload ONLY services.dependencies and main against second temp DB
                # (leaving routes.order, routes.kitchen, routes.auth cached in sys.modules)
                os.environ["DB_PATH"] = os.path.join(tmp2, "db2.db")
                sys.modules.pop("services.dependencies", None)
                sys.modules.pop("main", None)

                import main as app_main_2
                from services.dependencies import sqlite_db as db2
                try:
                    with TestClient(app_main_2.app) as c2:
                        self.assertEqual(c2.get("/health").status_code, 200)
                    # Repeated startup/shutdown on active db2 also succeeds
                    with TestClient(app_main_2.app) as c3:
                        self.assertEqual(c3.get("/health").status_code, 200)
                finally:
                    db2.close()
            finally:
                if saved_db_path is None:
                    os.environ.pop("DB_PATH", None)
                else:
                    os.environ["DB_PATH"] = saved_db_path


if __name__ == "__main__":
    unittest.main()
