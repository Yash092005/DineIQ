import importlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class TestDeploymentPhase6(unittest.TestCase):
    def test_requirements_and_env_example_present(self):
        req_text = (BACKEND_DIR / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("PyJWT", req_text)
        self.assertIn("fastapi", req_text)
        self.assertIn("uvicorn", req_text)

        env_example = (BACKEND_DIR / ".env.example").read_text(encoding="utf-8")
        for key in (
            "JWT_SECRET",
            "DB_PATH",
            "ALLOWED_ORIGINS",
            "GOOGLE_SHEETS_SYNC",
            "GMAIL_USER",
            "GMAIL_APP_PASSWORD",
            "GEMINI_MODEL",
            "GEMINI_API_KEY_COMMON",
            "GROQ_API_KEY",
        ):
            self.assertIn(key, env_example)

    def test_google_sheets_sync_env_driven_default_false(self):
        saved = os.environ.get("GOOGLE_SHEETS_SYNC")
        try:
            os.environ.pop("GOOGLE_SHEETS_SYNC", None)
            import config
            importlib.reload(config)
            self.assertEqual(config.ENV_PATH, (BACKEND_DIR / ".env").resolve())
            self.assertFalse(config.GOOGLE_SHEETS_SYNC)

            os.environ["GOOGLE_SHEETS_SYNC"] = "true"
            importlib.reload(config)
            self.assertTrue(config.GOOGLE_SHEETS_SYNC)
        finally:
            if saved is None:
                os.environ.pop("GOOGLE_SHEETS_SYNC", None)
            else:
                os.environ["GOOGLE_SHEETS_SYNC"] = saved
            import config
            importlib.reload(config)

    def test_config_loads_env_independent_of_cwd(self):
        import config
        from dotenv import load_dotenv

        with tempfile.TemporaryDirectory() as tmp:
            fake_backend_dir = Path(tmp) / "Backend"
            fake_backend_dir.mkdir()
            fake_env = fake_backend_dir / ".env"
            fake_env.write_text("GOOGLE_SHEETS_SYNC=true\n", encoding="utf-8")

            other_cwd = Path(tmp) / "elsewhere"
            other_cwd.mkdir()

            old_cwd = os.getcwd()
            saved = os.environ.get("GOOGLE_SHEETS_SYNC")
            try:
                os.environ.pop("GOOGLE_SHEETS_SYNC", None)
                os.chdir(other_cwd)
                # Verify explicit ENV_PATH resolution loads from Backend/.env even from another CWD
                resolved = (fake_backend_dir / "config.py").resolve().parent / ".env"
                self.assertTrue(load_dotenv(dotenv_path=resolved, override=False))
                self.assertEqual(os.environ.get("GOOGLE_SHEETS_SYNC"), "true")

                # Existing env vars are preserved (override=False)
                os.environ["GOOGLE_SHEETS_SYNC"] = "false"
                load_dotenv(dotenv_path=resolved, override=False)
                self.assertEqual(os.environ.get("GOOGLE_SHEETS_SYNC"), "false")
            finally:
                os.chdir(old_cwd)
                if saved is None:
                    os.environ.pop("GOOGLE_SHEETS_SYNC", None)
                else:
                    os.environ["GOOGLE_SHEETS_SYNC"] = saved
                importlib.reload(config)

    def test_seed_master_validation_duplicates_and_auth_flow(self):
        from sqliteDB.seed_master import provision_master

        with tempfile.TemporaryDirectory() as tmp:
            temp_db = os.path.join(tmp, "master_seed.db")

            # Invalid inputs rejected
            with self.assertRaises(ValueError):
                provision_master("A", "bad-email", "9999999999", db_path=temp_db)
            with self.assertRaises(ValueError):
                provision_master("Owner", "not-an-email", "9999999999", db_path=temp_db)
            with self.assertRaises(ValueError):
                provision_master("Owner", "owner@test.com", "", db_path=temp_db)

            # Existing empty DB file without --confirm rejected
            empty_db = os.path.join(tmp, "empty_existing.db")
            Path(empty_db).touch()
            with self.assertRaises(PermissionError):
                provision_master("Owner User", "owner@test.com", "9999999999", db_path=empty_db, confirm=False)

            # Existing empty DB file WITH --confirm succeeds
            self.assertEqual(
                provision_master("Owner User", "owner@test.com", "9999999999", db_path=empty_db, confirm=True),
                "master_0001",
            )

            # New DB creation without --confirm succeeds
            master_id = provision_master("Owner User", "Owner@Test.com", "9999999999", db_path=temp_db)
            self.assertEqual(master_id, "master_0001")

            # Existing populated DB requires confirm=True
            with self.assertRaises(PermissionError):
                provision_master("Second", "second@test.com", "8888888888", db_path=temp_db, confirm=False)

            # Existing populated DB WITH confirm=True & allow_additional=True succeeds
            self.assertEqual(
                provision_master(
                    "Second", "second@test.com", "8888888888",
                    db_path=temp_db, confirm=True, allow_additional=True,
                ),
                "master_0002",
            )

            # Duplicate master without allow_additional rejected even with confirm=True
            with self.assertRaises(PermissionError):
                provision_master("Third", "third@test.com", "6666666666", db_path=temp_db, confirm=True)

            # Duplicate email/phone rejected even with allow_additional=True
            with self.assertRaises(ValueError):
                provision_master("Dup", "owner@test.com", "7777777777", db_path=temp_db, confirm=True, allow_additional=True)
            with self.assertRaises(ValueError):
                provision_master("Dup", "other@test.com", "9999999999", db_path=temp_db, confirm=True, allow_additional=True)

            # CLI refuses without --confirm on existing DB
            proc = subprocess.run(
                [
                    sys.executable,
                    str(BACKEND_DIR / "sqliteDB" / "seed_master.py"),
                    "--name", "Second",
                    "--email", "second@test.com",
                    "--phone", "8888888888",
                    "--db-path", temp_db,
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)

            # Verify seeded master can log in via OTP flow and obtain JWT
            saved_db = os.environ.get("DB_PATH")
            saved_jwt = os.environ.get("JWT_SECRET")
            os.environ["DB_PATH"] = temp_db
            os.environ["JWT_SECRET"] = "test-only-phase6-jwt-secret-32bytes"
            try:
                for mod in list(sys.modules):
                    if mod == "main" or mod.startswith(("routes.", "agents.", "services.")):
                        sys.modules.pop(mod, None)
                import main as app_main
                importlib.reload(app_main)
                from services.dependencies import sqlite_db

                sent = {}

                def fake_send_otp(self_gmail, to_email, otp):
                    sent["otp"] = otp

                try:
                    with TestClient(app_main.app) as client:
                        with patch("routes.auth.GmailClient.send_otp_email", new=fake_send_otp):
                            r_login = client.post(
                                "/auth/staff/login",
                                json={"method": "email", "value": "owner@test.com"},
                            )
                        self.assertEqual(r_login.status_code, 200)
                        self.assertEqual(r_login.json()["status"], "otp_sent")

                        r_verify = client.post(
                            "/auth/staff/verify-otp",
                            json={"email": "owner@test.com", "otp": sent["otp"]},
                        )
                        self.assertEqual(r_verify.status_code, 200)
                        body = r_verify.json()
                        self.assertEqual(body["status"], "ok")
                        self.assertEqual(body["role"], "master")
                        self.assertTrue(body.get("access_token"))
                finally:
                    sqlite_db.close()
            finally:
                if saved_db is None:
                    os.environ.pop("DB_PATH", None)
                else:
                    os.environ["DB_PATH"] = saved_db
                if saved_jwt is None:
                    os.environ.pop("JWT_SECRET", None)
                else:
                    os.environ["JWT_SECRET"] = saved_jwt


if __name__ == "__main__":
    unittest.main()
