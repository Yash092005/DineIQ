import asyncio
import json
import os
import time
import uuid
import pandas as pd
from services.dependencies import sqlite_db
from services.sheets import SheetsClient
from config import GOOGLE_SHEETS_SYNC

LEASE_SECONDS = 120
LEASE_RENEWAL_INTERVAL = 30
DEFAULT_MAX_RETRIES = 5

# ---------------------------------------------------------
# Configuration & Constants
# ---------------------------------------------------------
sheets = None

def get_sheets_client() -> SheetsClient:
    """Lazy-initialize SheetsClient only when Google Sheets sync is active."""
    global sheets
    if sheets is None:
        sheets = SheetsClient(spreadsheet_id=os.getenv("SPREADSHEET_ID"))
    return sheets

TABLE_TO_SHEET = {
    "customers": "Customer_Auth",
    "customer_auth": "Customer_Auth",
    "menu": "Menu",
    "orders": "Orders",
    "order_items": "Order_Items",
    "customer_preferences": "Customer_Preferences",
    "customer_activities": "Customer_Activities",
    "customer_insights": "Customer_Insights",
    "reviews": "Customer_Reviews",
    "chats": "Chats",
    "campaigns": "Campaigns"
}

SHEET_TO_OWNER_TABLE = {
    "Customer_Auth": "customers",
    "Menu": "menu",
    "Orders": "orders",
    "Order_Items": "order_items",
    "Customer_Preferences": "customer_preferences",
    "Customer_Activities": "customer_activities",
    "Customer_Insights": "customer_insights",
    "Customer_Reviews": "reviews",
    "Chats": "chats",
    "Campaigns": "campaigns",
}

SHEET_PK_COLUMN = {
    "Menu": "Item_ID",
    "Customer_Auth": "Customer_ID",
    "Customer_Preferences": "Customer_ID",
    "Customer_Insights": "Customer_ID",
    "Customer_Reviews": "Review_ID",
    "Orders": "Order_ID",
    "Order_Items": "Order_Item_ID",
    "Chats": "Chat_ID",
    "Campaigns": "Campaign_ID",
    "Customer_Activities": "Activity_ID",
}

# Explicit mapping from Google Sheet Header (provided by USER) to SQLite columns
# Format: { "Sheet_Name": { "Sheet_Header": "SQLite_Column" } }
SHEET_COLUMN_MAPPING = {
    "Menu": {
        "Item_ID": "item_id", "Item_Name": "name", "Item_Category": "category",
        "Base_Price": "base_price", "Low_Cap_Price": "low_cap_price", "High_Cap_Price": "high_cap_price",
        "Current_Price": "current_price", "Item_Description": "description", "Is_Active": "is_active"
    },
    "Customer_Auth": {
        "Customer_ID": "customer_id", "Customer_Name": "name", "Customer_Email": "email",
        "Customer_Phone": "phone", "Date_of_Birth": "date_of_birth", "OTP_Hash": "otp_hash",
        "OTP_Expires_At": "otp_expires_at", "Creation_DateTime": "created_at",
        "Last_Login_DateTime": "last_login", "Customer_Category": "customer_category",
        "Table_Number": "table_number"
    },
    "Customer_Preferences": {
        "Customer_ID": "customer_id", "Customer_Name": "customer_name", "Customer_Email": "customer_email",
        "Dietary_Type": "dietary_type", "Preferred_Soup": "preferred_soup",
        "Favorite_Bun": "favorite_bun", "Dessert_Preference": "dessert_preference", "Timestamp": "updated_at"
    },
    "Customer_Activities": {
        "Customer_ID": "customer_id", "Customer_Name": "customer_name", "Customer_Email": "customer_email",
        "Activities": "activities", "Timestamp": "created_at", "Insights": "insights"
    },
    "Customer_Insights": {
        "Customer_ID": "customer_id", "Customer_Name": "customer_name", "Dietary": "dietary",
        "Favorites": "favorites", "AOV": "aov", "Frequency": "frequency",
        "Attitude": "attitude", "Customer_Score": "customer_score"
    },
    "Customer_Reviews": {
        "Review_ID": "review_id", "Customer_ID": "customer_id", "Customer_Name": "customer_name",
        "Customer_Email": "customer_email", "Review_Date_Time": "review_datetime",
        "Food_Quality": "food_quality", "Service": "service", "Cleanliness": "cleanliness",
        "Value_For_Money": "value_for_money", "Overall_Experience": "overall_experience",
        "Additional_Comments": "comments", "Review_Type": "review_type", "Urgency": "urgency",
        "Assigned_To": "assigned_to", "Actions_Needed": "actions_needed",
        "Internal_Comments": "internal_comments", "Status": "status"
    },
    "Orders": {
        "Order_ID": "order_id", "Customer_ID": "customer_id", "Customer_Name": "customer_name",
        "Order_Price": "order_price", "Order_Created_DateTime": "created_at",
        "Order_Status": "status", "Table_Number": "table_number"
    },
    "Order_Items": {
        "Order_Item_ID": "order_item_id", "Order_ID": "order_id", "Item_ID": "item_id",
        "Item_Name": "item_name", "Item_Quantity": "quantity", "Item_Price": "price"
    },
    "Chats": {
        "Chat_ID": "chat_id", "Customer_ID": "customer_id", "Customer_Name": "customer_name",
        "Customer_Phone": "customer_phone", "Customer_Email": "customer_email",
        "Chat_Date_Time": "chat_datetime", "Chat_Session_Text": "session_text"
    },
    "Campaigns": {
        "Campaign_ID": "campaign_id", "Campaign_Text": "text", "Target_Customer_Category": "target_customer_category",
        "Campaign_Start_DateTime": "start_datetime", "Campaign_End_DateTime": "end_datetime",
        "Campaign_Message_Count": "message_count", "Campaign_Type": "campaign_type", "Campaign_Status": "status"
    }
}

