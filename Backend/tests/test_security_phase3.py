import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class TestSecurityPhase3(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.temp_db = os.path.join(self.tmp_dir.name, "sec_test.db")
        self.saved_env = {
            "DB_PATH": os.environ.get("DB_PATH"),
            "JWT_SECRET": os.environ.get("JWT_SECRET"),
        }
        os.environ["DB_PATH"] = self.temp_db
        os.environ["JWT_SECRET"] = "test-only-ephemeral-jwt-secret-key-32bytes"

        for mod in list(sys.modules):
            if mod in (
                "main",
                "services.dependencies",
                "services.security",
                "services.DineIQ_Database_Sync",
                "routes.auth",
                "routes.dashboard",
                "routes.tickets",
                "routes.kitchen",
                "services.campaigns",
                "services.reviews",
                "agents.menu",
            ):
                sys.modules.pop(mod, None)

        import main as app_main
        importlib.reload(app_main)
        self.app_main = app_main
        self.client_cm = TestClient(app_main.app)
        self.client = self.client_cm.__enter__()

        from services.dependencies import sqlite_db
        from services.security import create_access_token
        self.db = sqlite_db
        self.create_token = create_access_token

        # Seed test master, admin, staff, and menu item in temp DB
        self.db.insert(
            "master",
            {
                "master_id": "master_0001",
                "name": "Master User",
                "email": "master@test.com",
                "phone": "9000000001",
                "role": "master",
                "is_active": 1,
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "staff",
            {
                "staff_id": "Staff_0001",
                "name": "Admin User",
                "email": "admin@test.com",
                "phone": "9000000002",
                "role": "admin",
                "is_active": 1,
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "staff",
            {
                "staff_id": "Staff_0002",
                "name": "Staff User",
                "email": "staff@test.com",
                "phone": "9000000003",
                "role": "staff",
                "is_active": 1,
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "menu",
            {
                "item_id": "Item_0001",
                "name": "Test Dish",
                "category": "Mains",
                "base_price": 100.0,
                "current_price": 100.0,
                "is_active": "ACTIVE",
            },
            queue_for_sync=False,
        )

    def tearDown(self):
        self.client_cm.__exit__(None, None, None)
        self.db.close()
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp_dir.cleanup()

    def _auth_header(self, subject: str, role: str, user_type: str = "staff", name: str = "Test"):
        token = self.create_token(subject=subject, role=role, user_type=user_type, name=name)
        return {"Authorization": f"Bearer {token}"}

    def test_staff_phone_login_cannot_bypass_otp(self):
        sent = {}

        def fake_send_otp(self_gmail, to_email, otp):
            sent["email"] = to_email
            sent["otp"] = otp

        with patch("routes.auth.GmailClient.send_otp_email", new=fake_send_otp):
            res = self.client.post("/auth/staff/login", json={"method": "phone", "value": "9000000001"})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "otp_sent")
        self.assertNotIn("access_token", body)
        self.assertEqual(sent["email"], "master@test.com")

        # Wrong OTP fails
        bad = self.client.post("/auth/staff/verify-otp", json={"email": "master@test.com", "otp": "000000"})
        self.assertEqual(bad.status_code, 200)
        self.assertEqual(bad.json()["status"], "error")
        self.assertNotIn("access_token", bad.json())

        # Valid OTP succeeds and issues JWT
        ok = self.client.post("/auth/staff/verify-otp", json={"email": "master@test.com", "otp": sent["otp"]})
        self.assertEqual(ok.status_code, 200)
        ok_body = ok.json()
        self.assertEqual(ok_body["status"], "ok")
        self.assertEqual(ok_body["role"], "master")
        self.assertTrue(ok_body.get("access_token"))

        # Returned JWT grants access to protected endpoint
        summary = self.client.get(
            "/dashboard/analytics/summary",
            headers={"Authorization": f"Bearer {ok_body['access_token']}"},
        )
        self.assertEqual(summary.status_code, 200)

    def test_public_admin_self_registration_blocked(self):
        # Unauthenticated registration blocked
        r_unauth = self.client.post(
            "/auth/staff/register",
            json={"name": "Attacker", "email": "atk@test.com", "phone": "9999999999", "role": "admin"},
        )
        self.assertEqual(r_unauth.status_code, 401)

        # Staff user cannot register anyone
        r_staff = self.client.post(
            "/auth/staff/register",
            headers=self._auth_header("Staff_0002", "staff"),
            json={"name": "New", "email": "new@test.com", "phone": "9888888888", "role": "staff"},
        )
        self.assertEqual(r_staff.status_code, 403)

        # Admin cannot provision another admin (only master can)
        r_admin = self.client.post(
            "/auth/staff/register",
            headers=self._auth_header("Staff_0001", "admin"),
            json={"name": "NewAdmin", "email": "na@test.com", "phone": "9777777777", "role": "admin"},
        )
        self.assertEqual(r_admin.status_code, 403)

        # Master can provision admin
        with patch("routes.auth.GmailClient.send_otp_email", return_value=None):
            r_master = self.client.post(
                "/auth/staff/register",
                headers=self._auth_header("master_0001", "master", user_type="master"),
                json={"name": "NewAdmin", "email": "na@test.com", "phone": "9777777777", "role": "admin"},
            )
        self.assertEqual(r_master.status_code, 200)
        self.assertEqual(r_master.json()["status"], "otp_sent")

    def test_invalid_expired_and_unconfigured_jwt(self):
        # Missing token
        self.assertEqual(self.client.get("/dashboard/analytics/summary").status_code, 401)

        # Invalid token
        self.assertEqual(
            self.client.get("/dashboard/analytics/summary", headers={"Authorization": "Bearer invalid.jwt.token"}).status_code,
            401,
        )

        # Expired token
        expired = self.create_token("Staff_0001", "admin", "staff", expires_in=-10)
        r_exp = self.client.get("/dashboard/analytics/summary", headers={"Authorization": f"Bearer {expired}"})
        self.assertEqual(r_exp.status_code, 401)

        # Missing JWT_SECRET fails securely (no hardcoded fallback)
        os.environ.pop("JWT_SECRET", None)
        r_nosecret = self.client.get("/dashboard/analytics/summary", headers={"Authorization": f"Bearer {expired}"})
        self.assertEqual(r_nosecret.status_code, 500)

    def test_rbac_protections_and_spoofing_prevention(self):
        customer_headers = self._auth_header("Cust_0001", "customer", user_type="customer")
        staff_headers = self._auth_header("Staff_0002", "staff", user_type="staff", name="Real Staff")
        admin_headers = self._auth_header("Staff_0001", "admin", user_type="staff", name="Real Admin")

        # Customer cannot access staff/kitchen/dashboard endpoints
        self.assertEqual(self.client.get("/kitchen/orders", headers=customer_headers).status_code, 403)
        self.assertEqual(self.client.get("/dashboard/analytics/summary", headers=customer_headers).status_code, 403)

        # Staff can view kitchen & submit ticket, but cannot approve tickets or mutate menu or view staff list
        self.assertEqual(self.client.get("/kitchen/orders", headers=staff_headers).status_code, 200)
        self.assertEqual(self.client.get("/dashboard/staff/list", headers=staff_headers).status_code, 403)
        self.assertEqual(
            self.client.post("/dashboard/menu/add", headers=staff_headers, json={"Item_ID": "X1"}).status_code,
            403,
        )

        t_res = self.client.post(
            "/tickets/submit",
            headers=staff_headers,
            json={
                "ticket_type": "EDIT",
                "item_id": "Item_0001",
                "creator_id": "SPOOFED_ID",
                "creator_name": "Spoof",
                "creator_role": "admin",
                "proposed_data": {"name": "Updated Dish", "evil_col; DROP TABLE menu": "x"},
            },
        )
        self.assertEqual(t_res.status_code, 200)
        ticket_id = t_res.json()["ticket_id"]

        # Staff cannot approve ticket
        self.assertEqual(
            self.client.post("/tickets/action", headers=staff_headers, json={"ticket_id": ticket_id, "action": "APPROVE"}).status_code,
            403,
        )

        # Admin approves ticket; admin_id/admin_role derived from JWT (ignores spoofed body)
        act = self.client.post(
            "/tickets/action",
            headers=admin_headers,
            json={"ticket_id": ticket_id, "action": "APPROVE", "admin_id": "SPOOF_ADMIN", "admin_role": "master"},
        )
        self.assertEqual(act.status_code, 200)
        row = self.db.fetch_one("SELECT creator_id, creator_role, admin_id, admin_role FROM menu_tickets WHERE ticket_id = ?", (ticket_id,))
        self.assertEqual(row["creator_id"], "Staff_0002")
        self.assertEqual(row["creator_role"], "staff")
        self.assertEqual(row["admin_id"], "Staff_0001")
        self.assertEqual(row["admin_role"], "admin")

        # Creator acknowledges ticket; disallowed proposed_data keys are stripped safely
        ack = self.client.post("/tickets/acknowledge", headers=staff_headers, json={"ticket_id": ticket_id})
        self.assertEqual(ack.status_code, 200)
        menu_item = self.db.fetch_one("SELECT name FROM menu WHERE item_id = 'Item_0001'")
        self.assertEqual(menu_item["name"], "Updated Dish")

    def test_sql_injection_attempts_blocked(self):
        admin_headers = self._auth_header("Staff_0001", "admin")
        payload_id = "Item_0001' OR '1'='1"

        r_upd = self.client.patch(
            f"/dashboard/menu/update/{payload_id}",
            headers=admin_headers,
            json={"Item_Name": "Hacked"},
        )
        self.assertEqual(r_upd.status_code, 404)

        r_del = self.client.delete(
            f"/dashboard/menu/delete/{payload_id}",
            headers=admin_headers,
        )
        self.assertEqual(r_del.status_code, 404)

        # Original item remains intact
        item = self.db.fetch_one("SELECT name FROM menu WHERE item_id = 'Item_0001'")
        self.assertEqual(item["name"], "Test Dish")

        # Identifier validation rejects unsafe SQL column names
        from services.sqlite import validate_sql_identifier
        with self.assertRaises(ValueError):
            validate_sql_identifier("name; DROP TABLE menu; --")

    def test_customer_authorized_otp_login_issues_jwt(self):
        sent = {}

        def fake_send_otp(self_gmail, to_email, otp):
            sent["otp"] = otp

        with patch("routes.auth.GmailClient.send_otp_email", new=fake_send_otp):
            r_signup = self.client.post(
                "/auth/signup",
                json={"name": "Alice", "email": "alice@test.com", "mobile": "9123456789", "table_number": "3"},
            )
        self.assertEqual(r_signup.status_code, 200)
        self.assertEqual(r_signup.json()["status"], "otp_sent")

        r_verify = self.client.post(
            "/auth/verify-otp",
            json={"email": "alice@test.com", "otp": sent["otp"]},
        )
        self.assertEqual(r_verify.status_code, 200)
        body = r_verify.json()
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body.get("access_token"))


if __name__ == "__main__":
    unittest.main()

