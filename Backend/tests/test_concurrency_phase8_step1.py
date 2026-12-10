from concurrent.futures import ThreadPoolExecutor
import importlib
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class TestConcurrencyPhase8Step1(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.temp_db = os.path.join(self.tmp_dir.name, "conc_test.db")
        self.saved_env = {
            "DB_PATH": os.environ.get("DB_PATH"),
            "JWT_SECRET": os.environ.get("JWT_SECRET"),
            "OTP_RATE_LIMIT_MAX": os.environ.get("OTP_RATE_LIMIT_MAX"),
        }
        os.environ["DB_PATH"] = self.temp_db
        os.environ["JWT_SECRET"] = "test-only-ephemeral-jwt-secret-key-32bytes"
        os.environ["OTP_RATE_LIMIT_MAX"] = "100"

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

        # Seed baseline customer, staff, and menu item
        self.db.insert(
            "customers",
            {
                "customer_id": "Cust_0001",
                "name": "Alice",
                "phone": "9111111111",
                "email": "alice@test.com",
                "table_number": 2,
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "staff",
            {
                "staff_id": "Staff_0001",
                "name": "Admin User",
                "email": "admin@test.com",
                "phone": "9000000001",
                "role": "admin",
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

        self.cust_headers = {
            "Authorization": f"Bearer {self.create_token('Cust_0001', 'customer', 'customer', email='alice@test.com', name='Alice')}"
        }
        self.admin_headers = {
            "Authorization": f"Bearer {self.create_token('Staff_0001', 'admin', 'staff', email='admin@test.com', name='Admin User')}"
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

    def test_busy_timeout_pragma_and_customer_id_beyond_9999(self):
        row = self.db.fetch_one("PRAGMA busy_timeout;")
        self.assertIsNotNone(row)
        self.assertEqual(list(row.values())[0], 5000)

        # Insert Cust_9999 and Cust_10000 to verify numeric ordering (not lexicographical)
        self.db.insert(
            "customers",
            {
                "customer_id": "Cust_9999",
                "name": "NineNine",
                "phone": "9999990001",
                "email": "ninenine@test.com",
            },
            queue_for_sync=False,
        )
        next_id = self.auth_routes.generate_next_customer_id()
        self.assertEqual(next_id, "Cust_10000")

        self.db.insert(
            "customers",
            {
                "customer_id": "Cust_10000",
                "name": "TenK",
                "phone": "9999990002",
                "email": "tenk@test.com",
            },
            queue_for_sync=False,
        )
        self.assertEqual(self.auth_routes.generate_next_customer_id(), "Cust_10001")

    def test_concurrent_customer_staff_and_master_id_generation(self):
        n = 8

        def create_customer(i: int):
            self.auth_routes.save_otp_for_email(
                f"cust{i}@test.com", "123456", name=f"Cust {i}", mobile=f"98000000{i:02d}"
            )
            row = self.db.fetch_one(
                "SELECT customer_id FROM customers WHERE email = ?", (f"cust{i}@test.com",)
            )
            return row["customer_id"]

        with ThreadPoolExecutor(max_workers=n) as pool:
            cust_ids = list(pool.map(create_customer, range(n)))
        self.assertEqual(len(set(cust_ids)), n)

        def create_staff(i: int):
            self.auth_routes.save_otp_for_dashboard_user(
                f"staff{i}@test.com", "123456", name=f"Staff {i}", phone=f"97000000{i:02d}", role="staff"
            )
            row = self.db.fetch_one(
                "SELECT staff_id FROM staff WHERE email = ?", (f"staff{i}@test.com",)
            )
            return row["staff_id"]

        with ThreadPoolExecutor(max_workers=n) as pool:
            staff_ids = list(pool.map(create_staff, range(n)))
        self.assertEqual(len(set(staff_ids)), n)

        def create_master(i: int):
            with self.db.transaction():
                m_id = self.auth_routes.generate_next_master_id()
                self.db.insert(
                    "master",
                    {
                        "master_id": m_id,
                        "name": f"Master {i}",
                        "email": f"master{i}@test.com",
                        "phone": f"96000000{i:02d}",
                        "role": "master",
                        "is_active": 1,
                    },
                    queue_for_sync=False,
                )
                return m_id

        with ThreadPoolExecutor(max_workers=n) as pool:
            master_ids = list(pool.map(create_master, range(n)))
        self.assertEqual(len(set(master_ids)), n)
        self.assertTrue(all(mid.startswith("master_") for mid in master_ids))

    def test_concurrent_ticket_campaign_review_chat_and_order_creation(self):
        n = 8

        # 1. Concurrent Tickets
        def create_ticket(i: int):
            res = self.client.post(
                "/tickets/submit",
                headers=self.admin_headers,
                json={
                    "ticket_type": "ADD",
                    "proposed_data": {"name": f"Dish {i}", "price": 100},
                },
            )
            self.assertEqual(res.status_code, 200)
            return res.json()["ticket_id"]

        with ThreadPoolExecutor(max_workers=n) as pool:
            ticket_ids = list(pool.map(create_ticket, range(n)))
        self.assertEqual(len(set(ticket_ids)), n)
        self.assertTrue(all(tid.startswith("Tick_") for tid in ticket_ids))

        # 2. Concurrent Campaigns
        from services.campaigns import CampaignInternal, process_single_campaign

        def create_campaign(i: int):
            cid, _ = process_single_campaign(
                CampaignInternal(
                    campaign_text=f"Promo {i}",
                    target_customer_category="All",
                    start_datetime="2026-12-10 10:00",
                    end_datetime="2026-12-20 10:00",
                    campaign_message_count=1,
                    campaign_type="Email",
                    message_templates=["Hello!"],
                    message_send_timings=["2026-12-11 10:00"],
                )
            )
            return cid

        with ThreadPoolExecutor(max_workers=n) as pool:
            campaign_ids = list(pool.map(create_campaign, range(n)))
        self.assertEqual(len(set(campaign_ids)), n)
        self.assertTrue(all(cid.startswith("Cmp_") for cid in campaign_ids))

        # 3. Concurrent Reviews
        def create_review(i: int):
            res = self.client.post(
                "/reviews/submit",
                headers=self.cust_headers,
                json={
                    "Food_Quality": 5,
                    "Service": 5,
                    "Cleanliness": 5,
                    "Value_For_Money": 5,
                    "Overall_Experience": 5,
                    "Additional_Comments": f"Nice {i}",
                    "Review_Type": "Appreciation",
                },
            )
            self.assertEqual(res.status_code, 200)
            return res.json()["review_id"]

        with ThreadPoolExecutor(max_workers=n) as pool:
            review_ids = list(pool.map(create_review, range(n)))
        self.assertEqual(len(set(review_ids)), n)
        self.assertTrue(all(rid.startswith("Rev_") for rid in review_ids))

        # 4. Concurrent Chats (SQLite-backed Chat_XXXXX)
        def create_chat(i: int):
            res = self.client.post(
                "/chatbot/save-chat",
                headers=self.cust_headers,
                json={
                    "clientId": "Cust_0001",
                    "chatId": "client-ignored",
                    "clientName": "Alice",
                    "clientEmail": "alice@test.com",
                    "clientPhone": "9111111111",
                    "date": "2026-12-10",
                    "time": "10:00:00",
                    "transcriptText": f"Chat message {i}",
                },
            )
            self.assertEqual(res.status_code, 200)
            return res.json()["chatId"]

        with ThreadPoolExecutor(max_workers=n) as pool:
            chat_ids = list(pool.map(create_chat, range(n)))
        self.assertEqual(len(set(chat_ids)), n)
        self.assertTrue(all(cid.startswith("Chat_") for cid in chat_ids))

        # 5. Concurrent Orders
        def create_order(i: int):
            res = self.client.post(
                "/place-order",
                headers=self.cust_headers,
                json={
                    "customer_email": "alice@test.com",
                    "table_number": 2,
                    "cart_items": [{"id": "ITEM_1", "quantity": 1}],
                },
            )
            self.assertEqual(res.status_code, 200)
            return res.json()["order_id"]

        with ThreadPoolExecutor(max_workers=n) as pool:
            order_ids = list(pool.map(create_order, range(n)))
        self.assertEqual(len(set(order_ids)), n)
        self.assertTrue(all(oid.startswith("Ord_") for oid in order_ids))

    def test_independent_connections_simultaneous_barrier_and_rollback(self):
        from services.sqlite import SQLiteClient

        n = 8
        barrier = threading.Barrier(n)

        def worker(i: int):
            conn_client = SQLiteClient(db_path=self.temp_db)
            try:
                barrier.wait(timeout=5)
                with conn_client.transaction():
                    cid = conn_client.next_sequential_id(
                        "customers", "customer_id", "Cust_", width=4
                    )
                    conn_client.insert(
                        "customers",
                        {
                            "customer_id": cid,
                            "name": f"Barrier {i}",
                            "phone": f"95550000{i:02d}",
                            "email": f"barrier{i}@test.com",
                        },
                        queue_for_sync=False,
                    )
                    return cid
            finally:
                conn_client.close()

        with ThreadPoolExecutor(max_workers=n) as pool:
            ids = list(pool.map(worker, range(n)))

        self.assertEqual(len(set(ids)), n)
        self.assertTrue(all(cid.startswith("Cust_") for cid in ids))

        # Verify rollback when a subsequent insert in the same transaction fails
        before_count = self.db.fetch_one("SELECT COUNT(*) AS c FROM customers")["c"]
        with self.assertRaises(Exception):
            with self.db.transaction():
                cid = self.db.next_sequential_id(
                    "customers", "customer_id", "Cust_", width=4
                )
                self.db.insert(
                    "customers",
                    {
                        "customer_id": cid,
                        "name": "Should Rollback",
                        "phone": "9555999999",
                        "email": "rollback@test.com",
                    },
                    queue_for_sync=False,
                )
                raise RuntimeError("Simulated downstream failure")

        after_count = self.db.fetch_one("SELECT COUNT(*) AS c FROM customers")["c"]
        self.assertEqual(before_count, after_count)
        self.assertIsNone(
            self.db.fetch_one(
                "SELECT 1 FROM customers WHERE email = ?", ("rollback@test.com",)
            )
        )


if __name__ == "__main__":
    unittest.main()
