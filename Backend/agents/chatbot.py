# DineIQ\Backend\agents\chatbot.py

# ---------------------------------------------------------
# Library and Packages Import
# ---------------------------------------------------------
from agents.menu import get_menu_agent
from routes.order import MAX_ITEM_QUANTITY
from services.security import assert_email_owner_or_staff, get_current_user, get_optional_user, STAFF_ROLES
from services.dependencies import sheets as sheets_client, groq_chatbot as groq_client, sqlite_db
import os
import re
import json
import asyncio
import time
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

# ---------------------------------------------------------
# SETUP KEYS
# ---------------------------------------------------------
from dotenv import load_dotenv

load_dotenv()

SPREADSHEET_ID = os.environ.get("SPREADSHEET_ID", "").strip()

# ---------------------------------------------------------
# Centralized Singletons
# ---------------------------------------------------------

# ---------------------------------------------------------
# Menu Agent (singleton via menu.py)
# ---------------------------------------------------------
menu_agent = get_menu_agent()

CHATS_SHEET = "Chats"
CUSTOMER_AUTH_SHEET = "Customer_Auth"

# ---------------------------------------------------------
# Router
# ---------------------------------------------------------
chatbot_router = APIRouter()

# ── Menu cache (avoids repeated Google Sheets round-trips) ───────────────────
_menu_cache: list[dict] = []
_menu_cache_ts: float = 0.0
MENU_CACHE_TTL: int = 300   # seconds (5 minutes)


def get_cached_menu() -> list[dict]:
    global _menu_cache, _menu_cache_ts
    if _menu_cache and (time.time() - _menu_cache_ts) < MENU_CACHE_TTL:
        print(f"✅ Menu from cache ({len(_menu_cache)} items)")
        return _menu_cache
    print("🔄 Fetching fresh menu from Sheets...")
    _menu_cache = menu_agent.get_menu()

    # Enrich the base menu_agent.get_menu() with isVeg for the chatbot filter
    # Main project menu.py doesn't have a direct _is_veg_item on the dictionary returned
    # so we will use the description to guess if it's missing
    for item in _menu_cache:
        if "isVeg" not in item:
            name_desc = (
                str(item.get("name", "")) + " " +
                str(item.get("description", ""))
            ).lower()

            non_veg = [
                'chicken', 'mutton', 'fish', 'egg',
                'meat', 'prawn', 'lamb', 'pork', 'beef'
            ]

            item["isVeg"] = not any(nv in name_desc for nv in non_veg)
            item["category"] = item.get("category") or "General"

        item["id"] = str(
            item.get("id") or item.get("item_id") or item.get("Item_ID") or ""
        ).strip()

    _menu_cache_ts = time.time()
    return _menu_cache

# ---------------------------------------------------------
# REQUEST / RESPONSE MODELS
# ---------------------------------------------------------


class FrontendChatItem(BaseModel):
    role: str
    text: str


class ComboIngredient(BaseModel):
    name: str
    price: float
    item_id: str = ""


class ComboData(BaseModel):
    id: str
    name: str
    items: list[ComboIngredient]
    totalPrice: float
    savings: float = 0.0


class OrderDraftItem(BaseModel):
    item_id: str
    name: str
    quantity: int
    unit_price: float


class ChatRequest(BaseModel):
    chatHistory: list[FrontendChatItem]
    userMessage: str
    clientName: str | None = "Guest"
    clientId: str | None = None
    clientEmail: str | None = None
    clientPhone: str | None = None
    tableNumber: str | None = None
    currentOrderDraft: list[OrderDraftItem] | None = None


class ChatResponse(BaseModel):
    response: str
    combos: list[ComboData] = []
    order_draft: list[OrderDraftItem] = []
    requires_confirmation: bool = False
    order_draft_updated: bool = False


class ChatSession(BaseModel):
    clientId: str
    chatId: str
    clientName: str
    clientEmail: str
    clientPhone: str
    date: str
    time: str
    transcriptText: str


