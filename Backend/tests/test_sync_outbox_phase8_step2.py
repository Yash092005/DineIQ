import asyncio
import importlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import pandas as pd

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class MockSheetsClient:
    """In-memory mock Google Sheets client with configurable failure hooks."""

    def __init__(self, initial_sheets: dict[str, pd.DataFrame] | None = None):
        self.sheets: dict[str, pd.DataFrame] = {
            k: v.copy() for k, v in (initial_sheets or {}).items()
        }
        self.append_calls: list[tuple[str, list]] = []
        self.update_calls: list[tuple[str, pd.DataFrame]] = []
        self.append_hook = None
        self.update_hook = None

    def read_sheet(self, sheet_name: str, bypass_cache: bool = False) -> pd.DataFrame:
        if sheet_name in self.sheets:
            return self.sheets[sheet_name].copy()
        return pd.DataFrame()

    def append_row(self, sheet_name: str, row: list):
        self.append_calls.append((sheet_name, list(row)))
        if self.append_hook:
            self.append_hook(sheet_name, row, self)
        df = self.sheets.get(sheet_name)
        if df is not None and len(df.columns) == len(row):
            self.sheets[sheet_name] = pd.concat(
                [df, pd.DataFrame([row], columns=df.columns)], ignore_index=True
            )

    def update_sheet(self, sheet_name: str, df_new: pd.DataFrame):
        self.update_calls.append((sheet_name, df_new.copy()))
        if self.update_hook:
            self.update_hook(sheet_name, df_new, self)
        self.sheets[sheet_name] = df_new.copy()

    def invalidate_cache(self, sheet_name: str = None):
        pass


