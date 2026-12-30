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


class TestOrderPhase4(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.temp_db = os.path.join(self.tmp_dir.name, "order_test.db")
        self.saved_env = {
            "DB_PATH": os.environ.get("DB_PATH"),
            "JWT_SECRET": os.environ.get("JWT_SECRET"),
        }
        os.environ["DB_PATH"] = self.temp_db
        os.environ["JWT_SECRET"] = "test-only-phase4-jwt-secret-32bytes"

        for mod in list(sys.modules):
            if mod in (
                "main",
                "services.dependencies",
                "services.favorites",
                "services.DineIQ_Database_Sync",
                "routes.order",
                "routes.kitchen",
                "agents.categorization",
            ):
                sys.modules.pop(mod, None)

        import main as app_main
        importlib.reload(app_main)
        self.client_cm = TestClient(app_main.app)
        self.client = self.client_cm.__enter__()

        from services.dependencies import sqlite_db
        from services.security import create_access_token
        self.db = sqlite_db
        self.cust_headers = {
            "Authorization": f"Bearer {create_access_token('Cust_0001', 'customer', 'customer', email='alice@test.com', name='Alice')}"
        }

        # Seed registered customer and menu items
        self.db.insert(
            "customers",
            {
                "customer_id": "Cust_0001",
                "name": "Alice",
                "email": "alice@test.com",
                "phone": "9123456789",
                "table_number": 3,
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "menu",
            {
                "item_id": "Item_0001",
                "name": "Burger",
                "category": "Mains",
                "base_price": 500.0,
                "current_price": 500.0,
                "is_active": "ACTIVE",
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "menu",
            {
                "item_id": "Item_0002",
                "name": "Fries",
                "category": "Sides",
                "base_price": 200.0,
                "current_price": 200.0,
                "is_active": "ACTIVE",
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "menu",
            {
                "item_id": "Item_0003",
                "name": "Sold Out Cake",
                "category": "Desserts",
                "base_price": 300.0,
                "current_price": 300.0,
                "is_active": "INACTIVE",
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

    def test_successful_order_creation_and_server_pricing(self):
        with patch("agents.categorization.categorize_single_customer", return_value=True):
            res = self.client.post(
                "/place-order",
                headers=self.cust_headers,
                json={
                    "customer_email": "alice@test.com",
                    "cart_items": [
                        {"id": "Item_0001", "name": "Burger",
                            "price": 1.0, "quantity": 2},
                        {"Item_ID": "Item_0002", "Item_Name": "Fries",
                            "Current_Price": 1.0, "quantity": 1},
                    ],
                    "final_total": 3.0,  # Tampered client total
                    "table_number": 4,   # Numeric table_number
                    "payment_method": "ONLINE",
                    "instructions": "No onions",
                },
            )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "success")
        # 2*500 + 1*200 = 1200; 5% tax = 60 -> 1260.0
        self.assertEqual(body["final_total"], 1260.0)

        order = self.db.fetch_one(
            "SELECT * FROM orders WHERE order_id = ?", (body["order_id"],))
        self.assertIsNotNone(order)
        self.assertEqual(order["customer_id"], "Cust_0001")
        self.assertEqual(order["order_price"], 1260.0)
        self.assertEqual(order["payment_method"], "ONLINE")

        items = self.db.fetch_all(
            "SELECT * FROM order_items WHERE order_id = ? ORDER BY order_item_id", (body["order_id"],))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["price"], 500.0)
        self.assertEqual(items[1]["price"], 200.0)

    def test_rollback_when_order_item_insert_fails(self):
        orig_insert = self.db.insert

        def failing_insert(table, data, queue_for_sync=True):
            if table == "order_items":
                raise RuntimeError("Simulated order_items failure")
            return orig_insert(table, data, queue_for_sync=queue_for_sync)

        with patch.object(self.db, "insert", side_effect=failing_insert):
            res = self.client.post(
                "/place-order",
                headers=self.cust_headers,
                json={
                    "customer_email": "alice@test.com",
                    "cart_items": [{"id": "Item_0001", "quantity": 1}],
                    "final_total": 525.0,
                },
            )
        self.assertEqual(res.status_code, 500)
        self.assertEqual(self.db.fetch_all("SELECT * FROM orders"), [])
        self.assertEqual(self.db.fetch_all("SELECT * FROM order_items"), [])

    def test_inactive_and_nonexistent_menu_items_rejected(self):
        r_inactive = self.client.post(
            "/place-order",
            headers=self.cust_headers,
            json={
                "customer_email": "alice@test.com",
                "cart_items": [{"id": "Item_0003", "quantity": 1}],
                "final_total": 315.0,
            },
        )
        self.assertEqual(r_inactive.status_code, 409)

        r_missing = self.client.post(
            "/place-order",
            headers=self.cust_headers,
            json={
                "customer_email": "alice@test.com",
                "cart_items": [{"id": "Item_9999", "quantity": 1}],
                "final_total": 100.0,
            },
        )
        self.assertEqual(r_missing.status_code, 400)
        self.assertEqual(self.db.fetch_all("SELECT * FROM orders"), [])

    def test_order_id_safety_and_skip_existing(self):
        # Pre-seed Ord_0001 directly
        self.db.insert(
            "orders",
            {"order_id": "Ord_0001", "customer_id": "Cust_0001",
                "order_price": 100.0, "status": "CREATED"},
            queue_for_sync=False,
        )
        with patch("agents.categorization.categorize_single_customer", return_value=True):
            r1 = self.client.post(
                "/place-order",
                headers=self.cust_headers,
                json={"customer_email": "alice@test.com",
                      "cart_items": [{"id": "Item_0001", "quantity": 1}]},
            )
            r2 = self.client.post(
                "/place-order",
                headers=self.cust_headers,
                json={"customer_email": "alice@test.com",
                      "cart_items": [{"id": "Item_0002", "quantity": 1}]},
            )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r1.json()["order_id"], "Ord_0002")
        self.assertEqual(r2.json()["order_id"], "Ord_0003")

    def test_repeated_idempotency_key_returns_existing_order(self):
        payload = {
            "customer_email": "alice@test.com",
            "cart_items": [{"id": "Item_0001", "quantity": 1}],
            "idempotency_key": "idem-uuid-12345",
        }
        with patch("agents.categorization.categorize_single_customer", return_value=True):
            r1 = self.client.post(
                "/place-order", headers=self.cust_headers, json=payload)
            r2 = self.client.post(
                "/place-order", headers=self.cust_headers, json=payload)

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r1.json()["order_id"], r2.json()["order_id"])
        self.assertTrue(r2.json().get("deduplicated"))
        self.assertEqual(len(self.db.fetch_all("SELECT * FROM orders")), 1)

    def test_guest_customer_integrity(self):
        res = self.client.post(
            "/place-order",
            json={
                "customer_email": "guest@dineiq.ai",
                "cart_items": [{"id": "Item_0002", "quantity": 2}],
                "table_number": "2",
            },
        )
        self.assertEqual(res.status_code, 200)
        order_id = res.json()["order_id"]
        order = self.db.fetch_one(
            "SELECT * FROM orders WHERE order_id = ?", (order_id,))
        self.assertIsNone(order["customer_id"])
        self.assertEqual(order["order_price"], 420.0)  # 2*200 + 5% (20)
        # No fake customer row created
        self.assertEqual(len(self.db.fetch_all("SELECT * FROM customers")), 1)

    def test_invalid_quantities_and_empty_cart_rejected(self):
        for bad_qty in (0, -3, 101, None):
            r = self.client.post(
                "/place-order",
                headers=self.cust_headers,
                json={
                    "customer_email": "alice@test.com",
                    "cart_items": [{"id": "Item_0001", "quantity": bad_qty}],
                },
            )
            self.assertEqual(r.status_code, 400,
                             f"Expected 400 for quantity={bad_qty}")

        r_empty = self.client.post(
            "/place-order",
            json={"customer_email": "alice@test.com", "cart_items": []},
        )
        self.assertEqual(r_empty.status_code, 400)

    def test_harvest50_coupon_server_side_discount(self):
        with patch("agents.categorization.categorize_single_customer", return_value=True):
            res = self.client.post(
                "/place-order",
                headers=self.cust_headers,
                json={
                    "customer_email": "alice@test.com",
                    "cart_items": [{"id": "Item_0001", "quantity": 1}],
                    "coupon_code": "HARVEST50",
                    "final_total": 1.0,
                },
            )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["final_total"], 475.0)

    def test_combo30_coupon_server_side_discount(self):
        with patch("agents.categorization.categorize_single_customer", return_value=True):
            res = self.client.post(
                "/place-order",
                headers=self.cust_headers,
                json={
                    "customer_email": "alice@test.com",
                    "cart_items": [{"id": "Item_0001", "quantity": 1}],
                    "coupon_code": "COMBO30",
                    "final_total": 1.0,
                },
            )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["final_total"], 375.0)

    def test_invalid_or_ineligible_coupon_rejected(self):
        for coupon_code in ("INVALID", "HARVEST50"):
            res = self.client.post(
                "/place-order",
                headers=self.cust_headers,
                json={
                    "customer_email": "alice@test.com",
                    "cart_items": [{"id": "Item_0002", "quantity": 1}],
                    "coupon_code": coupon_code,
                },
            )
            self.assertEqual(res.status_code, 400)

        self.assertEqual(self.db.fetch_all("SELECT * FROM orders"), [])

    def test_welcome100_rejected_for_returning_customer(self):
        self.db.insert(
            "orders",
            {
                "order_id": "Ord_0001",
                "customer_id": "Cust_0001",
                "order_price": 100.0,
                "status": "COMPLETED",
            },
            queue_for_sync=False,
        )

        res = self.client.post(
            "/place-order",
            headers=self.cust_headers,
            json={
                "customer_email": "alice@test.com",
                "cart_items": [{"id": "Item_0001", "quantity": 1}],
                "coupon_code": "WELCOME100",
            },
        )

        self.assertEqual(res.status_code, 400)


if __name__ == "__main__":
    unittest.main()