# ---------------------------------------------------------
# SYSTEM PROMPT
# ---------------------------------------------------------
SYSTEM_PROMPT = """You are Harvest by DineIQ, an elegant and warm AI concierge for a premium farm-to-table restaurant experience.

Your Objectives:
- Respond politely, warmly, and naturally.
- Always address the client by their name (if known).
- Maintain memory of previous chat messages.
- Tone: Helpful, welcoming, and knowledgeable. Use a few elegant emojis (🌿, 🥗, 🍲, 🥖).
- Provide accurate and helpful information based on the menu.
- Ask for Name, Email, or Phone if not yet provided, to help identify the customer.

Strict Rules for User Status:
1. LOGGED IN USER:
   - Address them by name immediately.
   - Treat them as a valued returning customer.
   - Do NOT ask them to LOGIN or SIGNUP.

2. RECOGNIZED BUT NOT LOGGED IN (Identified by Email/Phone):
   - Address them by name.
   - You MUST politely ask them to LOGIN to access their full profile and personalized offers.
   - Assure them that this chat IS being saved to their account.

3. GUEST (Unregistered):
   - ONLY if the user is not found in the database, politely suggest they SIGN UP.
   - Warn them strictly that "Chat history is NOT saved for guests".

General Rules:
1. ONLY mention items that appear in the MENU block. Never invent items or prices.
2. For vegan/veg queries: ONLY suggest [VEG] items.
3. Language: Use descriptive, appetizing, and sophisticated language. Focus on "freshness", "organic quality", and "local flavors".
4. Return ONLY the reply message (no JSON, no metadata).
5. You can help customers build an order directly in the chat.
   - Ask which menu items they want and the quantity of each.
   - Only recommend or accept items that exist in the MENU block.
   - Ask for the table number if it is not available.
   - Summarize the selected items, quantities, and estimated total.
   - Ask the customer for explicit confirmation before submitting an order.
   - Never claim an order has been placed unless the ordering system confirms success.
   - Never invent order IDs, prices, availability, or order status.

For ORDERING:
- Guide customers through selecting menu items and quantities.
- Do not assume a customer wants to order just because they ask for recommendations.
- Collect the table number before order submission.
- If the customer changes an item or quantity, update the order summary.
- Before submission, clearly display the complete order summary and ask for confirmation.
- Only submit after explicit customer confirmation.
- If the customer declines, do not submit the order.

For COMBO suggestions:
- Hand-pick 2–3 harmonious pairings and give them "Harvest" inspired names.
- List each included item with its price.
- Format each combo clearly separated by decorative lines.
"""

# ---------------------------------------------------------
# STEP 1 — INTENT CLASSIFIER (LLM-powered, no hardcoded keywords)
# ---------------------------------------------------------
INTENT_SYSTEM = """You are an intent classifier for a restaurant chatbot.

Given the user's latest message and recent chat history, return ONLY a valid JSON object like:
{
  "action": "suggest_items" | "suggest_combos" | "order" | "general",
  "filters": ["veg", "spicy", "dessert", "drinks", "starter"],
  "veg_only": true | false,
  "summary": "one sentence describing what the user wants"
}

Rules:
- action = "suggest_combos" → user wants a meal bundle / combo deal
- action = "suggest_items"  → user wants dish recommendations
- action = "order" → user explicitly wants to order, add items to an order, or proceed with checkout
- action = "general" → greeting, reservation, complaints, or anything NOT about menu recommendations or ordering
- Do NOT classify ordinary menu questions or recommendations as "order".
- filters: list of relevant keywords (category names, flavour tags, dietary tags)
- veg_only: true ONLY if user explicitly mentions veg/vegan/vegetarian
- Return ONLY raw JSON. No markdown. No explanation."""


def classify_intent(user_message: str, history: list[FrontendChatItem]) -> dict:
    """Use Groq to classify what the user wants — no hardcoded keywords."""
    recent = history[-4:] if len(history) > 4 else history
    history_text = "\n".join(
        f"{'User' if h.role == 'user' else 'Assistant'}: {h.text}" for h in recent
    )
    prompt = f"""{INTENT_SYSTEM}

Recent conversation:
{history_text}

Latest user message: {user_message}

JSON:"""

    raw = groq_client.call_groq_with_retry(prompt)
    print(f"🧠 Intent raw: {raw}")

    try:
        clean = re.sub(r"```(?:json)?", "", raw or "").strip().strip("`")
        return json.loads(clean)
    except Exception:
        return {"action": "general", "filters": [], "veg_only": False, "summary": user_message}

# ---------------------------------------------------------
# STEP 2 — TOOL: Fetch and filter menu
# ---------------------------------------------------------


