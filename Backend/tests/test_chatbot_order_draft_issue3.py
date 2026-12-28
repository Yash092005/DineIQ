import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import httpx

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


SAMPLE_MENU = [
    {"id": "ITEM_1", "name": "Margherita Pizza", "price": 250.0, "category": "Pizza", "isVeg": True},
    {"id": "ITEM_2", "name": "Garlic Bread", "price": 120.0, "category": "Sides", "isVeg": True},
]


class TestChatbotOrderDraftIssue3(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.temp_db = os.path.join(self.tmp_dir.name, "issue3_test.db")
        self.saved_env = {
            "DB_PATH": os.environ.get("DB_PATH"),
            "JWT_SECRET": os.environ.get("JWT_SECRET"),
        }
        os.environ["DB_PATH"] = self.temp_db
        os.environ["JWT_SECRET"] = "test-only-ephemeral-jwt-secret-32bytes"

        for mod in list(sys.modules):
            if mod == "main" or mod.startswith(("routes.", "agents.", "services.")):
                sys.modules.pop(mod, None)

        import agents.chatbot as chatbot_mod
        self.chatbot = chatbot_mod

    def tearDown(self):
        from services.dependencies import sqlite_db
        try:
            sqlite_db.close()
        except Exception:
            pass
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp_dir.cleanup()

    def test_duplicate_quantities_capped_at_max_and_warning_reported(self):
        llm_json = json.dumps([
            {"item_id": "ITEM_1", "quantity": 80},
            {"item_id": "ITEM_1", "quantity": 80},
        ])
        with patch.object(self.chatbot.groq_client, "call_groq_with_retry", return_value=llm_json):
            draft, capped = self.chatbot.generate_order_draft_with_warnings(
                SAMPLE_MENU, "80 margherita and 80 margherita"
            )

        self.assertEqual(len(draft), 1)
        self.assertEqual(draft[0]["quantity"], self.chatbot.MAX_ITEM_QUANTITY)
        self.assertEqual(draft[0]["unit_price"], 250.0)
        self.assertEqual(len(capped), 1)
        self.assertEqual(capped[0]["requested"], 160)
        self.assertEqual(capped[0]["capped_to"], 100)

    def test_normal_duplicate_merging_without_warning(self):
        llm_json = json.dumps([
            {"item_id": "ITEM_1", "quantity": 2},
            {"item_id": "ITEM_1", "quantity": 3},
        ])
        with patch.object(self.chatbot.groq_client, "call_groq_with_retry", return_value=llm_json):
            draft, capped = self.chatbot.generate_order_draft_with_warnings(
                SAMPLE_MENU, "2 margherita and 3 more margherita"
            )

        self.assertEqual(len(draft), 1)
        self.assertEqual(draft[0]["quantity"], 5)
        self.assertEqual(capped, [])

    def test_invalid_quantities_rejected(self):
        llm_json = json.dumps([
            {"item_id": "ITEM_1", "quantity": 0},
            {"item_id": "ITEM_1", "quantity": -1},
            {"item_id": "ITEM_1", "quantity": True},
            {"item_id": "ITEM_1", "quantity": "two"},
            {"item_id": "ITEM_1", "quantity": 101},
            {"item_id": "UNKNOWN", "quantity": 2},
            {"item_id": "ITEM_2", "quantity": 2},
        ])
        with patch.object(self.chatbot.groq_client, "call_groq_with_retry", return_value=llm_json):
            draft = self.chatbot.generate_order_draft(SAMPLE_MENU, "mixed invalid order")

        self.assertEqual(len(draft), 1)
        self.assertEqual(draft[0]["item_id"], "ITEM_2")
        self.assertEqual(draft[0]["quantity"], 2)

    def test_llm_chat_informs_customer_when_quantity_capped(self):
        import main as app_main

        llm_json = json.dumps([
            {"item_id": "ITEM_1", "quantity": 80},
            {"item_id": "ITEM_1", "quantity": 80},
        ])

        async def _call():
            transport = httpx.ASGITransport(app=app_main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                with patch("agents.chatbot.classify_intent", return_value={"action": "order", "filters": [], "veg_only": False}), \
                     patch("agents.chatbot.fetch_filtered_menu", return_value=SAMPLE_MENU), \
                     patch.object(self.chatbot.groq_client, "call_groq_with_retry", side_effect=[llm_json, "Here is your order summary."]):
                    return await ac.post(
                        "/chatbot/llm-chat",
                        json={"chatHistory": [], "userMessage": "160 margherita", "clientName": "Guest"},
                    )

        res = asyncio.run(_call())
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["order_draft"][0]["quantity"], 100)
        self.assertIn("capped at the maximum of 100", body["response"])
        self.assertIn("160", body["response"])


if __name__ == "__main__":
    unittest.main()
