# DineIQ Backend API
# ---------------------------------------------------------
# Modular Architecture Entry Point
# ---------------------------------------------------------

# CRITICAL: Import startup FIRST to decode credentials before any other imports
# import startup  # This decodes Base64 credentials if on Render

from sqliteDB.seed_demo_menu import seed_demo_menu
from sqliteDB.seed_master import provision_master
from config import GOOGLE_SHEETS_SYNC
from services.dependencies import sqlite_db
from routes.kitchen import kitchen_router, _ensure_kitchen_columns
from routes.tickets import tickets_router
from routes.dashboard import dashboard_router
from services.favorites import favorites_router, ensure_favorites_table
from services.reviews import reviews_router
from agents.monitoring import monitoring_router
from services.campaigns import campaigns_router
from agents.chatbot import chatbot_router
from agents.recommendation import recommendation_router
from agents.menu import menu_router
from routes.order import order_router, _ensure_order_columns
from routes.auth import auth_router, _ensure_auth_columns
import os
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

# Load Env
load_dotenv()

# Import Routers and Services


def _bootstrap_master_from_env() -> None:
    """
    Opt-in, idempotent Master bootstrap controlled by environment variables.
    Runs only when all three variables are set. Never logs PII, OTPs, or secrets.
    """
    name = os.getenv("DINEIQ_BOOTSTRAP_MASTER_NAME", "").strip()
    email = os.getenv("DINEIQ_BOOTSTRAP_MASTER_EMAIL", "").strip()
    phone = os.getenv("DINEIQ_BOOTSTRAP_MASTER_PHONE", "").strip()
    if not (name and email and phone):
        return

    try:
        master_id = provision_master(
            name=name,
            email=email,
            phone=phone,
            db_path=sqlite_db.db_path,
            confirm=True,
            allow_additional=True,
        )
        print(f"[MASTER BOOTSTRAP] Provisioned {master_id}")
    except ValueError as exc:
        msg = str(exc).lower()
        if "already exists" in msg:
            print("[MASTER BOOTSTRAP] Skipped: matching master account already exists")
        else:
            print("[MASTER BOOTSTRAP] Skipped: invalid bootstrap configuration")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 1. Initialize schema safely on brand-new DBs only (never mutates existing DBs)
    sqlite_db.ensure_schema()
    ensure_favorites_table()
    if os.getenv("DINEIQ_AUTO_SEED_DEMO_MENU", "").strip().lower() in {"1", "true", "yes"}:
        seed_result = seed_demo_menu(sqlite_db, only_if_empty=True)
        print(f"[DEMO MENU] {seed_result}")

    # 2. Ensure kitchen, order, auth columns, and sync_outbox on existing/new DBs
    _ensure_kitchen_columns()
    _ensure_order_columns()
    _ensure_auth_columns()
    sqlite_db.ensure_sync_outbox()

    # 2b. Optional idempotent Master account bootstrap (env-gated, no public API)
    _bootstrap_master_from_env()

    # 3. Start progressive Google Sheets sync only when enabled
    sync_task = None
    if GOOGLE_SHEETS_SYNC:
        from services.DineIQ_Database_Sync import start_progressive_sync
        sync_task = asyncio.create_task(start_progressive_sync())

    try:
        yield
    finally:
        if sync_task is not None:
            sync_task.cancel()
            try:
                await sync_task
            except asyncio.CancelledError:
                pass


# Initialize App
app = FastAPI(title="DineIQ Backend API", version="2.0", lifespan=lifespan)

# CORS Configuration
# Allow both production (Vercel) and development (localhost) origins
allowed_origins = os.getenv(
    "ALLOWED_ORIGINS", "http://localhost:5173,http://localhost:3000,http://localhost:8080,http://localhost:8081").split(",")
print("🚀 ALLOWED_ORIGINS LOADED:", allowed_origins)
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------
# Register Routers
# ---------------------------------------------------------
# Auth: Login, Signup, OTP
app.include_router(auth_router, prefix="/auth", tags=["Authentication"])

# Menu: Fetch Menu, AI Combos (Future)
app.include_router(menu_router, prefix="/menu", tags=["Menu"])

# Orders: Checkout, Place Order, Pricing Strategy
app.include_router(order_router, tags=["Orders"])
# Note: order_router has /pricing-strategy at root level to match frontend

# Recommendations: Upsell, Add-ons, Preferences
# Frontend calls /item-addons at root, let's include it at root for compatibility
app.include_router(recommendation_router, tags=["Recommendations"])

# Chatbot: AI Chat
app.include_router(chatbot_router, prefix="/chatbot", tags=["Chatbot"])

# Campaigns: Marketing
app.include_router(campaigns_router, prefix="/campaigns", tags=["Campaigns"])

# Monitoring: Tracking logs & AI Insights
app.include_router(monitoring_router, prefix="/activity", tags=["Monitoring"])

# Reviews: Customer Feedback
app.include_router(reviews_router, prefix="/reviews", tags=["Reviews"])

app.include_router(favorites_router, prefix="/favorites", tags=["Favourites"])

# Dashboard: Management Endpoints
app.include_router(dashboard_router, prefix="/dashboard", tags=["Dashboard"])

# Ticketing: Menu Approval Workflow
app.include_router(tickets_router, prefix="/tickets", tags=["Tickets"])

# Kitchen Display System
app.include_router(kitchen_router, prefix="/kitchen", tags=["Kitchen"])


# ---------------------------------------------------------
# Health Check
# ---------------------------------------------------------
@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/", tags=["Health"])
def health_check():
    return {"status": "ok", "service": "DineIQ Backend", "version": "2.0"}


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    print(f"🚀 Starting DineIQ Backend on port {port}...")
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