def fetch_filtered_menu(filters: list[str], veg_only: bool) -> list[dict]:
    """Return filtered menu — from cache, Google Sheets only hit once per 5 min."""
    menu = get_cached_menu()

    # Drop zero-price items
    menu = [item for item in menu if item.get(
        "price") and float(item.get("price", 0)) > 0]

    # Apply veg filter
    if veg_only:
        menu = [item for item in menu if item.get("isVeg")]

    # Apply category / keyword filters
    if filters:
        filter_lower = [f.lower() for f in filters]
        filtered = [
            item for item in menu
            if any(
                kw in item.get("name", "").lower() or kw in item.get(
                    "category", "").lower()
                for kw in filter_lower
            )
        ]
        menu = filtered if filtered else menu

    return menu


def format_menu_for_llm(menu: list[dict], max_items: int = 60) -> str:
    """Format menu list into a clean text block for the LLM prompt."""
    lines = []
    for item in menu[:max_items]:
        name = item.get("name", "Unknown")
        price = item.get("price", 0)
        category = item.get("category", "")
        veg = "[VEG]" if item.get("isVeg") else "[NON-VEG]"
        item_id = item.get("id") or item.get("item_id") or item.get("Item_ID")
        lines.append(
            f"• ID: {item_id} | {name} — KSh {price} {veg} [{category}]")
    return "\n".join(lines)


# ---------------------------------------------------------
# STRUCTURED COMBO GENERATOR — returns JSON for frontend cards
# ---------------------------------------------------------
COMBO_JSON_PROMPT = """
You are a menu combo builder for a premium restaurant in Kenya. All prices are in KSh.

Given the menu below, create 2-3 combo meals.
Return ONLY a valid JSON array, nothing else:
[
  {
    "id": "combo_1",
    "name": "Creative Combo Name",
    "items": [
      {"name": "Exact Item Name from Menu", "price": 350},
      {"name": "Another Item", "price": 200}
    ],
    "totalPrice": 550,
    "savings": 0
  }
]

RULES:
- Use ONLY items from the MENU. Do NOT invent items.
- totalPrice = sum of all item prices.
- Each combo should have 2-4 items.
- Give elegant, Harvest-inspired names like "Field & Forest Feast", "Bounty of the Valley".
- Return valid JSON array only, no markdown, no explanation.
"""


def generate_structured_combos(menu: list[dict], menu_text: str, user_request: str) -> list[dict]:
    """Ask Groq to return structured combo JSON from the real menu, then enrich with real Item_IDs."""
    prompt = f"{COMBO_JSON_PROMPT}\n\nUser requested: {user_request}\n\nMENU:\n{menu_text}\n\nJSON:"
    raw = groq_client.call_groq_with_retry(prompt)
    print(f"🧩 Raw combo JSON: {raw[:300] if raw else 'None'}...")

    # Build a name → {id, price} lookup from real menu for post-processing
    name_lookup: dict[str, dict] = {}
    for item in menu:
        clean = item.get("name", "").strip().lower()
        name_lookup[clean] = {"id": item.get(
            "id", ""), "price": float(item.get("price") or 0)}

    def find_item(item_name: str) -> dict:
        """Fuzzy-match item name against real menu entries."""
        clean_name = re.sub(r"^\d+x?\s*|x?\d+\s*$", "",
                            item_name).strip().lower()
        if clean_name in name_lookup:
            return name_lookup[clean_name]

        best_match = None
        max_len = 0
        for menu_key, info in name_lookup.items():
            if clean_name in menu_key or menu_key in clean_name:
                if len(menu_key) > max_len:
                    best_match = info
                    max_len = len(menu_key)

        if best_match:
            return best_match

        print(
            f"⚠️ Item ID lookup failed for: '{item_name}' (cleaned: '{clean_name}')")
        return {"id": "", "price": 0}

    try:
        clean = re.sub(r"```(?:json)?", "", raw or "").strip().strip("`")
        start = clean.find("[")
        end = clean.rfind("]") + 1
        if start == -1 or end == 0:
            return []
        combos = json.loads(clean[start:end])

        # Enrich each ingredient with real item_id and real price from Sheets
        for combo in combos:
            enriched_items = []
            total = 0.0
            for ing in combo.get("items", []):
                info = find_item(ing.get("name", ""))
                real_price = info["price"] if info["price"] > 0 else float(
                    ing.get("price", 0))
                item_id = info["id"] or ""
                enriched_items.append({
                    "name":    ing.get("name"),
                    "price":   real_price,
                    "item_id": item_id,
                })
                total += real_price
            combo["items"] = enriched_items
            combo["totalPrice"] = round(total, 2)

        return combos
    except Exception as e:
        print(f"⚠️ Combo JSON parse error: {e}")
        return []


