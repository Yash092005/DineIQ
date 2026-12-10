import asyncio
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from typing import List, Optional, Union
import datetime

# Services & Agents
from services.dependencies import sqlite_db
from services.security import assert_email_owner_or_staff, get_current_user, get_optional_user
from agents.pricing import PricingAgent

order_router = APIRouter()
pricing_agent = PricingAgent()

MAX_ITEM_QUANTITY = 100
ACTIVE_MENU_STATES = {"ACTIVE", "1", "TRUE", "YES"}


def _ensure_order_columns():
    """
    Idempotently adds Phase 4 order columns and idempotency index if missing.
    Safe to call on startup after schema initialization.
    """
    from services.dependencies import sqlite_db as current_db

    tables = {
        row["name"]
        for row in current_db.fetch_all("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "orders" not in tables:
        return

    existing_cols = {
        row["name"] for row in current_db.fetch_all("PRAGMA table_info(orders)")
    }
    if "payment_method" not in existing_cols:
        current_db.execute("ALTER TABLE orders ADD COLUMN payment_method TEXT DEFAULT 'CASH'")
    if "idempotency_key" not in existing_cols:
        current_db.execute("ALTER TABLE orders ADD COLUMN idempotency_key TEXT")
    current_db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_idempotency ON orders(idempotency_key)"
    )


# ---------------------------------------------------------
# Helpers
# ---------------------------------------------------------
def _get_next_order_id() -> str:
    """
    Must be called inside an active BEGIN IMMEDIATE transaction so concurrent
    writers cannot generate duplicate order IDs.
    """
    row = sqlite_db.fetch_one(
        "SELECT MAX(CAST(SUBSTR(order_id, 5) AS INTEGER)) AS max_num "
        "FROM orders WHERE order_id LIKE 'Ord_%'"
    )
    next_num = int(row["max_num"]) + 1 if row and row["max_num"] is not None else 1
    while True:
        candidate = f"Ord_{str(next_num).zfill(4)}"
        exists = sqlite_db.fetch_one("SELECT 1 FROM orders WHERE order_id = ?", (candidate,))
        if not exists:
            return candidate
        next_num += 1


# ---------------------------------------------------------
# Request Models
# ---------------------------------------------------------
class CartItem(BaseModel):
    id: Optional[str] = None # Internal name
    Item_ID: Optional[str] = None # Frontend name
    name: Optional[str] = None
    Item_Name: Optional[str] = None
    price: Optional[float] = 0.0
    Current_Price: Optional[float] = 0.0
    quantity: Optional[int] = 1
    category: Optional[str] = None

class PricingRequest(BaseModel):
    customer_email: str
    cart_items: List[CartItem]
    
class OrderRequest(BaseModel):
    customer_email: str
    cart_items: List[CartItem]
    discount_amount: float = 0.0
    final_total: Optional[float] = 0.0
    instructions: Optional[str] = None
    table_number: Optional[Union[str, int]] = None
    payment_method: Optional[str] = "CASH"
    idempotency_key: Optional[str] = None
    coupon_code: Optional[str] = None


class WaiterCallRequest(BaseModel):
    table_number: Union[str, int]
    customer_name: Optional[str] = "Guest"

# ---------------------------------------------------------
# Endpoints
# ---------------------------------------------------------

@order_router.post("/pricing-strategy")
async def get_pricing_strategy(req: PricingRequest):
    """
    Calculates subtotal, discounts, and visual nudges.
    Frontend calls this as 'pricing-strategy'.
    """
    if not req.cart_items:
        return {"pricing": {"subtotal": 0, "final_total": 0}}
        
    # Normalize items for PricingAgent/Sheets
    cart_items_normalized = []
    for item in req.cart_items:
        normalized = {
            "Item_ID": item.Item_ID or item.id,
            "Item_Name": item.Item_Name or item.name or "Item",
            "Current_Price": item.Current_Price or item.price or 0.0,
            "quantity": item.quantity or 1,
            "category": item.category or "General"
        }
        cart_items_normalized.append(normalized)

    subtotal = sum(i["Current_Price"] * i["quantity"] for i in cart_items_normalized)
    
    # Fetch real order count from Sheets for accurate coupon/loyalty eligibility
    order_count = 0
    try:
        # Get customer ID from email
        user_row = sqlite_db.fetch_one("SELECT customer_id FROM customers WHERE LOWER(email) = ?", (req.customer_email.strip().lower(),))
        if user_row:
            customer_id = user_row["customer_id"]
            # Count existing orders for this customer
            count_row = sqlite_db.fetch_one("SELECT COUNT(*) as c FROM orders WHERE customer_id = ?", (customer_id,))
            order_count = count_row["c"] if count_row else 0
    except Exception as e:
        print(f">>> Error fetching order count for coupons: {e}")
    
    return pricing_agent.get_pricing_strategy(subtotal, order_count, cart_items_normalized)


@order_router.post("/place-order")
async def place_order(
    req: OrderRequest,
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
    current_user: Optional[dict] = Depends(get_optional_user),
):
    """
    Finalizes the order atomically with server-side pricing, menu availability
    validation, customer FK integrity, and idempotency protection.
    """
    if not req.cart_items:
        raise HTTPException(status_code=400, detail="Cart cannot be empty")

    idem_key = (req.idempotency_key or x_idempotency_key or "").strip() or None
    timestamp = datetime.datetime.now().strftime("%d/%m/%Y %H:%M:%S")
    target_email = (req.customer_email or "").strip().lower()
    table_str = str(req.table_number).strip() if req.table_number is not None and str(req.table_number).strip() != "" else "N/A"
    payment_method = (req.payment_method or "CASH").strip().upper() or "CASH"

    customer_id: Optional[str] = None
    order_id: str = ""
    server_final_total: float = 0.0

    try:
        with sqlite_db.transaction():
            # 1. Idempotency check
            if idem_key:
                existing_order = sqlite_db.fetch_one(
                    "SELECT order_id, order_price FROM orders WHERE idempotency_key = ?",
                    (idem_key,),
                )
                if existing_order:
                    return {
                        "status": "success",
                        "order_id": existing_order["order_id"],
                        "final_total": float(existing_order["order_price"] or 0.0),
                        "deduplicated": True,
                        "message": "Order placed successfully",
                    }

            # 2. Validate quantities, menu existence/availability, and compute authoritative prices
            validated_items = []
            subtotal = 0.0
            for item in req.cart_items:
                qty = item.quantity
                if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1 or qty > MAX_ITEM_QUANTITY:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid quantity {qty!r}; must be an integer between 1 and {MAX_ITEM_QUANTITY}",
                    )

                item_id = (item.Item_ID or item.id or "").strip()
                if not item_id:
                    raise HTTPException(status_code=400, detail="Each cart item must include a valid item_id")

                menu_row = sqlite_db.fetch_one(
                    "SELECT item_id, name, current_price, is_active FROM menu WHERE item_id = ?",
                    (item_id,),
                )
                if not menu_row:
                    raise HTTPException(status_code=400, detail=f"Menu item '{item_id}' does not exist")

                is_active_val = str(menu_row.get("is_active", "")).strip().upper()
                if is_active_val not in ACTIVE_MENU_STATES:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Menu item '{menu_row.get('name') or item_id}' is currently unavailable",
                    )

                unit_price = float(menu_row.get("current_price") or 0.0)
                if unit_price < 0:
                    raise HTTPException(status_code=400, detail=f"Invalid menu price for '{item_id}'")

                subtotal += unit_price * qty
                validated_items.append({
                    "item_id": menu_row["item_id"],
                    "quantity": qty,
                    "price": unit_price,
                })

            # 3. Resolve customer identity safely (NULL for guest/unregistered to satisfy FK)
            order_count = 0
            if current_user and str(current_user.get("role", "")).lower() == "customer":
                customer_id = current_user["sub"]
                count_row = sqlite_db.fetch_one(
                    "SELECT COUNT(*) AS c FROM orders WHERE customer_id = ?",
                    (customer_id,),
                )
                order_count = count_row["c"] if count_row else 0
            elif target_email:
                user_row = sqlite_db.fetch_one(
                    "SELECT customer_id FROM customers WHERE LOWER(email) = ?",
                    (target_email,),
                )
                if user_row:
                    if not current_user:
                        raise HTTPException(
                            status_code=401,
                            detail="Authentication required to place an order for a registered account",
                        )
                    customer_id = user_row["customer_id"]
                    count_row = sqlite_db.fetch_one(
                        "SELECT COUNT(*) AS c FROM orders WHERE customer_id = ?",
                        (customer_id,),
                    )
                    order_count = count_row["c"] if count_row else 0

            # 4. Server-side tax & coupon calculation (never trust client totals)
            taxes = round(subtotal * 0.05)
            discount_amount = 0.0
            if req.coupon_code:
                code = req.coupon_code.strip().upper()
                coupons = pricing_agent._get_coupons(order_count, subtotal)
                matched = next((c for c in coupons if str(c.get("code", "")).upper() == code), None)
                if not matched or subtotal < float(matched.get("minOrderValue") or 0):
                    raise HTTPException(status_code=400, detail=f"Coupon '{code}' is invalid or ineligible")
                if code == "WELCOME100" and order_count > 0:
                    raise HTTPException(status_code=400, detail="Coupon 'WELCOME100' is for first orders only")
                if matched.get("type") == "flat":
                    discount_amount = float(matched.get("discountAmount") or 0)
                elif matched.get("type") in ("percent", "tiered"):
                    discount_amount = float(round(subtotal * (float(matched.get("discountPercent") or 0) / 100.0)))

            server_final_total = max(0.0, round(subtotal + taxes - discount_amount, 2))

            # 5. Generate safe sequential Order ID inside transaction
            order_id = _get_next_order_id()

            # 6. Atomic insert into orders and order_items
            sqlite_db.insert("orders", {
                "order_id": order_id,
                "customer_id": customer_id,
                "order_price": server_final_total,
                "created_at": timestamp,
                "status": "CREATED",
                "table_number": table_str,
                "instructions": req.instructions or "",
                "payment_method": payment_method,
                "idempotency_key": idem_key,
            })

            for idx, v_item in enumerate(validated_items, 1):
                order_item_id = f"{order_id}_Item_{str(idx).zfill(4)}"
                sqlite_db.insert("order_items", {
                    "order_item_id": order_item_id,
                    "order_id": order_id,
                    "item_id": v_item["item_id"],
                    "quantity": v_item["quantity"],
                    "price": v_item["price"],
                })

        # ===================================================================
        # 🤖 TRIGGER CATEGORIZATION AGENT (registered customers only)
        # ===================================================================
        if customer_id:
            try:
                from agents.categorization import categorize_single_customer

                print(f"\n🤖 Triggering categorization for customer: {customer_id}")
                categorization_success = await asyncio.to_thread(categorize_single_customer, customer_id)

                if categorization_success:
                    print(f"✅ Categorization completed successfully for customer {customer_id}")
                else:
                    print(f"⚠️ Categorization failed for customer {customer_id}, but order was saved")

            except Exception as e:
                print(f"⚠️ Categorization error for customer {customer_id}: {e}")

        return {
            "status": "success",
            "order_id": order_id,
            "final_total": server_final_total,
            "message": "Order placed successfully",
        }

    except HTTPException:
        raise
    except Exception as e:
        print(f"Order Placement Error: {e}")
        raise HTTPException(status_code=500, detail="Failed to place order")