# Add flattened Campaign message columns
for i in range(1, 11):
    SHEET_COLUMN_MAPPING["Campaigns"][f"Message_Template #{i}"] = f"message_template_{i}"
    SHEET_COLUMN_MAPPING["Campaigns"][f"Message_Send_Timing #{i}"] = f"message_send_timing_{i}"

# ---------------------------------------------------------
# Data Enrichment & Mapping Helpers
# ---------------------------------------------------------

def _get_enriched_data(table: str, data: dict) -> dict:
    """
    Fetches missing fields (like Customer Name) from related tables.
    Returns a cloned dict with extra fields.
    """
    enriched = data.copy()
    
    # 1. Enrichment for tables needing Customer Info
    needs_customer = ["orders", "reviews", "customer_preferences", "customer_activities", "customer_insights", "chats"]
    if table in needs_customer and "customer_id" in data:
        row = sqlite_db.fetch_one("SELECT name, email, phone FROM customers WHERE customer_id = ?", (data["customer_id"],))
        if row:
            enriched["customer_name"] = row["name"]
            enriched["customer_email"] = row["email"]
            enriched["customer_phone"] = row["phone"]

    # 2. Enrichment for Order Items needing Item Name
    if table == "order_items" and "item_id" in data:
        row = sqlite_db.fetch_one("SELECT name FROM menu WHERE item_id = ?", (data["item_id"],))
        if row:
            enriched["item_name"] = row["name"]

    # 3. Enrichment for Customer_Auth merge
    if table == "customers" and "customer_id" in data:
        row = sqlite_db.fetch_one("SELECT otp_hash, otp_expires_at FROM customer_auth WHERE customer_id = ?", (data["customer_id"],))
        if row:
            enriched.update(dict(row))
    elif table == "customer_auth" and "customer_id" in data:
        row = sqlite_db.fetch_one("SELECT name, email, phone, date_of_birth, created_at, last_login, customer_category, table_number FROM customers WHERE customer_id = ?", (data["customer_id"],))
        if row:
            enriched.update(dict(row))

    return enriched