_EXPLICIT_CANCEL_RE = re.compile(
    r"^(?:(?:please|just|actually|ok|okay)\s+)*"
    r"(?:"
    r"(?:cancel|clear|empty|discard|delete|drop)\s+(?:my\s+|the\s+|this\s+)?(?:order|draft|cart|everything|all(?:\s+items)?)"
    r"|remove\s+(?:everything|all(?:\s+items)?(?:\s+from\s+(?:my\s+|the\s+)?(?:order|draft|cart))?)"
    r"|never\s?mind(?:\s+(?:my|the|this))?\s+(?:order|draft|cart)"
    r")"
    r"(?:\s+please)?[.!?]*$",
    re.IGNORECASE,
)


def _is_explicit_order_cancellation(user_request: str) -> bool:
    """Return True only when user_request explicitly cancels/clears the entire order."""
    return bool(_EXPLICIT_CANCEL_RE.match((user_request or "").strip()))


def _sanitize_current_draft(
    current_draft: list | None, valid_menu: dict[str, dict]
) -> list[dict]:
    """Re-validate an existing draft against the current authoritative menu."""
    if not current_draft:
        return []
    sanitized: list[dict] = []
    for entry in current_draft:
        if isinstance(entry, BaseModel):
            raw = entry.model_dump()
        elif isinstance(entry, dict):
            raw = entry
        else:
            continue
        item_id = str(raw.get("item_id", "")).strip()
        qty = raw.get("quantity")
        item = valid_menu.get(item_id)
        if (
            not item
            or isinstance(qty, bool)
            or not isinstance(qty, int)
            or qty < 1
        ):
            continue
        sanitized.append({
            "item_id": item_id,
            "name": item["name"],
            "quantity": min(qty, MAX_ITEM_QUANTITY),
            "unit_price": float(item["price"]),
        })
    return sanitized


def update_order_draft(
    menu: list[dict],
    user_request: str,
    chat_history: list[FrontendChatItem] | None = None,
    current_draft: list | None = None,
) -> tuple[list[dict], list[dict], bool]:
    """
    Safely compute an updated multi-turn order draft.
    Returns (draft_items, capped_items, updated).
    On Groq failure, timeout, or malformed/all-invalid output, preserves
    the validated current_draft and returns updated=False.
    """
    valid_menu = {
        str(item.get("id", "")).strip(): item
        for item in menu
        if str(item.get("id", "")).strip()
        and float(item.get("price") or 0) > 0
    }
    sanitized_current = _sanitize_current_draft(current_draft, valid_menu)

    if not valid_menu:
        return sanitized_current, [], False

    menu_options = "\n".join(
        f"ID: {item_id} | Name: {item.get('name')} | "
        f"Price: {item.get('price')}"
        for item_id, item in valid_menu.items()
    )

    if sanitized_current:
        draft_text = "\n".join(
            f"ID: {d['item_id']} | Name: {d['name']} | Quantity: {d['quantity']}"
            for d in sanitized_current
        )
    else:
        draft_text = "None"

    recent_history = (chat_history or [])[-4:]
    if recent_history:
        history_text = "\n".join(
            f"{'User' if h.role == 'user' else 'Assistant'}: {h.text}"
            for h in recent_history
        )
    else:
        history_text = "None"

    prompt = f"""
You are an order extraction assistant.

Maintain the COMPLETE updated order draft based on the customer's latest message,
the current order draft, and recent conversation context.

AVAILABLE MENU:
{menu_options}

CURRENT ORDER DRAFT:
{draft_text}

RECENT CONVERSATION:
{history_text}

LATEST CUSTOMER REQUEST:
{user_request}

RULES:
- Return ONLY a valid JSON array representing the FULL updated order draft.
- Each entry must contain item_id and quantity.
- Support adding new items (keep existing items), changing quantities, and removing items.
- Use only IDs from the AVAILABLE MENU.
- Quantity must be an integer between 1 and {MAX_ITEM_QUANTITY}.
- Do not invent items or IDs.
- If the customer explicitly cancels or removes all items, return [].

Example:
[{{"item_id": "DEMO_001", "quantity": 2}}]
"""

    try:
        raw = groq_client.call_groq_with_retry(prompt)
        if raw is None:
            return sanitized_current, [], False

        clean = re.sub(r"```(?:json)?", "", raw).strip().strip("`")
        start = clean.find("[")
        end = clean.rfind("]") + 1

        if start == -1 or end <= start:
            return sanitized_current, [], False

        extracted = json.loads(clean[start:end])
        if not isinstance(extracted, list):
            return sanitized_current, [], False

        # Clear draft only on explicit cancellation intent; ambiguous [] preserves current draft
        if len(extracted) == 0:
            if _is_explicit_order_cancellation(user_request):
                return [], [], True
            return sanitized_current, [], False

        draft = {}
        requested_totals: dict[str, int] = {}

        for entry in extracted:
            if not isinstance(entry, dict):
                continue
            item_id = str(entry.get("item_id", "")).strip()
            item = valid_menu.get(item_id)

            quantity = entry.get("quantity")

            if (
                not item
                or isinstance(quantity, bool)
                or not isinstance(quantity, int)
                or quantity < 1
                or quantity > MAX_ITEM_QUANTITY
            ):
                continue

            requested_totals[item_id] = requested_totals.get(item_id, 0) + quantity

            if item_id not in draft:
                draft[item_id] = {
                    "item_id": item_id,
                    "name": item["name"],
                    "quantity": 0,
                    "unit_price": float(item["price"]),
                }

            merged_qty = draft[item_id]["quantity"] + quantity
            draft[item_id]["quantity"] = min(merged_qty, MAX_ITEM_QUANTITY)

        # If every item in a non-empty response was invalid/unknown, preserve old draft
        if not draft:
            return sanitized_current, [], False

        capped_items = [
            {
                "item_id": item_id,
                "name": entry["name"],
                "requested": requested_totals[item_id],
                "capped_to": MAX_ITEM_QUANTITY,
            }
            for item_id, entry in draft.items()
            if requested_totals[item_id] > MAX_ITEM_QUANTITY
        ]

        return list(draft.values()), capped_items, True

    except Exception as e:
        print(f"Order extraction error: {e}")
        return sanitized_current, [], False


