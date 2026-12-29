import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
import smtplib
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import httpx

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class TestExternalReliabilityPhase8Step3(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.temp_db = os.path.join(self.tmp_dir.name, "ext_rel_test.db")
        self.saved_env = {
            "DB_PATH": os.environ.get("DB_PATH"),
            "JWT_SECRET": os.environ.get("JWT_SECRET"),
            "GMAIL_USER": os.environ.get("GMAIL_USER"),
            "GMAIL_APP_PASSWORD": os.environ.get("GMAIL_APP_PASSWORD"),
            "GEMINI_API_KEY_COMMON": os.environ.get("GEMINI_API_KEY_COMMON"),
            "GEMINI_MODEL": os.environ.get("GEMINI_MODEL"),
            "GROQ_API_KEY": os.environ.get("GROQ_API_KEY"),
            "BREVO_API_KEY": os.environ.get("BREVO_API_KEY"),
            "SENDER_EMAIL": os.environ.get("SENDER_EMAIL"),
            "SENDER_NAME": os.environ.get("SENDER_NAME"),
        }
        os.environ["DB_PATH"] = self.temp_db
        os.environ["JWT_SECRET"] = "test-only-ephemeral-jwt-secret-key-32bytes"

    def tearDown(self):
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp_dir.cleanup()

    def test_brevo_timeout_transient_retry_and_permanent_fail_fast(self):
        from services.email import GmailClient
        from config import SMTP_TIMEOUT_SECONDS
        import requests

        # Missing Brevo credentials fail immediately
        os.environ.pop("BREVO_API_KEY", None)
        os.environ.pop("SENDER_EMAIL", None)

        cli_no_creds = GmailClient()
        with self.assertRaises(ValueError):
            cli_no_creds.send_email("user@test.com", "OTP", "123456")

        # Configure test-only credentials
        os.environ["BREVO_API_KEY"] = "test-brevo-key"
        os.environ["SENDER_EMAIL"] = "sender@test.com"
        os.environ["SENDER_NAME"] = "DineIQ"

        cli = GmailClient()

        # Successful API response
        success_response = MagicMock()
        success_response.status_code = 201
        success_response.content = b'{"messageId":"test-message-id"}'
        success_response.json.return_value = {
            "messageId": "test-message-id"
        }

        with patch("services.email.requests.post", return_value=success_response) as mock_post:
            result = cli.send_email("user@test.com", "OTP", "123456")

            self.assertEqual(result["messageId"], "test-message-id")
            mock_post.assert_called_once()

            kwargs = mock_post.call_args.kwargs
            self.assertEqual(kwargs["timeout"], SMTP_TIMEOUT_SECONDS)
            self.assertEqual(kwargs["headers"]["api-key"], "test-brevo-key")
            self.assertEqual(kwargs["json"]["to"][0]["email"], "user@test.com")

        # Transient timeout retries once and succeeds
        calls = {"n": 0}

        def _transient_then_success(*args, **kwargs):
            self.assertEqual(kwargs["timeout"], SMTP_TIMEOUT_SECONDS)
            calls["n"] += 1

            if calls["n"] == 1:
                raise requests.Timeout("temporary timeout")

            return success_response

        with patch(
            "services.email.requests.post",
            side_effect=_transient_then_success,
        ), patch("services.email.time.sleep") as mock_sleep:
            cli.send_email("user@test.com", "OTP", "123456")

            self.assertEqual(calls["n"], 2)
            mock_sleep.assert_called_once_with(1)

        # Permanent authentication failure must not retry
        auth_response = MagicMock()
        auth_response.status_code = 401
        auth_response.text = "Unauthorized"

        with patch(
            "services.email.requests.post",
            return_value=auth_response,
        ) as mock_post, patch("services.email.time.sleep") as mock_sleep:
            with self.assertRaises(ValueError):
                cli.send_email("user@test.com", "OTP", "123456")

            mock_post.assert_called_once()
            mock_sleep.assert_not_called()

    def test_gemini_lazy_init_concurrency_signature_timeout_and_error_classification(self):
        from services.llm import GeminiClient
        from config import LLM_TIMEOUT_SECONDS

        # Missing credentials fail immediately
        os.environ.pop("GEMINI_API_KEY_COMMON", None)
        os.environ.pop("GEMINI_MODEL", None)
        g_missing = GeminiClient(api_key=None, model_name=None)
        with self.assertRaises(ValueError):
            g_missing.call_gemini("hello")

        # Thread-safe lazy init + request_options passed when supported
        mock_model = MagicMock()
        mock_model.generate_content = lambda prompt, request_options=None: SimpleNamespace(
            text=f"ok:{request_options}"
        )
        fake_genai = MagicMock()
        fake_genai.GenerativeModel.return_value = mock_model

        g_client = GeminiClient(api_key="fake-key", model_name="gemini-test")
        with patch.dict(sys.modules, {"google.generativeai": fake_genai}):
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(
                    pool.map(lambda _: g_client.call_gemini("hi"), range(8)))

        self.assertEqual(fake_genai.configure.call_count, 1)
        self.assertEqual(fake_genai.GenerativeModel.call_count, 1)
        self.assertTrue(
            all(f"'timeout': {LLM_TIMEOUT_SECONDS}" in r for r in results))

        # Signature-aware adapter: 1-arg mock without request_options works cleanly,
        # while genuine internal TypeError is NOT masked as a signature fallback
        g_one_arg = GeminiClient(api_key="k", model_name="m")
        g_one_arg._model = SimpleNamespace(
            generate_content=lambda prompt: SimpleNamespace(text="one-arg"))
        self.assertEqual(g_one_arg.call_gemini("hi"), "one-arg")

        def _broken_with_kw(prompt, request_options=None):
            raise TypeError("genuine model bug")

        g_broken = GeminiClient(api_key="k", model_name="m")
        g_broken._model = SimpleNamespace(generate_content=_broken_with_kw)
        with patch("services.llm.time.sleep") as mock_sleep:
            self.assertIsNone(
                g_broken.call_gemini_with_retry("hi", max_retries=3))
            mock_sleep.assert_not_called()

        # Permanent 401 does not retry/sleep; transient TimeoutError retries
        class _AuthErr(Exception):
            status_code = 401

        g_perm = GeminiClient(api_key="k", model_name="m")
        g_perm._model = MagicMock()
        g_perm._model.generate_content.side_effect = _AuthErr("unauthorized")
        with patch("services.llm.time.sleep") as mock_sleep:
            self.assertIsNone(
                g_perm.call_gemini_with_retry("hi", max_retries=3))
            self.assertEqual(g_perm._model.generate_content.call_count, 1)
            mock_sleep.assert_not_called()

        g_trans = GeminiClient(api_key="k", model_name="m")
        g_trans._model = MagicMock()
        g_trans._model.generate_content.side_effect = [
            TimeoutError("slow"),
            SimpleNamespace(text="recovered"),
        ]
        with patch("services.llm.time.sleep") as mock_sleep:
            self.assertEqual(g_trans.call_gemini_with_retry(
                "hi", max_retries=2, error_sleep=0), "recovered")
            self.assertEqual(g_trans._model.generate_content.call_count, 2)
            mock_sleep.assert_called_once()

    def test_groq_timeout_concurrency_and_error_classification(self):
        from services.llm import GroqClient
        from config import LLM_TIMEOUT_SECONDS

        mock_openai_cls = MagicMock()
        mock_sdk_instance = MagicMock()
        mock_sdk_instance.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content="groq-ok"))]
        )
        mock_openai_cls.return_value = mock_sdk_instance

        groq_cli = GroqClient(api_key="fake-groq-key", model_name="llama-test")
        with patch("services.llm.OpenAI", mock_openai_cls):
            with ThreadPoolExecutor(max_workers=8) as pool:
                res = list(
                    pool.map(lambda _: groq_cli.call_groq_with_retry("hi"), range(8)))

        self.assertEqual(mock_openai_cls.call_count, 1)
        self.assertEqual(
            mock_openai_cls.call_args.kwargs["timeout"], LLM_TIMEOUT_SECONDS)
        self.assertTrue(all(r == "groq-ok" for r in res))

        # Permanent 401 does not sleep or retry
        class _GroqAuthErr(Exception):
            status_code = 401

        mock_sdk_instance.chat.completions.create.reset_mock()
        mock_sdk_instance.chat.completions.create.side_effect = _GroqAuthErr(
            "bad key")
        with patch("services.llm.time.sleep") as mock_sleep:
            self.assertIsNone(
                groq_cli.call_groq_with_retry("hi", max_retries=3))
            self.assertEqual(
                mock_sdk_instance.chat.completions.create.call_count, 1)
            mock_sleep.assert_not_called()

    def test_async_routes_do_not_block_event_loop_and_prevent_duplicate_sync(self):
        import importlib
        for mod in list(sys.modules):
            if mod == "main" or mod.startswith(("routes.", "agents.", "services.")):
                sys.modules.pop(mod, None)

        import main as app_main
        importlib.reload(app_main)
        from services.dependencies import sqlite_db
        from services.security import create_access_token

        sqlite_db.ensure_schema()
        sqlite_db.insert(
            "staff",
            {
                "staff_id": "Staff_0001",
                "name": "Admin",
                "email": "admin@test.com",
                "phone": "9000000001",
                "role": "admin",
                "is_active": 1,
            },
            queue_for_sync=False,
        )
        admin_headers = {
            "Authorization": f"Bearer {create_access_token('Staff_0001', 'admin', 'staff', email='admin@test.com', name='Admin')}"
        }

        async def _verify_non_blocking():
            transport = httpx.ASGITransport(app=app_main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                # 1. Slow chatbot classify_intent does not block /chatbot/health
                def _slow_intent(*args, **kwargs):
                    time.sleep(0.25)
                    return {"action": "general", "filters": [], "veg_only": False}

                with patch("agents.chatbot.classify_intent", side_effect=_slow_intent), \
                        patch("agents.chatbot.groq_client.call_groq_with_retry", return_value="Hi!"):
                    chat_task = asyncio.create_task(
                        ac.post(
                            "/chatbot/llm-chat",
                            json={"chatHistory": [], "userMessage": "hi",
                                  "clientName": "Guest"},
                        )
                    )
                    await asyncio.sleep(0.03)
                    t0 = time.monotonic()
                    health_res = await ac.get("/chatbot/health")
                    health_elapsed = time.monotonic() - t0
                    self.assertEqual(health_res.status_code, 200)
                    self.assertLess(health_elapsed, 0.18)
                    chat_res = await chat_task
                    self.assertEqual(chat_res.status_code, 200)

                # 2. Overlapping /menu/sync-external returns 409 (single-flight protection)
                def _slow_menu_sync():
                    time.sleep(0.25)
                    return {"status": "ok"}

                fake_agent = SimpleNamespace(
                    sync_external_menu=_slow_menu_sync)
                from agents.menu import get_menu_agent
                app_main.app.dependency_overrides[get_menu_agent] = lambda: fake_agent
                try:
                    t1 = asyncio.create_task(
                        ac.post("/menu/sync-external", headers=admin_headers)
                    )
                    await asyncio.sleep(0.03)
                    t2 = await ac.post("/menu/sync-external", headers=admin_headers)
                    self.assertEqual(t2.status_code, 409)
                    r1 = await t1
                    self.assertEqual(r1.status_code, 200)
                finally:
                    app_main.app.dependency_overrides.clear()

        try:
            asyncio.run(_verify_non_blocking())
        finally:
            sqlite_db.close()

    def test_place_order_categorization_offload_does_not_block_event_loop(self):
        import importlib
        for mod in list(sys.modules):
            if mod == "main" or mod.startswith(("routes.", "agents.", "services.")):
                sys.modules.pop(mod, None)

        import main as app_main
        importlib.reload(app_main)
        from routes.order import _ensure_order_columns
        from services.dependencies import sqlite_db
        from services.security import create_access_token

        sqlite_db.ensure_schema()
        _ensure_order_columns()
        sqlite_db.insert(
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
        sqlite_db.insert(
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
        cust_headers = {
            "Authorization": f"Bearer {create_access_token('Cust_0001', 'customer', 'customer', email='alice@test.com', name='Alice')}"
        }

        called = {"value": False}

        def _slow_categorization(customer_id: str):
            called["value"] = True
            time.sleep(0.25)
            return True

        async def _verify_place_order_non_blocking():
            transport = httpx.ASGITransport(app=app_main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                with patch(
                    "agents.categorization.categorize_single_customer",
                    side_effect=_slow_categorization,
                ):
                    order_task = asyncio.create_task(
                        ac.post(
                            "/place-order",
                            headers=cust_headers,
                            json={
                                "customer_email": "alice@test.com",
                                "table_number": 2,
                                "cart_items": [{"id": "ITEM_1", "quantity": 1}],
                            },
                        )
                    )
                    await asyncio.sleep(0.03)
                    t0 = time.monotonic()
                    health_res = await ac.get("/chatbot/health")
                    health_elapsed = time.monotonic() - t0
                    self.assertEqual(health_res.status_code, 200)
                    self.assertLess(health_elapsed, 0.18)

                    order_res = await order_task
                    self.assertEqual(order_res.status_code, 200)
                    body = order_res.json()
                    self.assertEqual(body["status"], "success")
                    self.assertTrue(body["order_id"].startswith("Ord_"))
                    self.assertGreater(body["final_total"], 0)
                    self.assertTrue(called["value"])

        try:
            asyncio.run(_verify_place_order_non_blocking())
        finally:
            sqlite_db.close()


if __name__ == "__main__":
    unittest.main()