class TestSyncOutboxPhase8Step2(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.temp_db = os.path.join(self.tmp_dir.name, "outbox_test.db")
        self.saved_env = {
            "DB_PATH": os.environ.get("DB_PATH"),
            "GOOGLE_SHEETS_SYNC": os.environ.get("GOOGLE_SHEETS_SYNC"),
        }
        os.environ["DB_PATH"] = self.temp_db
        os.environ["GOOGLE_SHEETS_SYNC"] = "true"
        self._reload_sync_stack()

    def _reload_sync_stack(self):
        for mod in list(sys.modules):
            if mod in (
                "config",
                "services.sqlite",
                "services.dependencies",
                "services.DineIQ_Database_Sync",
            ):
                sys.modules.pop(mod, None)
        import services.dependencies as deps_mod
        import services.DineIQ_Database_Sync as sync_mod

        self.db = deps_mod.sqlite_db
        self.db.ensure_schema()
        self.db.ensure_sync_outbox()
        self.sync_mod = sync_mod

    def tearDown(self):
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

    def test_atomic_enqueue_rollback_and_restart_recovery(self):
        # Rolled-back write must NOT leave a sync_outbox row
        with self.assertRaises(RuntimeError):
            with self.db.transaction():
                self.db.insert("menu", {"item_id": "M_RB", "name": "Rollback Item", "is_active": "ACTIVE"})
                raise RuntimeError("abort tx")

        self.assertEqual(self.db.fetch_all("SELECT * FROM sync_outbox"), [])

        # Committed write persists in sync_outbox across DB close/reopen (simulated restart)
        self.db.insert("menu", {"item_id": "M_1", "name": "Paneer Tikka", "is_active": "ACTIVE"})
        self.db.close()

        self._reload_sync_stack()
        pending = self.db.fetch_all("SELECT * FROM sync_outbox WHERE status = 'PENDING'")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["record_id"], "M_1")

        mock_cli = MockSheetsClient(
            {"Menu": pd.DataFrame(columns=list(self.sync_mod.SHEET_COLUMN_MAPPING["Menu"].keys()))}
        )
        res = asyncio.run(self.sync_mod.sync_outbox_cycle(worker_id="w1", client=mock_cli))
        self.assertEqual(res["done"], 1)
        self.assertEqual(len(mock_cli.append_calls), 1)
        done = self.db.fetch_all("SELECT * FROM sync_outbox WHERE status = 'DONE'")
        self.assertEqual(len(done), 1)

    def test_multi_worker_per_sheet_claim_lease_recovery_and_heartbeat(self):
        self.db.insert("menu", {"item_id": "M_1", "name": "Dish 1", "is_active": "ACTIVE"})
        self.db.insert("orders", {"order_id": "Ord_0001", "status": "CREATED", "order_price": 100.0})

        claimed_w1 = self.sync_mod.claim_outbox_batch("worker-1", limit=1, lease_seconds=60)
        self.assertEqual(len(claimed_w1), 1)
        self.assertEqual(claimed_w1[0]["sheet_name"], "Menu")

        # Worker 2 cannot claim Menu while worker-1 lease is active, but CAN claim Orders
        self.db.insert("menu", {"item_id": "M_2", "name": "Dish 2", "is_active": "ACTIVE"})
        claimed_w2 = self.sync_mod.claim_outbox_batch("worker-2", limit=10, lease_seconds=60)
        self.assertEqual([r["sheet_name"] for r in claimed_w2], ["Orders"])

        # Simulate worker-1 crash by expiring its lease
        past = int(time.time()) - 10
        self.db.execute(
            "UPDATE sync_outbox SET lease_expires_at = ? WHERE outbox_id = ?",
            (past, claimed_w1[0]["outbox_id"]),
        )
        reclaimed = self.sync_mod.claim_outbox_batch("worker-2", limit=10, lease_seconds=60)
        self.assertEqual(len(reclaimed), 2)
        self.assertTrue(all(r["worker_id"] == "worker-2" for r in reclaimed))

        # Verify lease heartbeat renews lease_expires_at during slow operation
        oid = reclaimed[0]["outbox_id"]
        initial_exp = self.db.fetch_one(
            "SELECT lease_expires_at FROM sync_outbox WHERE outbox_id = ?", (oid,)
        )["lease_expires_at"]

        async def _slow_op():
            await asyncio.sleep(0.15)
            return "ok"

        with patch("services.DineIQ_Database_Sync.time.time", return_value=initial_exp + 50):
            asyncio.run(
                self.sync_mod._run_with_lease_heartbeat(
                    _slow_op(), [oid], "worker-2", lease_seconds=120, renewal_interval=0.05
                )
            )
        renewed_exp = self.db.fetch_one(
            "SELECT lease_expires_at FROM sync_outbox WHERE outbox_id = ?", (oid,)
        )["lease_expires_at"]
        self.assertGreater(renewed_exp, initial_exp)

    def test_ambiguous_insert_timeout_reconciles_without_duplicate_append(self):
        self.db.insert("menu", {"item_id": "M_DUP", "name": "Pizza", "is_active": "ACTIVE"})
        menu_cols = list(self.sync_mod.SHEET_COLUMN_MAPPING["Menu"].keys())
        mock_cli = MockSheetsClient({"Menu": pd.DataFrame(columns=menu_cols)})

        # Simulate: Google accepted the row, then client timed out reading the response
        def _timeout_after_write(sheet_name, row, cli):
            df = cli.sheets[sheet_name]
            cli.sheets[sheet_name] = pd.concat(
                [df, pd.DataFrame([row], columns=df.columns)], ignore_index=True
            )
            raise TimeoutError("Simulated read timeout after Google accepted append")

        mock_cli.append_hook = _timeout_after_write
        res1 = asyncio.run(self.sync_mod.sync_outbox_cycle(worker_id="w1", client=mock_cli))
        self.assertEqual(res1["failed"], 1)
        self.assertEqual(len(mock_cli.append_calls), 1)

        # Make retry due immediately and clear failure hook
        mock_cli.append_hook = None
        self.db.execute("UPDATE sync_outbox SET next_retry_at = 0")

        res2 = asyncio.run(self.sync_mod.sync_outbox_cycle(worker_id="w1", client=mock_cli))
        self.assertEqual(res2["done"], 1)
        # Reconciled via uncached read: append_row was NOT called a second time
        self.assertEqual(len(mock_cli.append_calls), 1)
        self.assertEqual(len(mock_cli.sheets["Menu"]), 1)

    def test_customer_activities_retry_reconciles_via_snapshot_refresh(self):
        self.db.insert(
            "customers",
            {"customer_id": "Cust_0001", "name": "Alice", "email": "alice@test.com", "phone": "9000000001"},
        )
        self.db.insert(
            "customer_activities",
            {"customer_id": "Cust_0001", "activities": "Ordered Pizza", "created_at": "2026-12-10"},
        )

        cust_cols = list(self.sync_mod.SHEET_COLUMN_MAPPING["Customer_Auth"].keys())
        act_cols = list(self.sync_mod.SHEET_COLUMN_MAPPING["Customer_Activities"].keys())
        mock_cli = MockSheetsClient(
            {
                "Customer_Auth": pd.DataFrame(columns=cust_cols),
                "Customer_Activities": pd.DataFrame(columns=act_cols),
            }
        )

        # Fail once during Customer_Activities append_row (marking ambiguous_outcome=1)
        def _fail_activity(sheet_name, row, cli):
            if sheet_name == "Customer_Activities":
                raise TimeoutError("Simulated ambiguous activity timeout")

        mock_cli.append_hook = _fail_activity
        asyncio.run(self.sync_mod.sync_outbox_cycle(worker_id="w1", client=mock_cli))

        mock_cli.append_hook = None
        self.db.execute("UPDATE sync_outbox SET next_retry_at = 0")
        res2 = asyncio.run(self.sync_mod.sync_outbox_cycle(worker_id="w1", client=mock_cli))
        self.assertEqual(res2["done"], 1)
        # Reconciled via update_sheet snapshot refresh (no duplicate append)
        self.assertTrue(any(s == "Customer_Activities" for s, _ in mock_cli.update_calls))
        self.assertEqual(len(mock_cli.sheets["Customer_Activities"]), 1)

    def test_customer_auth_single_enriched_row_and_update_delete_snapshot(self):
        # Signup writes both customers + customer_auth in one transaction
        with self.db.transaction():
            self.db.insert(
                "customers",
                {"customer_id": "Cust_0001", "name": "Alice", "email": "alice@test.com", "phone": "9000000001"},
            )
            self.db.insert(
                "customer_auth",
                {"customer_id": "Cust_0001", "otp_hash": "hash123", "otp_expires_at": "999999"},
            )

        cust_cols = list(self.sync_mod.SHEET_COLUMN_MAPPING["Customer_Auth"].keys())
        menu_cols = list(self.sync_mod.SHEET_COLUMN_MAPPING["Menu"].keys())
        mock_cli = MockSheetsClient(
            {
                "Customer_Auth": pd.DataFrame(columns=cust_cols),
                "Menu": pd.DataFrame(columns=menu_cols),
            }
        )
        res = asyncio.run(self.sync_mod.sync_outbox_cycle(worker_id="w1", client=mock_cli))
        self.assertEqual(res["done"], 2)
        df_cust = mock_cli.sheets["Customer_Auth"]
        self.assertEqual(len(df_cust), 1)
        self.assertEqual(df_cust.iloc[0]["Customer_ID"], "Cust_0001")
        self.assertEqual(df_cust.iloc[0]["OTP_Hash"], "hash123")
        self.assertEqual(df_cust.iloc[0]["OTP_Expires_At"], "999999")

        # Snapshot consistency + DELETE sync: commit a new menu item while update_sheet runs
        self.db.insert("menu", {"item_id": "M_A", "name": "Item A", "is_active": "ACTIVE"})
        self.db.insert("menu", {"item_id": "M_B", "name": "Item B", "is_active": "ACTIVE"})
        asyncio.run(self.sync_mod.sync_outbox_cycle(worker_id="w1", client=mock_cli))

        self.db.delete("menu", {"item_id": "M_A"})

        def _concurrent_insert_during_sheet_io(sheet_name, df_new, cli):
            if sheet_name == "Menu":
                self.db.insert("menu", {"item_id": "M_C", "name": "Item C", "is_active": "ACTIVE"})

        mock_cli.update_hook = _concurrent_insert_during_sheet_io
        asyncio.run(self.sync_mod.sync_outbox_cycle(worker_id="w1", client=mock_cli))
        mock_cli.update_hook = None

        # M_A was deleted from Menu; M_C was committed after snapshot so M_C stays PENDING
        self.assertEqual(mock_cli.sheets["Menu"]["Item_ID"].tolist(), ["M_B"])
        pending_c = self.db.fetch_all(
            "SELECT * FROM sync_outbox WHERE status = 'PENDING' AND record_id = 'M_C'"
        )
        self.assertEqual(len(pending_c), 1)

        asyncio.run(self.sync_mod.sync_outbox_cycle(worker_id="w1", client=mock_cli))
        self.assertEqual(mock_cli.sheets["Menu"]["Item_ID"].tolist(), ["M_B", "M_C"])

    def test_dead_letter_failed_retention_and_explicit_recovery(self):
        self.db.insert("menu", {"item_id": "M_FAIL", "name": "Fail Dish", "is_active": "ACTIVE"})
        menu_cols = list(self.sync_mod.SHEET_COLUMN_MAPPING["Menu"].keys())
        mock_cli = MockSheetsClient({"Menu": pd.DataFrame(columns=menu_cols)})

        def _always_fail(sheet_name, row, cli):
            raise RuntimeError("503 Service Unavailable")

        mock_cli.append_hook = _always_fail
        for _ in range(2):
            self.db.execute("UPDATE sync_outbox SET next_retry_at = 0")
            asyncio.run(
                self.sync_mod.sync_outbox_cycle(worker_id="w1", client=mock_cli, max_retries=2)
            )

        failed_rows = self.db.fetch_all("SELECT * FROM sync_outbox WHERE status = 'FAILED'")
        self.assertEqual(len(failed_rows), 1)
        self.assertEqual(failed_rows[0]["attempts"], 2)
        self.assertIn("503 Service Unavailable", failed_rows[0]["last_error"])

        # Explicit recovery requeues FAILED -> PENDING and completes
        mock_cli.append_hook = None
        requeued = self.sync_mod.requeue_failed_outbox([failed_rows[0]["outbox_id"]])
        self.assertEqual(requeued, 1)
        res = asyncio.run(self.sync_mod.sync_outbox_cycle(worker_id="w1", client=mock_cli))
        self.assertEqual(res["done"], 1)
        self.assertEqual(len(self.db.fetch_all("SELECT * FROM sync_outbox WHERE status = 'DONE'")), 1)

    def test_google_sheets_sync_false_enqueues_nothing(self):
        self.db.close()
        os.environ["GOOGLE_SHEETS_SYNC"] = "false"
        self._reload_sync_stack()

        self.db.insert("menu", {"item_id": "M_OFF", "name": "Off Dish", "is_active": "ACTIVE"})
        self.db.update("menu", {"name": "Off Dish 2"}, {"item_id": "M_OFF"})
        self.db.delete("menu", {"item_id": "M_OFF"})
        self.assertEqual(self.db.fetch_all("SELECT * FROM sync_outbox"), [])

    def test_cross_sheet_head_of_line_no_blocking(self):
        # 3 older Menu events followed by 1 Orders event
        self.db.insert("menu", {"item_id": "M_1", "name": "D1", "is_active": "ACTIVE"})
        self.db.insert("menu", {"item_id": "M_2", "name": "D2", "is_active": "ACTIVE"})
        self.db.insert("menu", {"item_id": "M_3", "name": "D3", "is_active": "ACTIVE"})
        self.db.insert("orders", {"order_id": "Ord_0001", "status": "CREATED", "order_price": 50.0})

        # Worker 1 claims 1 Menu row, locking sheet Menu
        c1 = self.sync_mod.claim_outbox_batch("worker-1", limit=1, lease_seconds=60)
        self.assertEqual(len(c1), 1)
        self.assertEqual(c1[0]["sheet_name"], "Menu")

        # Worker 2 with limit=1 must skip locked Menu rows (M_2, M_3) and claim Orders
        c2 = self.sync_mod.claim_outbox_batch("worker-2", limit=1, lease_seconds=60)
        self.assertEqual(len(c2), 1)
        self.assertEqual(c2[0]["sheet_name"], "Orders")
        self.assertEqual(c2[0]["record_id"], "Ord_0001")

    def test_shutdown_cancellation_releases_only_own_leases_and_worker_fencing(self):
        self.db.insert("menu", {"item_id": "M_1", "name": "D1", "is_active": "ACTIVE"})
        self.db.insert("orders", {"order_id": "Ord_0001", "status": "CREATED", "order_price": 50.0})

        c1 = self.sync_mod.claim_outbox_batch("worker-1", limit=1, lease_seconds=60)
        c2 = self.sync_mod.claim_outbox_batch("worker-2", limit=1, lease_seconds=60)
        oid_w1 = c1[0]["outbox_id"]
        oid_w2 = c2[0]["outbox_id"]

        async def _cancel_during_op():
            async def _hang():
                await asyncio.sleep(5)

            task = asyncio.create_task(
                self.sync_mod._run_with_lease_heartbeat(
                    _hang(), [oid_w1], "worker-1", lease_seconds=60, renewal_interval=0.05
                )
            )
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(_cancel_during_op())

        row_w1 = self.db.fetch_one("SELECT * FROM sync_outbox WHERE outbox_id = ?", (oid_w1,))
        row_w2 = self.db.fetch_one("SELECT * FROM sync_outbox WHERE outbox_id = ?", (oid_w2,))
        self.assertEqual(row_w1["status"], "PENDING")
        self.assertEqual(row_w1["worker_id"], "")
        self.assertEqual(row_w2["status"], "PROCESSING")
        self.assertEqual(row_w2["worker_id"], "worker-2")

        # Worker fencing: stale worker-1 failure cannot overwrite worker-2's active claim
        self.sync_mod._mark_outbox_retry_or_failed(
            [oid_w2], "worker-1", "stale error from expired worker", max_retries=2
        )
        row_w2_after = self.db.fetch_one("SELECT * FROM sync_outbox WHERE outbox_id = ?", (oid_w2,))
        self.assertEqual(row_w2_after["status"], "PROCESSING")
        self.assertEqual(row_w2_after["worker_id"], "worker-2")
        self.assertEqual(row_w2_after["attempts"], 0)


if __name__ == "__main__":
    unittest.main()