def generate_order_draft_with_warnings(
    menu: list[dict],
    user_request: str,
    chat_history: list[FrontendChatItem] | None = None,
    current_draft: list | None = None,
) -> tuple[list[dict], list[dict]]:
    """
    Extract requested items and quantities using verified menu IDs.
    Returns (draft_items, capped_items) where capped_items lists any item whose
    merged quantity exceeded MAX_ITEM_QUANTITY and was capped.
    """
    draft_items, capped_items, _ = update_order_draft(
        menu, user_request, chat_history=chat_history, current_draft=current_draft
    )
    return draft_items, capped_items


def generate_order_draft(menu: list[dict], user_request: str) -> list[dict]:
    """Extract requested items and quantities using verified menu IDs."""
    draft_items, _ = generate_order_draft_with_warnings(menu, user_request)
    return draft_items
# ---------------------------------------------------------
# Helper: Find customer in Customer_Auth
# ---------------------------------------------------------


def get_customer_details(email: str | None, phone: str | None, client_id: str | None):
    if not email and not phone and not client_id:
        return None

    try:
        rows = sheets_client.read_sheet_rows(CUSTOMER_AUTH_SHEET)
    except Exception as e:
        print(f"⚠️ Error reading Customer_Auth: {e}")
        return None

    search_email = email.strip().lower() if email else None
    search_phone = str(phone).strip() if phone else None
    search_id = str(client_id).strip() if client_id else None

    # Priority 1: ID Match
    if search_id:
        for r in rows:
            if str(r.get("Customer_ID") or "").strip() == search_id:
                return r

    # Priority 2: Email Match
    if search_email:
        for r in rows:
            if (r.get("Customer_Email") or "").strip().lower() == search_email:
                return r

    # Priority 3: Phone Match
    if search_phone:
        for r in rows:
            if str(r.get("Customer_Phone") or "").strip() == search_phone:
                return r

    return None

# ---------------------------------------------------------
# Helper: FORMAT PROMPT FOR LLM
# ---------------------------------------------------------


def build_prompt(history, system_prompt, client_name, user_message, menu_context=""):
    lines = [system_prompt.replace(
        "{clientName}", client_name), "\nConversation:\n"]

    for item in history:
        role = "Assistant" if item.role == "ai" else "User"
        lines.append(f"{role}: {item.text}")

    if menu_context:
        lines.append("\nAvailable Menu Items:")
        lines.append(menu_context)

    lines.append(f"User: {user_message}")
    lines.append("Assistant:")

    return "\n".join(lines)


