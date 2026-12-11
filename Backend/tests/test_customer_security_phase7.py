import importlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class TestCustomerSecurityPhase7(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.temp_db = os.path.join(self.tmp_dir.name, "cust_sec_test.db")
        self.saved_env = {
            "DB_PATH": os.environ.get("DB_PATH"),
            "JWT_SECRET": os.environ.get("JWT_SECRET"),
            "OTP_RATE_LIMIT_MAX": os.environ.get("OTP_RATE_LIMIT_MAX"),
            "OTP_RATE_LIMIT_WINDOW": os.environ.get("OTP_RATE_LIMIT_WINDOW"),
            "OTP_RESEND_COOLDOWN_SECONDS": os.environ.get("OTP_RESEND_COOLDOWN_SECONDS"),
        }
        os.environ["DB_PATH"] = self.temp_db
        os.environ["JWT_SECRET"] = "test-only-ephemeral-jwt-secret-key-32bytes"

        for mod in list(sys.modules):
            if mod == "main" or mod.startswith(("routes.", "agents.", "services.")):
                sys.modules.pop(mod, None)

        import main as app_main
        importlib.reload(app_main)
        self.app_main = app_main
        self.client_cm = TestClient(app_main.app)
        self.client = self.client_cm.__enter__()

        from services.dependencies import sqlite_db
        from services.security import create_access_token
        import routes.auth as auth_routes

        auth_routes._otp_rate_buckets.clear()
        self.auth_routes = auth_routes
        self.db = sqlite_db
        self.create_token = create_access_token

        # Seed two customers, a staff member, and an active menu item
        self.db.insert(
            "customers",
            {
                "customer_id": "CUST_ALICE",
                "name": "Alice",
                "phone": "9111111111",
                "email": "alice@test.com",
                "table_number": 4,
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "customers",
            {
                "customer_id": "CUST_BOB",
                "name": "Bob",
                "phone": "9222222222",
                "email": "bob@test.com",
                "table_number": 4,
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "staff",
            {
                "staff_id": "Staff_0001",
                "name": "Staff User",
                "email": "staff@test.com",
                "phone": "9000000001",
                "role": "manager",
                "is_active": 1,
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "menu",
            {
                "item_id": "ITEM_1",
                "name": "Margherita Pizza",
                "category": "Pizza",
                "base_price": 250.0,
                "current_price": 250.0,
                "is_active": "ACTIVE",
            },
            queue_for_sync=False,
        )

        self.alice_headers = {
            "Authorization": f"Bearer {self.create_token('CUST_ALICE', 'customer', 'customer', email='alice@test.com', name='Alice')}"
        }
        self.bob_headers = {
            "Authorization": f"Bearer {self.create_token('CUST_BOB', 'customer', 'customer', email='bob@test.com', name='Bob')}"
        }
        self.staff_headers = {
            "Authorization": f"Bearer {self.create_token('Staff_0001', 'manager', 'staff', email='staff@test.com', name='Staff User')}"
        }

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

    def test_check_user_non_enumeration_and_no_pii_leak(self):
        with patch("routes.auth.GmailClient.send_otp_email", return_value=True) as mock_send:
            res_existing_email = self.client.post(
                "/auth/check-user", json={"method": "email", "value": "alice@test.com"}
            )
            res_unknown_email = self.client.post(
                "/auth/check-user", json={"method": "email", "value": "nobody@test.com"}
            )
            res_existing_phone = self.client.post(
                "/auth/check-user", json={"method": "phone", "value": "9222222222"}
            )
            res_unknown_phone = self.client.post(
                "/auth/check-user", json={"method": "phone", "value": "9999999999"}
            )

        for r in (res_existing_email, res_unknown_email, res_existing_phone, res_unknown_phone):
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertEqual(body["status"], "otp_sent")
            self.assertNotIn("id", body)
            self.assertNotIn("name", body)
            self.assertNotIn("email", body)
            self.assertNotIn("mobile", body)
            self.assertNotIn("access_token", body)

        self.assertEqual(res_existing_email.json()[
                         "message"], res_unknown_email.json()["message"])
        self.assertEqual(res_existing_phone.json()[
                         "message"], res_unknown_phone.json()["message"])
        # Only existing email & phone actually trigger an email send
        self.assertEqual(mock_send.call_count, 2)

    def test_signup_conflict_returns_generic_message_without_pii(self):
        with patch("routes.auth.GmailClient.send_otp_email", return_value=True):
            res = self.client.post(
                "/auth/signup",
                json={"name": "Imposter", "mobile": "9111111111",
                      "email": "other@test.com"},
            )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "error")
        msg = str(body.get("message", ""))
        self.assertNotIn("alice@test.com", msg.lower())
        self.assertNotIn("Alice", msg)

    def test_otp_expiry_attempt_lockout_and_valid_login(self):
        with patch("routes.auth.GmailClient.send_otp_email", return_value=True) as mock_send:
            res = self.client.post(
                "/auth/check-user", json={"method": "email", "value": "alice@test.com"}
            )
        self.assertEqual(res.status_code, 200)
        sent_otp = mock_send.call_args[0][1]

        # 5 wrong attempts trigger lockout
        for i in range(5):
            r = self.client.post(
                "/auth/verify-otp", json={"email": "alice@test.com", "otp": "000000"}
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["status"], "error")
            if i == 4:
                self.assertIn("Too many failed OTP attempts",
                              r.json()["message"])

        # Even the previously valid OTP is now rejected
        r_after = self.client.post(
            "/auth/verify-otp", json={"email": "alice@test.com", "otp": sent_otp}
        )
        self.assertEqual(r_after.json()["status"], "error")

        # Expired OTP rejection
        self.db.execute(
            "UPDATE customer_auth SET otp_hash = ?, otp_expires_at = ?, otp_attempts = 0 WHERE customer_id = ?",
            (self.auth_routes.sha256("123456"),
             int(time.time()) - 60, "CUST_ALICE"),
        )
        r_exp = self.client.post(
            "/auth/verify-otp", json={"email": "alice@test.com", "otp": "123456"}
        )
        self.assertEqual(r_exp.json()["status"], "error")
        self.assertIn("expired", r_exp.json()["message"].lower())

        # Fresh valid OTP succeeds and returns bearer token
        self.db.execute(
            "UPDATE customer_auth SET otp_hash = ?, otp_expires_at = ?, otp_attempts = 0 WHERE customer_id = ?",
            (self.auth_routes.sha256("654321"), int(
                time.time()) + 300, "CUST_ALICE"),
        )
        r_ok = self.client.post(
            "/auth/verify-otp", json={"email": "alice@test.com", "otp": "654321"}
        )
        self.assertEqual(r_ok.status_code, 200)
        ok_body = r_ok.json()
        self.assertEqual(ok_body["status"], "ok")
        self.assertTrue(ok_body.get("access_token"))
        self.assertEqual(ok_body["id"], "CUST_ALICE")

        # Same OTP cannot be reused after successful login
        r_reuse = self.client.post(
            "/auth/verify-otp", json={"email": "alice@test.com", "otp": "654321"}
        )
        self.assertEqual(r_reuse.status_code, 200)
        self.assertEqual(r_reuse.json()["status"], "error")

    def test_otp_resend_cooldown_and_rate_limit(self):
        with patch("routes.auth.GmailClient.send_otp_email", return_value=True):
            r1 = self.client.post(
                "/auth/check-user", json={"method": "email", "value": "alice@test.com"}
            )
            self.assertEqual(r1.status_code, 200)
            r2 = self.client.post(
                "/auth/check-user", json={"method": "email", "value": "alice@test.com"}
            )
            self.assertEqual(r2.status_code, 429)

        # Rate limit per IP/email bucket
        self.auth_routes._otp_rate_buckets.clear()
        with patch.object(self.auth_routes, "OTP_RATE_LIMIT_MAX", 2), \
                patch("routes.auth.GmailClient.send_otp_email", return_value=True):
            self.assertEqual(
                self.client.post(
                    "/auth/check-user", json={"method": "email", "value": "unknown1@test.com"}).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    "/auth/check-user", json={"method": "email", "value": "unknown2@test.com"}).status_code,
                200,
            )
            r_limited = self.client.post(
                "/auth/check-user", json={"method": "email", "value": "unknown3@test.com"}
            )
            self.assertEqual(r_limited.status_code, 429)

    def test_order_endpoints_auth_and_ownership(self):
        # Unauthenticated registered customer email is rejected on /place-order
        r_unauth_reg = self.client.post(
            "/place-order",
            json={
                "customer_email": "alice@test.com",
                "table_number": 3,
                "cart_items": [{"id": "ITEM_1", "quantity": 1}],
            },
        )
        self.assertEqual(r_unauth_reg.status_code, 401)

        # Guest checkout remains allowed without JWT
        r_guest = self.client.post(
            "/place-order",
            json={
                "customer_email": "guest@dineiq.com",
                "table_number": 3,
                "cart_items": [{"id": "ITEM_1", "quantity": 1}],
            },
        )
        self.assertEqual(r_guest.status_code, 200)

        # Authenticated Alice places an order
        r_alice_order = self.client.post(
            "/place-order",
            headers=self.alice_headers,
            json={
                "customer_email": "alice@test.com",
                "table_number": 4,
                "cart_items": [{"id": "ITEM_1", "quantity": 1}],
            },
        )
        self.assertEqual(r_alice_order.status_code, 200)

        # /order-history/{email}
        self.assertEqual(self.client.get(
            "/order-history/alice@test.com").status_code, 401)
        self.assertEqual(
            self.client.get("/order-history/alice@test.com",
                            headers=self.bob_headers).status_code,
            403,
        )
        r_hist_alice = self.client.get(
            "/order-history/alice@test.com", headers=self.alice_headers)
        self.assertEqual(r_hist_alice.status_code, 200)
        self.assertEqual(len(r_hist_alice.json()["orders"]), 1)

        # Staff can also view customer order history
        self.assertEqual(
            self.client.get("/order-history/alice@test.com",
                            headers=self.staff_headers).status_code,
            200,
        )

        # /active-order/{table_number}
        self.assertEqual(self.client.get("/active-order/4").status_code, 401)
        r_active_bob = self.client.get(
            "/active-order/4", headers=self.bob_headers)
        self.assertEqual(r_active_bob.status_code, 200)
        self.assertIsNone(r_active_bob.json()["order"])

        r_active_alice = self.client.get(
            "/active-order/4", headers=self.alice_headers)
        self.assertEqual(r_active_alice.status_code, 200)
        self.assertIsNotNone(r_active_alice.json()["order"])

    def test_reviews_chatbot_and_preferences_auth_and_ownership(self):
        valid_review = {
            "Food_Quality": 5,
            "Service": 5,
            "Cleanliness": 5,
            "Value_For_Money": 5,
            "Overall_Experience": 5,
            "Additional_Comments": "Great!",
            "Review_Type": "Appreciation",
        }
        # /reviews/submit
        self.assertEqual(
            self.client.post("/reviews/submit", json=valid_review).status_code,
            401,
        )
        r_rev = self.client.post(
            "/reviews/submit",
            headers=self.alice_headers,
            json=valid_review,
        )
        self.assertEqual(r_rev.status_code, 200)
        review_id = r_rev.json()["review_id"]

        # Bob cannot overwrite Alice's review
        r_rev_bob = self.client.post(
            "/reviews/submit",
            headers=self.bob_headers,
            json={**valid_review, "Review_ID": review_id,
                  "Overall_Experience": 1},
        )
        self.assertEqual(r_rev_bob.status_code, 403)

        # /reviews/customer/{email}
        self.assertEqual(self.client.get(
            "/reviews/customer/alice@test.com").status_code, 401)
        self.assertEqual(
            self.client.get("/reviews/customer/alice@test.com",
                            headers=self.bob_headers).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/reviews/customer/alice@test.com",
                            headers=self.alice_headers).status_code,
            200,
        )

        # /chatbot/save-chat
        chat_payload = {
            "clientId": "CUST_ALICE",
            "chatId": "Chat_00001",
            "clientName": "Alice",
            "clientEmail": "alice@test.com",
            "clientPhone": "9111111111",
            "date": "2026-12-10",
            "time": "10:00:00",
            "transcriptText": "User: Hi",
        }
        guest_response = self.client.post(
            "/chatbot/save-chat", json=chat_payload)
        self.assertEqual(guest_response.status_code, 200)
        self.assertEqual(guest_response.json()["status"], "ignored")

        invalid_token_response = self.client.post(
            "/chatbot/save-chat",
            headers={"Authorization": "Bearer invalid-token"},
            json=chat_payload,
        )
        self.assertEqual(invalid_token_response.status_code, 401)
        self.assertEqual(
            self.client.post(
                "/chatbot/save-chat", headers=self.bob_headers, json=chat_payload).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/chatbot/save-chat", headers=self.alice_headers, json=chat_payload).status_code,
            200,
        )

        # /save-preferences
        pref_payload = {"email": "alice@test.com",
                        "preferences": {"dietary": "Veg"}}
        self.assertEqual(self.client.post("/save-preferences",
                         json=pref_payload).status_code, 401)
        self.assertEqual(
            self.client.post(
                "/save-preferences", headers=self.bob_headers, json=pref_payload).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/save-preferences", headers=self.alice_headers, json=pref_payload).status_code,
            200,
        )

    def test_llm_chat_guest_no_customer_lookup_and_jwt_personalization(self):
        import agents.chatbot as chatbot_mod

        captured_prompts = []

        def fake_groq(prompt):
            captured_prompts.append(prompt)
            return "Hello! How can I help?"

        guest_spoof_payload = {
            "chatHistory": [],
            "userMessage": "What do you recommend?",
            "clientName": "Guest",
            "clientId": "CUST_ALICE",
            "clientEmail": "alice@test.com",
            "clientPhone": "9111111111",
        }

        with patch("agents.chatbot.classify_intent", return_value={"action": "general", "filters": [], "veg_only": False}), \
                patch("agents.chatbot.groq_client.call_groq_with_retry", side_effect=fake_groq), \
                patch("agents.chatbot.get_customer_details", wraps=chatbot_mod.get_customer_details) as mock_lookup:
            r_guest = self.client.post(
                "/chatbot/llm-chat", json=guest_spoof_payload)
            self.assertEqual(r_guest.status_code, 200)
            self.assertEqual(
                r_guest.json()["response"], "Hello! How can I help?")
            mock_lookup.assert_not_called()
            self.assertIn("User STATUS: GUEST", captured_prompts[-1])
            self.assertNotIn("Alice", captured_prompts[-1])
            self.assertNotIn("alice@test.com", captured_prompts[-1])

            # Verified JWT caller gets personalization from JWT identity (ignoring spoofed Bob fields)
            r_auth = self.client.post(
                "/chatbot/llm-chat",
                headers=self.alice_headers,
                json={
                    "chatHistory": [],
                    "userMessage": "Hi again!",
                    "clientName": "Guest",
                    "clientId": "CUST_BOB",
                    "clientEmail": "bob@test.com",
                    "clientPhone": "9222222222",
                },
            )
            self.assertEqual(r_auth.status_code, 200)
            mock_lookup.assert_called_once_with(
                "alice@test.com", "", "CUST_ALICE")
            self.assertIn("User STATUS: LOGGED IN.", captured_prompts[-1])
            self.assertIn("Name: Alice.", captured_prompts[-1])
            self.assertNotIn("Bob", captured_prompts[-1])


if __name__ == "__main__":
    unittest.main()
