import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import pandas as pd
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class TestConsistencyPhase5(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.temp_db = os.path.join(self.tmp_dir.name, "phase5_test.db")
        self.saved_env = {
            "DB_PATH": os.environ.get("DB_PATH"),
            "JWT_SECRET": os.environ.get("JWT_SECRET"),
        }
        os.environ["DB_PATH"] = self.temp_db
        os.environ["JWT_SECRET"] = "test-only-phase5-jwt-secret-32bytes"

        for mod in list(sys.modules):
            if mod == "main" or mod.startswith(("routes.", "agents.", "services.")):
                sys.modules.pop(mod, None)

        import main as app_main
        importlib.reload(app_main)
        self.client_cm = TestClient(app_main.app)
        self.client = self.client_cm.__enter__()

        from services.dependencies import sqlite_db
        from services.security import create_access_token
        self.db = sqlite_db
        self.create_token = create_access_token

        # Seed mixed-case customer, staff, and menu items
        self.db.insert(
            "customers",
            {
                "customer_id": "Cust_0001",
                "name": "Alice",
                "email": "Alice@Test.com",
                "phone": "9123456789",
                "table_number": 1,
                "last_login": "10/12/2026 10:00:00",
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "staff",
            {
                "staff_id": "Staff_0001",
                "name": "Manager",
                "email": "mgr@test.com",
                "phone": "9000000001",
                "role": "manager",
                "is_active": 1,
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "menu",
            {
                "item_id": "Item_0001",
                "name": "Paneer Tikka",
                "category": "STARTERS FROM THE LAND",
                "base_price": 250.0,
                "current_price": 250.0,
                "is_active": "ACTIVE",
            },
            queue_for_sync=False,
        )
        self.db.insert(
            "menu",
            {
                "item_id": "Item_0002",
                "name": "Inactive Dish",
                "category": "SIDES",
                "base_price": 100.0,
                "current_price": 100.0,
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

    def _mgr_headers(self):
        tok = self.create_token("Staff_0001", "manager", "staff", name="Manager")
        return {"Authorization": f"Bearer {tok}"}

    def _cust_headers(self):
        tok = self.create_token("Cust_0001", "customer", "customer", email="Alice@Test.com", name="Alice")
        return {"Authorization": f"Bearer {tok}"}

    def test_item_addons_respects_skip_pitch_in_body_and_veg_fallback(self):
        with patch("agents.recommendation.recommendation_agent._generate_ai_pitch") as mock_pitch:
            res = self.client.post(
                "/item-addons",
                json={"customer_email": "Alice@Test.com", "item_id": "Item_0001", "skip_pitch": True},
            )
        self.assertEqual(res.status_code, 200)
        mock_pitch.assert_not_called()

        # Veg fallback with no Is_Veg column should not raise KeyError
        from agents.recommendation import recommendation_agent
        from services.dependencies import sheets
        menu_df = sheets.read_sheet("Menu")
        recs = recommendation_agent._get_popular_fallback(menu_df, "Vegetarian")
        self.assertIsInstance(recs, list)

    def test_smart_menu_does_not_return_inactive_items_when_all_inactive(self):
        self.db.update("menu", {"is_active": "INACTIVE"}, {"item_id": "Item_0001"}, queue_for_sync=False)
        res = self.client.post("/menu", json={"customer_email": "Alice@Test.com"})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["total_items"], 0)
        self.assertEqual(body["menu_sections"], {})

    def test_call_waiter_validation_and_active_order_excludes_served(self):
        self.assertEqual(self.client.post("/call-waiter", json={"customer_name": "Guest"}).status_code, 422)
        self.assertEqual(self.client.post("/call-waiter", json={"table_number": 5}).status_code, 200)

        self.db.insert(
            "orders",
            {"order_id": "Ord_0001", "customer_id": "Cust_0001", "order_price": 250.0, "status": "SERVED", "table_number": "5"},
            queue_for_sync=False,
        )
        res = self.client.get("/active-order/5", headers=self._cust_headers())
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.json()["order"])

    def test_kitchen_empty_items_and_atomic_status_update(self):
        from routes.kitchen import _compute_order_kitchen_status
        self.assertEqual(_compute_order_kitchen_status([]), "PENDING")

        self.db.insert(
            "orders",
            {"order_id": "Ord_0002", "customer_id": "Cust_0001", "order_price": 250.0, "status": "CREATED", "table_number": "2"},
            queue_for_sync=False,
        )
        self.db.insert(
            "order_items",
            {"order_item_id": "Ord_0002_Item_0001", "order_id": "Ord_0002", "item_id": "Item_0001", "quantity": 1, "price": 250.0, "status": "PENDING"},
            queue_for_sync=False,
        )
        res = self.client.patch(
            "/kitchen/item-status",
            headers=self._mgr_headers(),
            json={"order_item_id": "Ord_0002_Item_0001", "status": "READY"},
        )
        self.assertEqual(res.status_code, 200)
        order = self.db.fetch_one("SELECT status FROM orders WHERE order_id = 'Ord_0002'")
        self.assertEqual(order["status"], "READY")

    def test_customer_mixed_case_email_table_update_and_guest_activity_log(self):
        with patch("routes.auth.GmailClient.send_otp_email", return_value=None):
            res = self.client.post(
                "/auth/check-user",
                json={"method": "email", "value": "alice@test.com", "table_number": 9},
            )
        self.assertEqual(res.status_code, 200)
        cust = self.db.fetch_one("SELECT table_number FROM customers WHERE customer_id = 'Cust_0001'")
        self.assertEqual(cust["table_number"], 9)

        # verify-otp rejects empty payload with 400
        self.assertEqual(self.client.post("/auth/verify-otp", json={"email": "", "otp": ""}).status_code, 400)

        # Guest activity log succeeds under PRAGMA foreign_keys=ON
        log_res = self.client.post(
            "/activity/log",
            json={"customer_email": "anonymous", "activity": "VIEW_MENU", "details": "Home"},
        )
        self.assertEqual(log_res.status_code, 200)
        self.assertEqual(log_res.json()["status"], "success")

    def test_repeat_preferences_save_and_combo_dietary_lookup(self):
        r1 = self.client.post(
            "/save-preferences",
            headers=self._cust_headers(),
            json={"email": "alice@test.com", "preferences": {"1": "Vegetarian", "2": "Green Soup"}},
        )
        r2 = self.client.post(
            "/save-preferences",
            headers=self._cust_headers(),
            json={"email": "alice@test.com", "preferences": {"1": "Vegan", "2": "Green Soup"}},
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["status"], "success")

        pref = self.db.fetch_one("SELECT dietary_type FROM customer_preferences WHERE customer_id = 'Cust_0001'")
        self.assertEqual(pref["dietary_type"], "Vegan")

    def test_reviews_preserve_other_rows_and_return_404_not_500(self):
        r1 = self.client.post(
            "/reviews/submit",
            headers=self._cust_headers(),
            json={
                "Customer_Email": "alice@test.com",
                "Food_Quality": 5, "Service": 5, "Cleanliness": 5, "Value_For_Money": 5, "Overall_Experience": 5,
                "Additional_Comments": "Great!", "Review_Type": "Appreciation",
            },
        )
        r2 = self.client.post(
            "/reviews/submit",
            headers=self._mgr_headers(),
            json={
                "Customer_Email": "guest_rev@test.com",
                "Food_Quality": 4, "Service": 4, "Cleanliness": 4, "Value_For_Money": 4, "Overall_Experience": 4,
                "Additional_Comments": "Nice", "Review_Type": "Suggestion",
            },
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        rev1_id = r1.json()["review_id"]
        rev2_id = r2.json()["review_id"]

        # Update rev1 only; rev2 must remain untouched
        upd = self.client.patch(
            f"/reviews/update/{rev1_id}",
            headers=self._mgr_headers(),
            json={"Status": "Resolved", "Internal_Comments": "Handled"},
        )
        self.assertEqual(upd.status_code, 200)
        rev2 = self.db.fetch_one("SELECT status, comments FROM reviews WHERE review_id = ?", (rev2_id,))
        self.assertEqual(rev2["status"], "New")
        self.assertEqual(rev2["comments"], "Nice")

        # Non-existent review returns 404 (not 500)
        missing = self.client.patch(
            "/reviews/update/Rev_9999",
            headers=self._mgr_headers(),
            json={"Status": "Resolved"},
        )
        self.assertEqual(missing.status_code, 404)

        # Case-insensitive latest review lookup
        latest = self.client.get("/reviews/customer/ALICE@TEST.COM", headers=self._cust_headers())
        self.assertEqual(latest.status_code, 200)
        self.assertEqual(latest.json()["Review_ID"], rev1_id)

    def test_campaign_validation_and_clean_nan(self):
        # endDateTime before startDateTime -> 400
        bad_dates = self.client.post(
            "/campaigns/add",
            headers=self._mgr_headers(),
            json={
                "campaignText": "Promo",
                "targetClientCategory": "All",
                "startDateTime": "2026-12-10 12:00",
                "endDateTime": "2026-12-10 10:00",
                "campaignMessageCount": 1,
                "messageTemplate1": "Hi",
                "messageSendTiming1": "11:00",
            },
        )
        self.assertEqual(bad_dates.status_code, 400)

        # Missing template/timing for declared count -> 400
        bad_count = self.client.post(
            "/campaigns/add",
            headers=self._mgr_headers(),
            json={
                "campaignText": "Promo",
                "targetClientCategory": "All",
                "startDateTime": "2026-12-10 10:00",
                "endDateTime": "2026-12-11 10:00",
                "campaignMessageCount": 2,
                "messageTemplate1": "Hi",
                "messageSendTiming1": "11:00",
            },
        )
        self.assertEqual(bad_count.status_code, 400)

        from services.clean_nan import clean_nan
        cleaned = clean_nan({"a": pd.NA, "b": float("nan"), "c": 42})
        self.assertEqual(cleaned, {"a": None, "b": None, "c": 42})

    def test_empty_orders_categorization_and_empty_menu_complete(self):
        # Empty orders/order_items/chats should not fail categorize_single_customer
        self.assertEqual(self.db.fetch_all("SELECT * FROM orders"), [])
        from agents.categorization import categorize_single_customer
        self.assertTrue(categorize_single_customer("Cust_0001"))
        insight = self.db.fetch_one("SELECT * FROM customer_insights WHERE customer_id = 'Cust_0001'")
        self.assertIsNotNone(insight)

        # Empty menu table should return 200 [] from GET /menu/complete
        self.db.execute("DELETE FROM menu")
        res = self.client.get("/menu/complete")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), [])


if __name__ == "__main__":
    unittest.main()