# -----------------------------
# Health Check (Optional)
# -----------------------------
@chatbot_router.get("/health")
def health():
    return {"chatbot backend deployment status": "ok"}

# ---------------------------------------------------------
# LLM CHAT ENDPOINT (3-step loop)
# ---------------------------------------------------------


@chatbot_router.post("/llm-chat", response_model=ChatResponse)
async def llm_chat(
    req: ChatRequest,
    current_user: dict | None = Depends(get_optional_user),
):
    print("\n🔥 /llm-chat endpoint HIT (Agentic Loop)")

    try:
        # 1️⃣ Only perform customer personalization lookup for verified JWT callers
        customer = None
        if current_user:
            role = str(current_user.get("role", "")).lower()
            if role in STAFF_ROLES:
                customer = await asyncio.to_thread(
                    get_customer_details, req.clientEmail, req.clientPhone, req.clientId
                )
            else:
                customer = await asyncio.to_thread(
                    get_customer_details,
                    current_user.get("email") or "",
                    "",
                    current_user.get("sub") or "",
                )

        # Determine User State
        user_context_instruction = ""

        # Default name if guest
        real_client_name = req.clientName if req.clientName and req.clientName.lower(
        ) != "guest" else "Guest"

        if customer and current_user:
            # --- USER IS REGISTERED & VERIFIED ---
            db_name = customer.get("Customer_Name", "Valued Customer")
            if db_name:
                real_client_name = db_name

            print(f"✅ User Logged In: {real_client_name}")
            user_context_instruction = f"User STATUS: LOGGED IN.\nName: {real_client_name}.\nINSTRUCTION: Address them warmly by name. Do NOT ask for login/signup."
        else:
            # NOT REGISTERED / GUEST
            print("❌ User NOT Registered / Guest")
            user_context_instruction = f"User STATUS: GUEST (Unregistered).\nName provided: {real_client_name}.\nINSTRUCTION: You MUST politely suggest they SIGN UP. Warn them that 'Chat history is NOT saved for guests'. Reference the Sign Up page."

        # 2️⃣ STEP 1: Classify intent with Groq (offloaded from event loop)
        print("🔍 Classifying intent...")
        intent = await asyncio.to_thread(classify_intent, req.userMessage, req.chatHistory)
        action = intent.get("action", "general")
        filters = intent.get("filters", [])
        veg_only = intent.get("veg_only", False)
        print(
            f"✅ Intent: action={action}, filters={filters}, veg_only={veg_only}")

        # 3️⃣ STEP 2: Get filtered menu from cache
        menu = []
        menu_text = ""
        if action in ("suggest_items", "suggest_combos", "order"):
            try:
                if action == "order":
                    menu = await asyncio.to_thread(fetch_filtered_menu, [], False)
                else:
                    menu = await asyncio.to_thread(fetch_filtered_menu, filters, veg_only)
                menu_text = format_menu_for_llm(menu)
                print(f"🍽️ {len(menu)} menu items ready for LLM")
            except Exception as e:
                print(f"❌ Menu fetch error: {e}")

        # Build final prompt
        if req.tableNumber:
            user_context_instruction += (f"\nAssigned Table Number: {req.tableNumber}."
                                         "\nINSTRUCTION: This table number is already known. Do NOT ask the user for it again."
                                         )

        enhanced_system_prompt = (
            f"{SYSTEM_PROMPT}\n\nCURRENT USER CONTEXT:\n{user_context_instruction}"
        )

        reply_prompt = build_prompt(
            req.chatHistory,
            enhanced_system_prompt,
            real_client_name,
            req.userMessage,
            menu_text
        )

        # 5️⃣ STEP 3: Parallel Groq calls via asyncio.to_thread (never blocks event loop)
        print("🚀 Starting Groq calls...")
        structured_combos = []
        structured_order_draft = []
        order_draft_updated = False

        if action == "suggest_combos" and menu_text:
            structured_combos, ai_reply = await asyncio.gather(
                asyncio.to_thread(
                    generate_structured_combos,
                    menu, menu_text, req.userMessage
                ),
                asyncio.to_thread(
                    groq_client.call_groq_with_retry, reply_prompt
                ),
            )

        elif action == "order" and menu:
            (structured_order_draft, capped_items, order_draft_updated), ai_reply = await asyncio.gather(
                asyncio.to_thread(
                    update_order_draft,
                    menu,
                    req.userMessage,
                    req.chatHistory,
                    req.currentOrderDraft,
                ),
                asyncio.to_thread(
                    groq_client.call_groq_with_retry, reply_prompt
                ),
            )
            if capped_items and ai_reply:
                note_lines = [
                    f"- {c['name']}: requested {c['requested']}, capped at the maximum of {c['capped_to']} per item."
                    for c in capped_items
                ]
                ai_reply = (
                    f"{ai_reply}\n\nNote: Quantities were adjusted to stay within our order limit:\n"
                    + "\n".join(note_lines)
                )

        else:
            ai_reply = await asyncio.to_thread(
                groq_client.call_groq_with_retry, reply_prompt
            )

        if not ai_reply:
            raise Exception("Empty response from LLM")

        return ChatResponse(
            response=ai_reply,
            combos=[
                ComboData(**c) for c in structured_combos
            ] if structured_combos else [],
            order_draft=[
                OrderDraftItem(**item) for item in structured_order_draft
            ] if structured_order_draft else [],
            requires_confirmation=bool(structured_order_draft),
            order_draft_updated=order_draft_updated,
        )

    except Exception as e:
        print("❌ Agent error in llm_chat:", e)
        import traceback
        traceback.print_exc()
        return ChatResponse(response="Sorry, I'm having trouble connecting right now.")