def _map_to_sheet_row(sheet_name: str, data: dict, headers: list) -> list:
    """ Maps an enriched data dict to a list ordered by sheet headers. """
    mapping = SHEET_COLUMN_MAPPING.get(sheet_name, {})
    row = []
    for h in headers:
        # Match header to SQLite column name via mapping, or fallback to normalized header
        sqlite_col = mapping.get(h) or h.lower().replace(" ", "_")
        val = data.get(sqlite_col, "")
        
        # Format boolean for sheet
        if isinstance(val, bool):
            val = "TRUE" if val else "FALSE"
        # Format numeric Is_Active
        if h == "Is_Active" and isinstance(val, int):
            val = "ACTIVE" if val == 1 else "INACTIVE"
            
        row.append(val)
    return row

# ---------------------------------------------------------
# Core Sync Functions
# ---------------------------------------------------------

async def perform_full_sync():
    """ Runs a full re-sync of all major tables to Google Sheets. """
    client = get_sheets_client()
    print("🚀 Starting FULL synchronization to Google Sheets...")
    for table, sheet_name in TABLE_TO_SHEET.items():
        if table == "customer_auth": continue # Handled by customers table sync
        
        try:
            print(f"📊 Refreshing '{sheet_name}' from table '{table}'...")
            # Fetch all data from table
            raw_rows = sqlite_db.fetch_all(f"SELECT * FROM {table}")
            enriched_rows = [_get_enriched_data(table, r) for r in raw_rows]
            
            # Get headers from Sheet
            try:
                # We need a sample to get headers if we don't want to hardcode them
                # But we can read the sheet once.
                df_existing = await asyncio.to_thread(client.read_sheet, sheet_name)
                headers = df_existing.columns.tolist()
            except Exception:
                # Fallback to hardcoded headers if sheet is totally empty/missing
                headers = list(SHEET_COLUMN_MAPPING.get(sheet_name, {}).keys())
            
            if not headers:
                print(f"⚠️ No headers found for {sheet_name}. Mapping failed.")
                continue
                
            # Build DataFrame for update
            mapped_rows = [_map_to_sheet_row(sheet_name, r, headers) for r in enriched_rows]
            df_new = pd.DataFrame(mapped_rows, columns=headers)
            
            await asyncio.to_thread(client.update_sheet, sheet_name, df_new)
            print(f"✅ Full sync completed for {sheet_name} ({len(raw_rows)} rows)")
        except Exception as e:
            print(f"❌ Failed full sync for {table}: {e}")

async def _refresh_sheet_from_snapshot(sheet_name: str, owner_table: str, client) -> None:
    """
    Capture headers, read a consistent SQLite WAL snapshot (and release it
    before network I/O), then overwrite the destination Google Sheet.
    """
    try:
        df_existing = await asyncio.to_thread(client.read_sheet, sheet_name, True)
        headers = df_existing.columns.tolist()
    except Exception:
        headers = list(SHEET_COLUMN_MAPPING.get(sheet_name, {}).keys())

    if not headers:
        raise ValueError(f"No headers resolved for sheet '{sheet_name}'")

    with sqlite_db.read_snapshot():
        raw_rows = sqlite_db.fetch_all(f"SELECT * FROM {owner_table}")
        enriched_rows = [_get_enriched_data(owner_table, r) for r in raw_rows]

    mapped_rows = [_map_to_sheet_row(sheet_name, r, headers) for r in enriched_rows]
    df_new = pd.DataFrame(mapped_rows, columns=headers)
    await asyncio.to_thread(client.update_sheet, sheet_name, df_new)
    if hasattr(client, "invalidate_cache"):
        client.invalidate_cache(sheet_name)


