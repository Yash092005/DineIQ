import contextlib
import importlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class TestMasterBootstrap(unittest.TestCase):
    ENV_KEYS = (
        "DB_PATH",
        "JWT_SECRET",
        "DINEIQ_BOOTSTRAP_MASTER_NAME",
        "DINEIQ_BOOTSTRAP_MASTER_EMAIL",
        "DINEIQ_BOOTSTRAP_MASTER_PHONE",
    )

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.temp_db = os.path.join(self.tmp_dir.name, "bootstrap_test.db")
        self.saved_env = {k: os.environ.get(k) for k in self.ENV_KEYS}
        os.environ["DB_PATH"] = self.temp_db
        os.environ["JWT_SECRET"] = "test-only-ephemeral-jwt-secret-32bytes"
        for k in (
            "DINEIQ_BOOTSTRAP_MASTER_NAME",
            "DINEIQ_BOOTSTRAP_MASTER_EMAIL",
            "DINEIQ_BOOTSTRAP_MASTER_PHONE",
        ):
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp_dir.cleanup()

    def _start_and_stop(self):
        for mod in list(sys.modules):
            if mod == "main" or mod.startswith(("routes.", "agents.", "services.")):
                sys.modules.pop(mod, None)
        import main as app_main
        importlib.reload(app_main)
        from services.dependencies import sqlite_db

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with TestClient(app_main.app):
                masters = sqlite_db.fetch_all(
                    "SELECT master_id, name, email, phone, role, is_active FROM master ORDER BY master_id"
                )
                auth_rows = sqlite_db.fetch_all("SELECT master_id FROM master_auth ORDER BY master_id")
        sqlite_db.close()
        return masters, auth_rows, buf.getvalue()

    def test_normal_startup_without_env_vars_creates_no_master(self):
        masters, auth_rows, logs = self._start_and_stop()
        self.assertEqual(masters, [])
        self.assertEqual(auth_rows, [])
        self.assertNotIn("MASTER BOOTSTRAP", logs)

    def test_partial_env_vars_do_not_trigger_bootstrap(self):
        os.environ["DINEIQ_BOOTSTRAP_MASTER_NAME"] = "Only Name"
        os.environ["DINEIQ_BOOTSTRAP_MASTER_EMAIL"] = "partial@example.com"
        masters, auth_rows, logs = self._start_and_stop()
        self.assertEqual(masters, [])
        self.assertEqual(auth_rows, [])
        self.assertNotIn("MASTER BOOTSTRAP", logs)

    def test_first_time_creation_preserves_existing_master_and_is_idempotent(self):
        # Seed an existing master account first
        from sqliteDB.seed_master import provision_master

        first_id = provision_master(
            name="Existing Owner",
            email="owner@example.com",
            phone="9000000001",
            db_path=self.temp_db,
            confirm=True,
        )
        self.assertEqual(first_id, "master_0001")

        # Configure bootstrap for a second master
        os.environ["DINEIQ_BOOTSTRAP_MASTER_NAME"] = "Second Master"
        os.environ["DINEIQ_BOOTSTRAP_MASTER_EMAIL"] = "second@example.com"
        os.environ["DINEIQ_BOOTSTRAP_MASTER_PHONE"] = "9000000002"

        masters, auth_rows, logs = self._start_and_stop()
        self.assertEqual(len(masters), 2)
        self.assertEqual(masters[0]["master_id"], "master_0001")
        self.assertEqual(masters[0]["is_active"], 1)
        self.assertEqual(masters[1]["master_id"], "master_0002")
        self.assertEqual(masters[1]["role"], "master")
        self.assertEqual(masters[1]["is_active"], 1)
        self.assertEqual(len(auth_rows), 2)
        # Ensure no PII is logged
        self.assertNotIn("second@example.com", logs)
        self.assertNotIn("9000000002", logs)
        self.assertNotIn("Second Master", logs)

        # Repeated startup is idempotent
        masters2, auth_rows2, logs2 = self._start_and_stop()
        self.assertEqual(len(masters2), 2)
        self.assertEqual(len(auth_rows2), 2)
        self.assertIn("already exists", logs2)
        self.assertNotIn("second@example.com", logs2)
        self.assertNotIn("9000000002", logs2)

    def test_duplicate_email_or_phone_skips_safely_without_logging_pii(self):
        from sqliteDB.seed_master import provision_master

        provision_master(
            name="Existing Owner",
            email="owner@example.com",
            phone="9000000001",
            db_path=self.temp_db,
            confirm=True,
        )

        # Duplicate email with different phone
        os.environ["DINEIQ_BOOTSTRAP_MASTER_NAME"] = "Dup Email"
        os.environ["DINEIQ_BOOTSTRAP_MASTER_EMAIL"] = "owner@example.com"
        os.environ["DINEIQ_BOOTSTRAP_MASTER_PHONE"] = "9999999999"
        masters, _, logs = self._start_and_stop()
        self.assertEqual(len(masters), 1)
        self.assertIn("already exists", logs)
        self.assertNotIn("owner@example.com", logs)
        self.assertNotIn("9999999999", logs)

        # Duplicate phone with different email
        os.environ["DINEIQ_BOOTSTRAP_MASTER_NAME"] = "Dup Phone"
        os.environ["DINEIQ_BOOTSTRAP_MASTER_EMAIL"] = "other@example.com"
        os.environ["DINEIQ_BOOTSTRAP_MASTER_PHONE"] = "9000000001"
        masters, _, logs = self._start_and_stop()
        self.assertEqual(len(masters), 1)
        self.assertIn("already exists", logs)
        self.assertNotIn("other@example.com", logs)
        self.assertNotIn("9000000001", logs)


if __name__ == "__main__":
    unittest.main()