# ---------------------------------------------------------
# Helper: Generate next Chat ID (SQLite-backed)
# ---------------------------------------------------------


def generate_next_chat_id():
    return sqlite_db.next_sequential_id("chats", "chat_id", "Chat_", width=5)

# ---------------------------------------------------------
# SAVE CHAT SESSION ENDPOINT
# ---------------------------------------------------------


@chatbot_router.post("/save-chat")
async def save_chat(
    session: ChatSession,
    current_user: dict | None = Depends(get_optional_user),
):
    """
    Receives chat session and saves it only if
    customer exists in Customer_Auth sheet and caller owns the session.
    """
    print("\n🔥 /save-chat endpoint HIT")
    if current_user is None:
        print("Guest Chat: No authenticated user. Chat NOT saved.")
        return {
            "status": "ignored",
            "message": "Guest chat not saved."
        }
    role = str(current_user.get("role", "")).lower()
    if role not in STAFF_ROLES:
        if session.clientEmail:
            assert_email_owner_or_staff(current_user, session.clientEmail)
        if session.clientId and session.clientId != current_user["sub"]:
            raise HTTPException(
                status_code=403, detail="Access denied: cannot save chat for another customer")

    try:
        # 1️⃣ Find existing customer (use verified identity for customers)
        lookup_email = current_user.get(
            "email") if role not in STAFF_ROLES else session.clientEmail
        lookup_id = current_user["sub"] if role not in STAFF_ROLES else session.clientId
        customer = get_customer_details(
            lookup_email, session.clientPhone, lookup_id)

        customer_id = customer.get("Customer_ID") if customer else None
        customer_name = customer.get(
            "Customer_Name") if customer else session.clientName

        if not customer:
            print(
                f"⚠️ Guest Chat: Not registered. Chat NOT saved. (Name: {session.clientName})")
            return {
                "status": "ignored",
                "message": "Customer not registered. Chat not saved."
            }

        print(f"✅ Customer Identified: {customer_name} ({customer_id})")

        # 2️⃣ Ensure timestamp
        chat_datetime = session.date
        if not chat_datetime:
            from datetime import datetime
            chat_datetime = datetime.now().isoformat()

        # 3️⃣ Atomically allocate Chat ID & persist to SQLite chats table
        # (sqlite_db.insert queues for Sheets sync when GOOGLE_SHEETS_SYNC is enabled)
        with sqlite_db.transaction():
            chat_id = generate_next_chat_id()
            sqlite_db.insert("chats", {
                "chat_id": chat_id,
                "customer_id": customer_id,
                "chat_datetime": chat_datetime,
                "session_text": session.transcriptText or "",
            })

        print(f"💾 Chat saved successfully: {chat_id}")

        return {
            "status": "success",
            "chatId": chat_id,
            "customerId": customer_id
        }

    except Exception as e:
        print("❌ ERROR saving chat:", e)
        return {
            "status": "error",
            "message": str(e)
        }