def claim_outbox_batch(
    worker_id: str,
    limit: int = 50,
    lease_seconds: int = LEASE_SECONDS,
) -> list[dict]:
    """
    Atomically reclaim expired PROCESSING leases and claim due PENDING rows,
    enforcing at most one active worker per sheet_name.
    """
    now = int(time.time())
    lease_until = now + lease_seconds
    with sqlite_db.transaction():
        sqlite_db.execute(
            """
            UPDATE sync_outbox
            SET status = 'PENDING', worker_id = '', lease_expires_at = 0, updated_at = ?
            WHERE status = 'PROCESSING' AND lease_expires_at <= ?
            """,
            (now, now),
        )

        claimed = sqlite_db.fetch_all(
            """
            SELECT * FROM sync_outbox
            WHERE status = 'PENDING'
              AND next_retry_at <= ?
              AND sheet_name NOT IN (
                  SELECT DISTINCT sheet_name FROM sync_outbox
                  WHERE status = 'PROCESSING' AND lease_expires_at > ?
              )
            ORDER BY outbox_id ASC
            LIMIT ?
            """,
            (now, now, limit),
        )
        if not claimed:
            return []

        ids = [int(r["outbox_id"]) for r in claimed]
        placeholders = ", ".join(["?"] * len(ids))
        sqlite_db.execute(
            f"""
            UPDATE sync_outbox
            SET status = 'PROCESSING', worker_id = ?, lease_expires_at = ?, updated_at = ?
            WHERE outbox_id IN ({placeholders}) AND status = 'PENDING'
            """,
            (worker_id, lease_until, now, *ids),
        )
        for row in claimed:
            row["status"] = "PROCESSING"
            row["worker_id"] = worker_id
            row["lease_expires_at"] = lease_until
        return claimed


def renew_outbox_lease(
    outbox_ids: list[int],
    worker_id: str,
    lease_seconds: int = LEASE_SECONDS,
) -> int:
    if not outbox_ids:
        return 0
    now = int(time.time())
    lease_until = now + lease_seconds
    placeholders = ", ".join(["?"] * len(outbox_ids))
    return sqlite_db.execute(
        f"""
        UPDATE sync_outbox
        SET lease_expires_at = ?, updated_at = ?
        WHERE outbox_id IN ({placeholders}) AND status = 'PROCESSING' AND worker_id = ?
        """,
        (lease_until, now, *outbox_ids, worker_id),
    )


def _release_worker_leases(outbox_ids: list[int], worker_id: str) -> None:
    """Best-effort release of this worker's PROCESSING leases on graceful cancellation."""
    if not outbox_ids:
        return
    try:
        now = int(time.time())
        placeholders = ", ".join(["?"] * len(outbox_ids))
        sqlite_db.execute(
            f"""
            UPDATE sync_outbox
            SET status = 'PENDING', worker_id = '', lease_expires_at = 0, updated_at = ?
            WHERE outbox_id IN ({placeholders}) AND status = 'PROCESSING' AND worker_id = ?
            """,
            (now, *outbox_ids, worker_id),
        )
    except Exception:
        pass


async def _run_with_lease_heartbeat(
    op_coro,
    outbox_ids: list[int],
    worker_id: str,
    lease_seconds: int = LEASE_SECONDS,
    renewal_interval: float = LEASE_RENEWAL_INTERVAL,
):
    stop_event = asyncio.Event()

    async def _heartbeat():
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=renewal_interval)
                break
            except asyncio.TimeoutError:
                try:
                    renew_outbox_lease(outbox_ids, worker_id, lease_seconds=lease_seconds)
                except Exception:
                    pass
            except asyncio.CancelledError:
                break

    hb_task = asyncio.create_task(_heartbeat())
    try:
        return await op_coro
    except asyncio.CancelledError:
        _release_worker_leases(outbox_ids, worker_id)
        raise
    finally:
        stop_event.set()
        if not hb_task.done():
            try:
                await hb_task
            except asyncio.CancelledError:
                hb_task.cancel()
                try:
                    await hb_task
                except asyncio.CancelledError:
                    pass


def _mark_outbox_done(outbox_ids: list[int], worker_id: str) -> None:
    if not outbox_ids:
        return
    now = int(time.time())
    placeholders = ", ".join(["?"] * len(outbox_ids))
    sqlite_db.execute(
        f"""
        UPDATE sync_outbox
        SET status = 'DONE', worker_id = '', lease_expires_at = 0, last_error = '', updated_at = ?
        WHERE outbox_id IN ({placeholders}) AND worker_id = ?
        """,
        (now, *outbox_ids, worker_id),
    )