@order_router.get("/order-history/{email}")
async def get_order_history(
    email: str,
    current_user: dict = Depends(get_current_user),
):
    """
    Fetches order history for a specific customer (requires verified owner or staff).
    Joins Orders and Order_Items.
    """
    assert_email_owner_or_staff(current_user, email)
    try:
        user_row = sqlite_db.fetch_one("SELECT customer_id FROM customers WHERE LOWER(email) = ?", (email.strip().lower(),))
        if not user_row:
            return {"orders": []}
            
        customer_id = user_row["customer_id"]
        orders = sqlite_db.fetch_all("SELECT * FROM orders WHERE customer_id = ? ORDER BY created_at DESC", (customer_id,))
        
        formatted_orders = []
        for o in orders:
            order_id = o["order_id"]
            items_res = sqlite_db.fetch_all("""
                SELECT oi.quantity, oi.price, m.name as item_name
                FROM order_items oi
                LEFT JOIN menu m ON oi.item_id = m.item_id
                WHERE oi.order_id = ?
            """, (order_id,))
            
            # Convert timestamp back to something frontend likes (or keep as string)
            # Schema: Order_Created_DateTime
            items = []
            for itm in items_res:
                items.append({
                    "name": itm.get("item_name", "Unknown"),
                    "quantity": int(itm.get("quantity", 1)),
                    "price": float(itm.get("price", 0))
                })
            
            formatted_orders.append({
                "id": order_id,
                "date": o.get("created_at", ""),
                "items": items,
                "total": float(o.get("order_price", 0)),
                "status": o.get("status", "CREATED").lower()
            })
            
        return {"orders": formatted_orders}
        
    except Exception as e:
        print(f"Fetch Order History Error: {e}")
        return {"orders": []}

