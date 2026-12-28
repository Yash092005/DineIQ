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
    {"id": "ITEM_3", "name": "Coke", "price": 80.0, "category": "Drinks", "isVeg": True},
]


class TestChatbotMultiTurnIssue4(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.temp_db = os.path.join(self.tmp_dir.name, "issue4_test.db")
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
        import main as app_main

        self.chatbot = chatbot_mod
        self.app_main = app_main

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

    def _post_chat(self, payload: dict, action: str, groq_outputs: list):
        extract_out = groq_outputs[0]
        reply_out = groq_outputs[1] if len(groq_outputs) > 1 else groq_outputs[0]

        def _dispatch_groq(prompt: str):
            if "order extraction assistant" in prompt:
                return extract_out
            return reply_out

        async def _call():
            transport = httpx.ASGITransport(app=self.app_main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                with patch("agents.chatbot.classify_intent", return_value={"action": action, "filters": [], "veg_only": False}), \
                     patch("agents.chatbot.fetch_filtered_menu", return_value=SAMPLE_MENU), \
                     patch.object(self.chatbot.groq_client, "call_groq_with_retry", side_effect=_dispatch_groq):
                    return await ac.post("/chatbot/llm-chat", json=payload)

        return asyncio.run(_call())

    def test_initial_order_creation(self):
        res = self._post_chat(
            {"chatHistory": [], "userMessage": "2 margherita pizzas", "clientName": "Guest"},
            action="order",
            groq_outputs=[json.dumps([{"item_id": "ITEM_1", "quantity": 2}]), "Added 2 pizzas to your draft."],
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["order_draft_updated"])
        self.assertTrue(body["requires_confirmation"])
        self.assertEqual(len(body["order_draft"]), 1)
        self.assertEqual(body["order_draft"][0]["item_id"], "ITEM_1")
        self.assertEqual(body["order_draft"][0]["quantity"], 2)

    def test_add_modify_remove_and_explicit_cancel_in_multiturn(self):
        history = [
            {"role": "user", "text": "msg1"},
            {"role": "ai", "text": "msg2"},
            {"role": "user", "text": "msg3"},
            {"role": "ai", "text": "msg4"},
            {"role": "user", "text": "I want 2 margherita pizzas"},
        ]
        current_draft = [
            {"item_id": "ITEM_1", "name": "Margherita Pizza", "quantity": 2, "unit_price": 250.0},
        ]

        captured_prompts = []

        def _capture_and_reply(prompt):
            captured_prompts.append(prompt)
            return json.dumps([
                {"item_id": "ITEM_1", "quantity": 2},
                {"item_id": "ITEM_2", "quantity": 1},
            ])

        with patch.object(self.chatbot.groq_client, "call_groq_with_retry", side_effect=_capture_and_reply):
            draft_added, capped_added, updated_added = self.chatbot.update_order_draft(
                SAMPLE_MENU,
                "also add 1 garlic bread",
                chat_history=[self.chatbot.FrontendChatItem(**h) for h in history],
                current_draft=current_draft,
            )
        self.assertTrue(updated_added)
        self.assertEqual(capped_added, [])
        self.assertEqual({d["item_id"]: d["quantity"] for d in draft_added}, {"ITEM_1": 2, "ITEM_2": 1})
        self.assertIn("ITEM_1", captured_prompts[0])
        self.assertIn("I want 2 margherita pizzas", captured_prompts[0])
        self.assertNotIn("msg1", captured_prompts[0])  # only last 4 messages included

        # Modify quantity
        with patch.object(
            self.chatbot.groq_client,
            "call_groq_with_retry",
            return_value=json.dumps([
                {"item_id": "ITEM_1", "quantity": 3},
                {"item_id": "ITEM_2", "quantity": 1},
            ]),
        ):
            draft_mod, _, updated_mod = self.chatbot.update_order_draft(
                SAMPLE_MENU, "make it 3 pizzas", current_draft=draft_added
            )
        self.assertTrue(updated_mod)
        self.assertEqual({d["item_id"]: d["quantity"] for d in draft_mod}, {"ITEM_1": 3, "ITEM_2": 1})

        # Remove an item
        with patch.object(
            self.chatbot.groq_client,
            "call_groq_with_retry",
            return_value=json.dumps([{"item_id": "ITEM_2", "quantity": 1}]),
        ):
            draft_rem, _, updated_rem = self.chatbot.update_order_draft(
                SAMPLE_MENU, "remove the pizzas", current_draft=draft_mod
            )
        self.assertTrue(updated_rem)
        self.assertEqual({d["item_id"]: d["quantity"] for d in draft_rem}, {"ITEM_2": 1})

        # Explicit cancellation clears draft and sets updated=True
        res_cancel = self._post_chat(
            {
                "chatHistory": [],
                "userMessage": "cancel my order",
                "clientName": "Guest",
                "currentOrderDraft": draft_rem,
            },
            action="order",
            groq_outputs=["[]", "Your order draft has been cancelled."],
        )
        self.assertEqual(res_cancel.status_code, 200)
        body_cancel = res_cancel.json()
        self.assertTrue(body_cancel["order_draft_updated"])
        self.assertFalse(body_cancel["requires_confirmation"])
        self.assertEqual(body_cancel["order_draft"], [])

    def test_malformed_llm_response_preserves_existing_draft(self):
        existing_draft = [
            {"item_id": "ITEM_1", "name": "Margherita Pizza", "quantity": 2, "unit_price": 250.0},
        ]
        for bad_output in ["not json at all", "[{broken", None, json.dumps([{"item_id": "FAKE", "quantity": 1}])]:
            with patch.object(self.chatbot.groq_client, "call_groq_with_retry", return_value=bad_output):
                draft, capped, updated = self.chatbot.update_order_draft(
                    SAMPLE_MENU, "add something", current_draft=existing_draft
                )
            self.assertFalse(updated)
            self.assertEqual(capped, [])
            self.assertEqual(draft, existing_draft)

    def test_general_conversation_does_not_clear_existing_draft(self):
        existing_draft = [
            {"item_id": "ITEM_1", "name": "Margherita Pizza", "quantity": 2, "unit_price": 250.0},
        ]
        res = self._post_chat(
            {
                "chatHistory": [],
                "userMessage": "What are your opening hours?",
                "clientName": "Guest",
                "currentOrderDraft": existing_draft,
            },
            action="general",
            groq_outputs=["We are open 9am to 10pm."],
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertFalse(body["order_draft_updated"])
        self.assertFalse(body["requires_confirmation"])

    def test_ambiguous_empty_output_and_unrelated_cancel_phrases_preserve_draft(self):
        existing_draft = [
            {"item_id": "ITEM_1", "name": "Margherita Pizza", "quantity": 2, "unit_price": 250.0},
        ]
        non_cancel_messages = [
            "hmm what else do you have?",
            "what is your cancellation policy?",
            "can I cancel a reservation tomorrow?",
            "please show clear soup options",
            "remove the onions",
        ]
        for msg in non_cancel_messages:
            res = self._post_chat(
                {
                    "chatHistory": [],
                    "userMessage": msg,
                    "clientName": "Guest",
                    "currentOrderDraft": existing_draft,
                },
                action="order",
                groq_outputs=["[]", "Sure, let me help with that."],
            )
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertFalse(body["order_draft_updated"], f"Should not clear for: {msg}")
            self.assertEqual(body["order_draft"], existing_draft)

        # Direct helper verification preserves exact draft contents
        with patch.object(self.chatbot.groq_client, "call_groq_with_retry", return_value="[]"):
            draft, capped, updated = self.chatbot.update_order_draft(
                SAMPLE_MENU, "hmm what else?", current_draft=existing_draft
            )
        self.assertFalse(updated)
        self.assertEqual(capped, [])
        self.assertEqual(draft, existing_draft)

    def test_explicit_cancellation_phrases_clear_draft(self):
        existing_draft = [
            {"item_id": "ITEM_1", "name": "Margherita Pizza", "quantity": 2, "unit_price": 250.0},
        ]
        for msg in ("cancel my order", "clear my order", "please cancel everything!", "remove all items"):
            with patch.object(self.chatbot.groq_client, "call_groq_with_retry", return_value="[]"):
                draft, capped, updated = self.chatbot.update_order_draft(
                    SAMPLE_MENU, msg, current_draft=existing_draft
                )
            self.assertTrue(updated, f"Should clear for: {msg}")
            self.assertEqual(draft, [])
            self.assertEqual(capped, [])


if __name__ == "__main__":
    unittest.main()