def _mark_outbox_retry_or_failed(
    outbox_ids: list[int],
    worker_id: str,
    error_msg: str,
    max_retries: int = DEFAULT_MAX_RETRIES,
    ambiguous: bool = False,
) -> None:
    if not outbox_ids:
        return
    now = int(time.time())
    err_clean = str(error_msg)[:1000]
    with sqlite_db.transaction():
        placeholders = ", ".join(["?"] * len(outbox_ids))
        rows = sqlite_db.fetch_all(
            f"SELECT outbox_id, attempts, ambiguous_outcome FROM sync_outbox "
            f"WHERE outbox_id IN ({placeholders}) AND status = 'PROCESSING' AND worker_id = ?",
            (*outbox_ids, worker_id),
        )
        for row in rows:
            oid = int(row["outbox_id"])
            new_attempts = int(row.get("attempts") or 0) + 1
            new_ambiguous = 1 if (ambiguous or int(row.get("ambiguous_outcome") or 0)) else 0
            if new_attempts >= max_retries:
                sqlite_db.execute(
                    """
                    UPDATE sync_outbox
                    SET status = 'FAILED', attempts = ?, worker_id = '', lease_expires_at = 0,
                        ambiguous_outcome = ?, last_error = ?, updated_at = ?
                    WHERE outbox_id = ? AND status = 'PROCESSING' AND worker_id = ?
                    """,
                    (new_attempts, new_ambiguous, err_clean, now, oid, worker_id),
                )
            else:
                backoff = min(300, 15 * (2 ** (new_attempts - 1)))
                sqlite_db.execute(
                    """
                    UPDATE sync_outbox
                    SET status = 'PENDING', attempts = ?, next_retry_at = ?, worker_id = '',
                        lease_expires_at = 0, ambiguous_outcome = ?, last_error = ?, updated_at = ?
                    WHERE outbox_id = ? AND status = 'PROCESSING' AND worker_id = ?
                    """,
                    (new_attempts, now + backoff, new_ambiguous, err_clean, now, oid, worker_id),
                )


def requeue_failed_outbox(
    outbox_ids: list[int] | None = None,
    table_name: str | None = None,
) -> int:
    """Explicitly re-queue FAILED dead-letter outbox rows back to PENDING."""
    now = int(time.time())
    with sqlite_db.transaction():
        if outbox_ids:
            placeholders = ", ".join(["?"] * len(outbox_ids))
            return sqlite_db.execute(
                f"""
                UPDATE sync_outbox
                SET status = 'PENDING', attempts = 0, next_retry_at = 0,
                    worker_id = '', lease_expires_at = 0, last_error = '', updated_at = ?
                WHERE status = 'FAILED' AND outbox_id IN ({placeholders})
                """,
                (now, *outbox_ids),
            )
        if table_name:
            return sqlite_db.execute(
                """
                UPDATE sync_outbox
                SET status = 'PENDING', attempts = 0, next_retry_at = 0,
                    worker_id = '', lease_expires_at = 0, last_error = '', updated_at = ?
                WHERE status = 'FAILED' AND table_name = ?
                """,
                (now, table_name),
            )
        return sqlite_db.execute(
            """
            UPDATE sync_outbox
            SET status = 'PENDING', attempts = 0, next_retry_at = 0,
                worker_id = '', lease_expires_at = 0, last_error = '', updated_at = ?
            WHERE status = 'FAILED'
            """,
            (now,),
        )


