import importlib
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
import jwt

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class TestStaffPhoneAuthIssue6(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.temp_db = os.path.join(self.tmp_dir.name, "issue6_auth.db")
        self.saved_env = {
            "DB_PATH": os.environ.get("DB_PATH"),
            "JWT_SECRET": os.environ.get("JWT_SECRET"),
            "OTP_RATE_LIMIT_MAX": os.environ.get("OTP_RATE_LIMIT_MAX"),
        }
        os.environ["DB_PATH"] = self.temp_db
        os.environ["JWT_SECRET"] = "test-only-ephemeral-jwt-secret-32bytes"

        for mod in list(sys.modules):
            if mod == "main" or mod.startswith(("routes.", "agents.", "services.")):
                sys.modules.pop(mod, None)

        import main as app_main
        importlib.reload(app_main)
        self.client_cm = TestClient(app_main.app)
        self.client = self.client_cm.__enter__()

        from services.dependencies import sqlite_db
        import routes.auth as auth_routes

        auth_routes._otp_rate_buckets.clear()
        self.auth_routes = auth_routes
        self.db = sqlite_db

        self.db.insert(
            "staff",
            {
                "staff_id": "Staff_0001",
                "name": "Alice Manager",
                "email": "alice.mgr@test.com",
                "phone": "9111222333",
                "role": "manager",
                "is_active": 1,
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "staff",
            {
                "staff_id": "Staff_0002",
                "name": "Inactive Staff",
                "email": "inactive@test.com",
                "phone": "9444555666",
                "role": "staff",
                "is_active": 0,
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "master",
            {
                "master_id": "master_0001",
                "name": "Master Admin",
                "email": "master@test.com",
                "phone": "9555666777",
                "role": "master",
                "is_active": 1,
            },
            queue_for_sync=False,
        )

    def tearDown(self):
        self.client_cm.__exit__(None, None, None)
        try:
            self.db.close()
        except Exception:
            pass
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp_dir.cleanup()

    def test_phone_login_is_indistinguishable_and_discloses_no_pii(self):
        with patch("routes.auth.GmailClient.send_otp_email", return_value=True) as mock_send:
            r_reg = self.client.post("/auth/staff/login", json={"method": "phone", "value": "9111222333"})
            r_unreg = self.client.post("/auth/staff/login", json={"method": "phone", "value": "9999999999"})
            r_inactive = self.client.post("/auth/staff/login", json={"method": "phone", "value": "9444555666"})

        for r in (r_reg, r_unreg, r_inactive):
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertEqual(body["status"], "otp_sent")
            self.assertNotIn("email", body)
            self.assertNotIn("name", body)
            self.assertNotIn("role", body)
            self.assertNotIn("access_token", body)

        self.assertEqual(r_reg.json(), r_unreg.json())
        self.assertEqual(r_reg.json(), r_inactive.json())
        # Only active registered staff receives an OTP email
        self.assertEqual(mock_send.call_count, 1)
        self.assertEqual(mock_send.call_args[0][0], "alice.mgr@test.com")

    def test_phone_otp_verify_valid_invalid_expired_and_jwt_claims(self):
        with patch("routes.auth.GmailClient.send_otp_email", return_value=True) as mock_send:
            self.client.post("/auth/staff/login", json={"method": "phone", "value": "9111222333"})
        sent_otp = mock_send.call_args[0][1]

        # Invalid OTP rejected
        r_bad = self.client.post("/auth/staff/verify-otp", json={"phone": "9111222333", "otp": "000000"})
        self.assertEqual(r_bad.status_code, 200)
        self.assertEqual(r_bad.json()["status"], "error")
        self.assertNotIn("access_token", r_bad.json())

        # Expired OTP rejected
        self.db.execute(
            "UPDATE staff_auth SET otp_expires_at = ? WHERE staff_id = ?",
            (int(time.time()) - 60, "Staff_0001"),
        )
        r_exp = self.client.post("/auth/staff/verify-otp", json={"phone": "9111222333", "otp": sent_otp})
        self.assertEqual(r_exp.json()["status"], "error")
        self.assertIn("expired", r_exp.json()["message"].lower())

        # Restore expiry and verify valid OTP succeeds with full JWT & profile
        self.db.execute(
            "UPDATE staff_auth SET otp_expires_at = ?, otp_attempts = 0 WHERE staff_id = ?",
            (int(time.time()) + 300, "Staff_0001"),
        )
        r_ok = self.client.post("/auth/staff/verify-otp", json={"phone": "9111222333", "otp": sent_otp})
        self.assertEqual(r_ok.status_code, 200)
        body = r_ok.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["staff_id"], "Staff_0001")
        self.assertEqual(body["email"], "alice.mgr@test.com")
        self.assertEqual(body["name"], "Alice Manager")
        self.assertEqual(body["role"], "manager")

        decoded = jwt.decode(body["access_token"], os.environ["JWT_SECRET"], algorithms=["HS256"])
        self.assertEqual(decoded["sub"], "Staff_0001")
        self.assertEqual(decoded["role"], "manager")
        self.assertEqual(decoded["email"], "alice.mgr@test.com")

    def test_email_otp_verification_backward_compatible_and_rate_limited(self):
        with patch("routes.auth.GmailClient.send_otp_email", return_value=True) as mock_send:
            r_login = self.client.post("/auth/staff/login", json={"method": "email", "value": "alice.mgr@test.com"})
        self.assertEqual(r_login.status_code, 200)
        self.assertNotIn("name", r_login.json())
        self.assertNotIn("role", r_login.json())
        sent_otp = mock_send.call_args[0][1]

        r_ok = self.client.post("/auth/staff/verify-otp", json={"email": "alice.mgr@test.com", "otp": sent_otp})
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["status"], "ok")
        self.assertTrue(r_ok.json().get("access_token"))

        # Rate limit protects /auth/staff/login and /auth/staff/verify-otp
        self.auth_routes._otp_rate_buckets.clear()
        with patch.object(self.auth_routes, "OTP_RATE_LIMIT_MAX", 2), \
             patch("routes.auth.GmailClient.send_otp_email", return_value=True):
            self.assertEqual(
                self.client.post("/auth/staff/login", json={"method": "phone", "value": "9000000011"}).status_code,
                200,
            )
            self.assertEqual(
                self.client.post("/auth/staff/login", json={"method": "phone", "value": "9000000012"}).status_code,
                200,
            )
            self.assertEqual(
                self.client.post("/auth/staff/login", json={"method": "phone", "value": "9000000013"}).status_code,
                429,
            )

    def test_c1_cooldown_and_smtp_failure_are_indistinguishable(self):
        # Resend cooldown returns uniform 200 and prevents duplicate OTP sends
        with patch("routes.auth.GmailClient.send_otp_email", return_value=True) as mock_send:
            r_first = self.client.post("/auth/staff/login", json={"method": "phone", "value": "9111222333"})
            r_cooldown = self.client.post("/auth/staff/login", json={"method": "phone", "value": "9111222333"})
            r_unknown = self.client.post("/auth/staff/login", json={"method": "phone", "value": "9888777666"})

        self.assertEqual(r_first.status_code, 200)
        self.assertEqual(r_cooldown.status_code, 200)
        self.assertEqual(r_unknown.status_code, 200)
        self.assertEqual(r_cooldown.json(), r_unknown.json())
        self.assertEqual(r_first.json(), r_cooldown.json())
        self.assertEqual(mock_send.call_count, 1)

        # SMTP failure on active registered account does not return 500 or leak existence
        self.db.execute("UPDATE staff_auth SET otp_sent_at = 0 WHERE staff_id = ?", ("Staff_0001",))
        with patch("routes.auth.GmailClient.send_otp_email", side_effect=RuntimeError("smtp down")):
            r_smtp_fail = self.client.post("/auth/staff/login", json={"method": "phone", "value": "9111222333"})
        self.assertEqual(r_smtp_fail.status_code, 200)
        self.assertEqual(r_smtp_fail.json(), r_unknown.json())

    def test_c2_standardized_otp_verification_errors_and_lockout(self):
        with patch("routes.auth.GmailClient.send_otp_email", return_value=True) as mock_send:
            self.client.post("/auth/staff/login", json={"method": "phone", "value": "9111222333"})
        sent_otp = mock_send.call_args[0][1]

        r_nonexistent = self.client.post("/auth/staff/verify-otp", json={"phone": "9999999999", "otp": "123456"})
        r_inactive = self.client.post("/auth/staff/verify-otp", json={"phone": "9444555666", "otp": "123456"})
        r_wrong = self.client.post("/auth/staff/verify-otp", json={"phone": "9111222333", "otp": "000000"})

        self.db.execute(
            "UPDATE staff_auth SET otp_expires_at = ? WHERE staff_id = ?",
            (int(time.time()) - 60, "Staff_0001"),
        )
        r_expired = self.client.post("/auth/staff/verify-otp", json={"phone": "9111222333", "otp": sent_otp})

        for r in (r_nonexistent, r_inactive, r_wrong, r_expired):
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"status": "error", "message": "Invalid or expired OTP"})

        # Lockout after MAX_OTP_ATTEMPTS clears OTP and returns standardized message
        self.db.execute(
            "UPDATE staff_auth SET otp_expires_at = ?, otp_attempts = 0 WHERE staff_id = ?",
            (int(time.time()) + 300, "Staff_0001"),
        )
        for _ in range(5):
            r_try = self.client.post("/auth/staff/verify-otp", json={"phone": "9111222333", "otp": "000000"})
            self.assertEqual(r_try.json(), {"status": "error", "message": "Invalid or expired OTP"})

        r_after_lockout = self.client.post("/auth/staff/verify-otp", json={"phone": "9111222333", "otp": sent_otp})
        self.assertEqual(r_after_lockout.json(), {"status": "error", "message": "Invalid or expired OTP"})

    def test_c3_rate_limit_buckets_expire_and_stay_bounded(self):
        self.auth_routes._otp_rate_buckets.clear()
        self.auth_routes._otp_rate_last_sweep = 0
        old_ts = int(time.time()) - self.auth_routes.OTP_RATE_LIMIT_WINDOW - 5
        self.auth_routes._otp_rate_buckets["stale_key"] = [old_ts]

        with patch.object(self.auth_routes, "OTP_RATE_LIMIT_MAX_BUCKETS", 2), \
             patch.object(self.auth_routes, "OTP_RATE_LIMIT_MAX", 1):
            # Sweep removes stale_key before inserting active_1
            self.auth_routes._check_otp_rate_limit("active_1")
            self.assertNotIn("stale_key", self.auth_routes._otp_rate_buckets)

            self.auth_routes._check_otp_rate_limit("active_2")
            self.assertEqual(len(self.auth_routes._otp_rate_buckets), 2)

            # New key is rejected rather than evicting active_1/active_2
            with self.assertRaises(self.auth_routes.HTTPException) as ctx:
                self.auth_routes._check_otp_rate_limit("overflow_key")
            self.assertEqual(ctx.exception.status_code, 429)
            self.assertIn("active_1", self.auth_routes._otp_rate_buckets)
            self.assertIn("active_2", self.auth_routes._otp_rate_buckets)
            self.assertNotIn("overflow_key", self.auth_routes._otp_rate_buckets)

            # Existing active_1 limit is still enforced
            with self.assertRaises(self.auth_routes.HTTPException) as ctx2:
                self.auth_routes._check_otp_rate_limit("active_1")
            self.assertEqual(ctx2.exception.status_code, 429)

    def test_c4_concurrent_otp_verification_consumes_once_and_master_works(self):
        with patch("routes.auth.GmailClient.send_otp_email", return_value=True) as mock_send:
            self.client.post("/auth/staff/login", json={"method": "phone", "value": "9555666777"})
        master_otp = mock_send.call_args[0][1]

        barrier = threading.Barrier(5)
        results = []
        results_lock = threading.Lock()

        def worker():
            barrier.wait()
            res = self.auth_routes.verify_otp_for_dashboard_user(phone="9555666777", otp=master_otp)
            with results_lock:
                results.append(res)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        successes = [r for r in results if r.get("ok")]
        failures = [r for r in results if not r.get("ok")]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 4)
        self.assertEqual(successes[0]["role"], "master")
        self.assertEqual(successes[0]["email"], "master@test.com")
        for f in failures:
            self.assertEqual(f["message"], "Invalid or expired OTP")


if __name__ == "__main__":
    unittest.main()