@order_router.get("/coupons")
def get_coupons():
    return {"coupons": pricing_agent._get_coupons(0, 0)}

@order_router.post("/call-waiter")
async def call_waiter(req: WaiterCallRequest):
    print(f">> Call Waiter from table {req.table_number}")
    return {"status": "success", "message": "Waiter has been notified"}


@order_router.get("/active-order/{table_number}")
async def get_active_order(
    table_number: str,
    current_user: dict = Depends(get_current_user),
):
    """Fetches the most recent non-terminal active order for a table (scoped to owner for customers)."""
    try:
        role = str(current_user.get("role", "")).lower()
        if role == "customer":
            latest = sqlite_db.fetch_one(
                """
                SELECT * FROM orders
                WHERE table_number = ?
                  AND customer_id = ?
                  AND UPPER(COALESCE(status, 'CREATED')) NOT IN ('SERVED', 'CANCELLED', 'COMPLETED')
                ORDER BY created_at DESC LIMIT 1
                """,
                (str(table_number), current_user["sub"]),
            )
        else:
            latest = sqlite_db.fetch_one(
                """
                SELECT * FROM orders
                WHERE table_number = ?
                  AND UPPER(COALESCE(status, 'CREATED')) NOT IN ('SERVED', 'CANCELLED', 'COMPLETED')
                ORDER BY created_at DESC LIMIT 1
                """,
                (str(table_number),),
            )

        if not latest:
            return {"order": None}

        # Get the latest order
        order_id = latest["order_id"]

        items_res = sqlite_db.fetch_all("""
            SELECT oi.quantity, oi.price, m.name as item_name 
            FROM order_items oi 
            LEFT JOIN menu m ON oi.item_id = m.item_id 
            WHERE oi.order_id = ?
        """, (order_id,))

        items = []
        for itm in items_res:
             items.append({
                "name": itm.get("item_name", "Unknown"),
                "quantity": int(itm.get("quantity", 1)),
                "price": float(itm.get("price", 0)),
             })

        return {
            "order": {
                "id":        order_id,
                "status":    latest.get("status", "CREATED"),
                "total":     float(latest.get("order_price", 0)),
                "timestamp": latest.get("created_at", ""),
                "items":     items,
            }
        }
    except Exception as e:
        print(f"Active Order Error: {e}")
        return {"order": None}