async def sync_outbox_cycle(
    worker_id: str | None = None,
    client=None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    lease_seconds: int = LEASE_SECONDS,
    renewal_interval: float = LEASE_RENEWAL_INTERVAL,
) -> dict:
    """Claim and process one batch of outbox events."""
    active_worker = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
    sheets_cli = client or get_sheets_client()
    claimed = claim_outbox_batch(active_worker, lease_seconds=lease_seconds)
    if not claimed:
        return {"claimed": 0, "done": 0, "failed": 0}

    grouped: dict[str, list[dict]] = {}
    for task in claimed:
        grouped.setdefault(task["sheet_name"], []).append(task)

    done_count = 0
    failed_count = 0

    for sheet_name, tasks in grouped.items():
        ids = [int(t["outbox_id"]) for t in tasks]
        owner_table = SHEET_TO_OWNER_TABLE.get(sheet_name, tasks[0]["table_name"])
        has_refresh_action = any(t["action"] in ("UPDATE", "DELETE") for t in tasks)

        if has_refresh_action:
            try:
                await _run_with_lease_heartbeat(
                    _refresh_sheet_from_snapshot(sheet_name, owner_table, sheets_cli),
                    ids,
                    active_worker,
                    lease_seconds=lease_seconds,
                    renewal_interval=renewal_interval,
                )
                _mark_outbox_done(ids, active_worker)
                done_count += len(ids)
            except Exception as e:
                print(f"⚠️ Outbox refresh failed for {sheet_name}: {e}")
                _mark_outbox_retry_or_failed(ids, active_worker, str(e), max_retries=max_retries)
                failed_count += len(ids)
            continue

        # Pure INSERT batch for this sheet: process in outbox_id ASC order with idempotency
        for task in tasks:
            oid = int(task["outbox_id"])
            record_id = str(task.get("record_id") or "")
            attempts = int(task.get("attempts") or 0)
            is_ambiguous = bool(int(task.get("ambiguous_outcome") or 0))
            payload = json.loads(task["payload_json"])
            data = payload.get("data") or {}

            try:
                df_existing = await asyncio.to_thread(sheets_cli.read_sheet, sheet_name, True)
                headers = df_existing.columns.tolist() if not df_existing.empty or len(df_existing.columns) > 0 else list(
                    SHEET_COLUMN_MAPPING.get(sheet_name, {}).keys()
                )
                pk_col = SHEET_PK_COLUMN.get(sheet_name)

                # Unkeyed legacy Customer_Activities retry/ambiguous -> snapshot refresh
                if sheet_name == "Customer_Activities" and (not pk_col or pk_col not in headers) and (attempts > 0 or is_ambiguous):
                    await _run_with_lease_heartbeat(
                        _refresh_sheet_from_snapshot(sheet_name, owner_table, sheets_cli),
                        [oid],
                        active_worker,
                        lease_seconds=lease_seconds,
                        renewal_interval=renewal_interval,
                    )
                    _mark_outbox_done([oid], active_worker)
                    done_count += 1
                    continue

                # PK reconciliation: if record_id already exists in sheet, do not duplicate-append
                if pk_col and pk_col in headers and record_id and not df_existing.empty:
                    existing_ids = {str(v).strip() for v in df_existing[pk_col].tolist()}
                    if record_id in existing_ids:
                        _mark_outbox_done([oid], active_worker)
                        done_count += 1
                        continue

                enriched = _get_enriched_data(owner_table, data)
                row = _map_to_sheet_row(sheet_name, enriched, headers)
                await _run_with_lease_heartbeat(
                    asyncio.to_thread(sheets_cli.append_row, sheet_name, row),
                    [oid],
                    active_worker,
                    lease_seconds=lease_seconds,
                    renewal_interval=renewal_interval,
                )
                if hasattr(sheets_cli, "invalidate_cache"):
                    sheets_cli.invalidate_cache(sheet_name)
                _mark_outbox_done([oid], active_worker)
                done_count += 1
            except Exception as e:
                print(f"⚠️ Outbox INSERT failed for {sheet_name} (id={oid}): {e}")
                _mark_outbox_retry_or_failed(
                    [oid],
                    active_worker,
                    str(e),
                    max_retries=max_retries,
                    ambiguous=True,
                )
                failed_count += 1

    return {"claimed": len(claimed), "done": done_count, "failed": failed_count}


async def start_progressive_sync(interval_seconds: int = 15):
    """
    Background worker that drains persistent sync_outbox rows to Google Sheets.
    """
    sqlite_db.ensure_sync_outbox()

    if not GOOGLE_SHEETS_SYNC:
        print("🚫 Google Sheets Sync is DISABLED in config.py.")
        sqlite_db.sync_queue.clear()
        return

    client = get_sheets_client()
    worker_id = f"worker-{uuid.uuid4().hex[:8]}"
    print("🔄 Performing Initial Full Sync to ensure Google Sheets are up to date...")
    await perform_full_sync()

    print(f"✅ Progressive Sync Worker Started ({worker_id}).")

    while True:
        try:
            await sync_outbox_cycle(worker_id=worker_id, client=client)
        except Exception as e:
            print(f"❌ Error in progressive sync worker: {e}")

        await asyncio.sleep(interval_seconds)
