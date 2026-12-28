# DineIQ\Backend\routes\auth.py

# ---------------------------------------------------------
# Library and Packages Import
# ---------------------------------------------------------
from services.security import create_access_token, require_roles
from services.email import GmailClient
from services.dependencies import sqlite_db
from collections import defaultdict
from fastapi import APIRouter, Depends, HTTPException, Request
import secrets
import threading
import time
import os

# -------------------------------------------------------------------
# 🔧 SETUP KEYS and URLs
# -------------------------------------------------------------------
from dotenv import load_dotenv
load_dotenv()


auth_router = APIRouter()

OTP_RESEND_COOLDOWN_SECONDS = int(
    os.getenv("OTP_RESEND_COOLDOWN_SECONDS", "30"))
MAX_OTP_ATTEMPTS = int(os.getenv("MAX_OTP_ATTEMPTS", "5"))
OTP_RATE_LIMIT_MAX = int(os.getenv("OTP_RATE_LIMIT_MAX", "10"))
OTP_RATE_LIMIT_WINDOW = int(os.getenv("OTP_RATE_LIMIT_WINDOW", "900"))
OTP_RATE_LIMIT_MAX_BUCKETS = int(
    os.getenv("OTP_RATE_LIMIT_MAX_BUCKETS", "10000"))

_STAFF_LOGIN_UNIFORM_RESPONSE = {
    "status": "otp_sent",
    "message": "If an active account exists for these details, an OTP has been sent to the registered email.",
}
_INVALID_OR_EXPIRED_OTP_MSG = "Invalid or expired OTP"

# Process-local in-memory rate-limit buckets (not shared across workers).
# OTP hashes, expiry, attempt counters, and resend cooldown remain in SQLite.
_otp_rate_lock = threading.Lock()
_otp_rate_buckets: dict[str, list[int]] = {}
_otp_rate_last_sweep = 0


def _ensure_auth_columns():
    """Idempotently add OTP attempt/cooldown tracking columns to auth tables."""
    from services.dependencies import sqlite_db as current_db
    tables = {
        row["name"]
        for row in current_db.fetch_all("SELECT name FROM sqlite_master WHERE type='table'")
    }
    for tbl in ("customer_auth", "staff_auth", "master_auth"):
        if tbl not in tables:
            continue
        cols = {row["name"]
                for row in current_db.fetch_all(f"PRAGMA table_info({tbl})")}
        if "otp_attempts" not in cols:
            current_db.execute(
                f"ALTER TABLE {tbl} ADD COLUMN otp_attempts INTEGER DEFAULT 0")
        if "otp_sent_at" not in cols:
            current_db.execute(
                f"ALTER TABLE {tbl} ADD COLUMN otp_sent_at INTEGER DEFAULT 0")


def _sweep_expired_rate_buckets_unlocked(cutoff: int) -> None:
    """Remove expired timestamps and delete empty buckets."""
    expired_keys = []
    for k, timestamps in _otp_rate_buckets.items():
        active = [ts for ts in timestamps if ts > cutoff]
        if active:
            _otp_rate_buckets[k] = active
        else:
            expired_keys.append(k)
    for k in expired_keys:
        del _otp_rate_buckets[k]


def _check_otp_rate_limit(key: str):
    """
    Enforce a bounded, process-local sliding-window rate limit.
    Sweeps expired buckets and refuses new keys when at capacity rather than
    evicting active limits (preventing bypass-by-eviction).
    Not distributed across multiple worker processes.
    """
    global _otp_rate_last_sweep
    now = int(time.time())
    cutoff = now - OTP_RATE_LIMIT_WINDOW
    with _otp_rate_lock:
        if (
            now - _otp_rate_last_sweep >= OTP_RATE_LIMIT_WINDOW
            or len(_otp_rate_buckets) >= OTP_RATE_LIMIT_MAX_BUCKETS
        ):
            _sweep_expired_rate_buckets_unlocked(cutoff)
            _otp_rate_last_sweep = now

        existing = _otp_rate_buckets.get(key)
        recent = [ts for ts in existing if ts > cutoff] if existing else []
        if len(recent) >= OTP_RATE_LIMIT_MAX:
            _otp_rate_buckets[key] = recent
            raise HTTPException(
                status_code=429, detail="Too many OTP requests. Please try again later.")

        if key not in _otp_rate_buckets and len(_otp_rate_buckets) >= OTP_RATE_LIMIT_MAX_BUCKETS:
            raise HTTPException(
                status_code=429, detail="Too many OTP requests. Please try again later.")

        recent.append(now)
        _otp_rate_buckets[key] = recent

# ---------------------------------------------------------
# Auth Routes
# ---------------------------------------------------------

# -----------------------------
# SIGNUP (email OTP)
# - Name, Email, Phone saved
# -----------------------------


@auth_router.post("/signup")
def signup(payload: dict, request: Request):
    try:
        print(">>> /auth/signup HIT")

        name = str(payload.get("name", "")).strip()
        email = str(payload.get("email", "")).strip().lower()
        mobile = str(payload.get("mobile", "")).strip()
        table_number = str(payload.get("table_number", "")).strip()

        if not name or not email or not mobile:
            raise HTTPException(status_code=400, detail="Invalid signup data")

        client_ip = request.client.host if request.client else "unknown"
        _check_otp_rate_limit(f"signup:{client_ip}")
        _check_otp_rate_limit(f"email:{email}")

        # --- Check for conflicts without disclosing other users' PII ---
        existing_email = sqlite_db.fetch_one(
            "SELECT * FROM customers WHERE LOWER(email) = ?", (email,))
        existing_phone = sqlite_db.fetch_one(
            "SELECT * FROM customers WHERE phone = ?", (mobile,))

        if existing_phone and str(existing_phone.get("email", "")).strip().lower() != email:
            return {"status": "error", "message": "An account with these details already exists. Please log in."}

        if existing_email and str(existing_email.get("phone", "")).strip() != mobile:
            return {"status": "error", "message": "An account with these details already exists. Please log in."}

        if existing_email and existing_phone and existing_email["customer_id"] == existing_phone["customer_id"]:
            if str(existing_email.get("name", "")).strip() != str(name).strip():
                return {"status": "error", "message": "An account with these details already exists. Please log in."}

        # --- No conflicts, proceed ---
        otp = generate_otp()
        save_otp_for_email(email, otp, name=name,
                           mobile=mobile, table_number=table_number)

        gmail_client = GmailClient()
        gmail_client.send_otp_email(email, otp)

        return {"status": "otp_sent"}
    except HTTPException:
        raise
    except Exception as e:
        print("🔥 SIGNUP ERROR:", str(e))
        raise HTTPException(status_code=500, detail="Signup failed")

# -----------------------------
# LOGIN (email OR phone)
# - Never discloses PII or authenticates before OTP verification
# -----------------------------


@auth_router.post("/check-user")
def check_user(payload: dict, request: Request):

    method = str(payload.get("method") or "").strip().lower()
    value = str(payload.get("value") or "").strip()
    table_number = payload.get("table_number")

    if not value:
        raise HTTPException(status_code=400, detail="Login value is required")

    client_ip = request.client.host if request.client else "unknown"
    _check_otp_rate_limit(f"login:{client_ip}")

    uniform_response = {
        "status": "otp_sent",
        "message": "If an account exists for these details, an OTP has been sent to the registered email.",
    }

    # ---------------- EMAIL LOGIN ----------------
    if method == "email":
        _check_otp_rate_limit(f"email:{value.lower()}")
        user = find_user_by_email(value)
        if not user:
            return uniform_response

        if table_number:
            sqlite_db.update("customers", {"table_number": table_number}, {
                             "customer_id": user["id"]})

        otp = generate_otp()
        save_otp_for_email(user["email"], otp)

        gmail_client = GmailClient()
        gmail_client.send_otp_email(user["email"], otp)
        return uniform_response

    # ---------------- PHONE LOGIN (sends OTP to registered email) ----------------
    elif method == "phone":
        _check_otp_rate_limit(f"phone:{value}")
        user = find_user_by_phone(value)
        if not user:
            return uniform_response

        reg_email = str(user.get("email") or "").strip().lower()
        if not reg_email:
            return uniform_response

        if table_number:
            sqlite_db.update("customers", {"table_number": table_number}, {
                             "customer_id": user["id"]})

        otp = generate_otp()
        save_otp_for_email(reg_email, otp)

        gmail_client = GmailClient()
        gmail_client.send_otp_email(reg_email, otp)
        return uniform_response

    else:
        raise HTTPException(status_code=400, detail="Invalid login method")

# -----------------------------
# VERIFY OTP (email only)
# -----------------------------


@auth_router.post("/verify-otp")
def verify_otp(payload: dict):
    method = str(payload.get("method") or "email").strip().lower()
    otp = str(payload.get("otp") or "").strip()

    if method == "phone":
        phone = str(payload.get("value") or "").strip()
        user = find_user_by_phone(phone)
        email = str(user.get("email") or "").strip().lower() if user else ""
    else:
        email = str(
            payload.get("email") or payload.get("value") or ""
        ).strip().lower()

    if not email or not otp:
        raise HTTPException(
            status_code=400, detail="Email/phone and OTP are required")

    result = verify_otp_for_email(email, otp)
    if not result["ok"]:
        return {"status": "error", "message": result["message"]}

    access_token = create_access_token(
        subject=result["id"],
        role="customer",
        user_type="customer",
        email=email,
        name=result.get("name") or "",
    )

    return {
        "status": "ok",
        "access_token": access_token,
        "token_type": "bearer",
        "id": result.get("id"),
        "name": result["name"],
        "mobile": result["mobile"],
        "email": email,
        "table_number": result.get("table_number"),
    }

# ------------------------------------------------------------------
# Auth Helper functions
# - generate otp, hash
# - find user by email/phone
# - save/verify otp for email
# ------------------------------------------------------------------


def generate_otp():
    print(">>> Generating OTP")
    return str(secrets.randbelow(900000) + 100000)


def sha256(value: str) -> str:
    print(">>> Generating OTP hash")
    import hashlib
    return hashlib.sha256(value.encode()).hexdigest()


def find_user_by_email(email: str):
    print(">>> Finding user by email:", email)
    row = sqlite_db.fetch_one(
        "SELECT * FROM customers WHERE LOWER(email) = ?", (email.strip().lower(),))
    if not row:
        return None
    return {
        "id": row.get("customer_id"),
        "name": row.get("name"),
        "email": row.get("email"),
        "mobile": row.get("phone"),
        "table_number": row.get("table_number"),
        "last_login": row.get("last_login"),
    }


def find_user_by_phone(phone: str):
    print(">>> Finding user by phone:", phone)
    row = sqlite_db.fetch_one(
        "SELECT * FROM customers WHERE phone = ?", (str(phone).strip(),))
    if not row:
        return None
    return {
        "id": row.get("customer_id"),
        "name": row.get("name"),
        "email": row.get("email"),
        "mobile": row.get("phone"),
        "table_number": row.get("table_number"),
        "last_login": row.get("last_login"),
    }


def update_last_login_by_phone(phone: str):
    now_str = time.strftime("%d/%m/%Y %H:%M:%S")
    sqlite_db.update("customers", {"last_login": now_str}, {
                     "phone": str(phone).strip()})


def generate_next_customer_id() -> str:
    return sqlite_db.next_sequential_id("customers", "customer_id", "Cust_", width=4)


def save_otp_for_email(email: str, otp: str, name=None, mobile=None, table_number=None):
    print(">>> Saving OTP for customer")
    otp_hash = sha256(otp)
    now = int(time.time())
    expiry = now + 300
    email_clean = email.strip().lower()

    with sqlite_db.transaction():
        row = sqlite_db.fetch_one(
            "SELECT customer_id FROM customers WHERE LOWER(email) = ?", (email_clean,))

        if row:
            c_id = row["customer_id"]
            if table_number:
                sqlite_db.update("customers", {"table_number": table_number}, {
                                 "customer_id": c_id})

            auth_row = sqlite_db.fetch_one(
                "SELECT * FROM customer_auth WHERE customer_id = ?", (c_id,))
            if auth_row:
                last_sent = int(auth_row.get("otp_sent_at") or 0)
                if last_sent and (now - last_sent) < OTP_RESEND_COOLDOWN_SECONDS:
                    raise HTTPException(
                        status_code=429, detail="Please wait before requesting another OTP.")
                sqlite_db.update(
                    "customer_auth",
                    {"otp_hash": otp_hash, "otp_expires_at": expiry,
                        "otp_attempts": 0, "otp_sent_at": now},
                    {"customer_id": c_id},
                )
            else:
                sqlite_db.insert(
                    "customer_auth",
                    {"customer_id": c_id, "otp_hash": otp_hash,
                        "otp_expires_at": expiry, "otp_attempts": 0, "otp_sent_at": now},
                )
        else:
            # New signup
            c_id = generate_next_customer_id()
            now_str = time.strftime("%d/%m/%Y %H:%M:%S")
            sqlite_db.insert("customers", {
                "customer_id": c_id,
                "name": name or "",
                "email": email_clean,
                "phone": mobile or "",
                "date_of_birth": "",
                "customer_category": "",
                "table_number": table_number or "",
                "created_at": now_str,
                "last_login": ""
            })
            sqlite_db.insert("customer_auth", {
                "customer_id": c_id,
                "otp_hash": otp_hash,
                "otp_expires_at": expiry,
                "otp_attempts": 0,
                "otp_sent_at": now,
            })


def verify_otp_for_email(email: str, otp: str):
    entered_hash = sha256(otp)
    now = int(time.time())
    email_clean = email.strip().lower()

    row = sqlite_db.fetch_one("""
        SELECT c.*, a.otp_hash, a.otp_expires_at, COALESCE(a.otp_attempts, 0) AS otp_attempts
        FROM customers c
        LEFT JOIN customer_auth a ON c.customer_id = a.customer_id
        WHERE LOWER(c.email) = ?
    """, (email_clean,))

    if not row or not row.get("otp_hash"):
        return {"ok": False, "message": "Invalid or expired OTP"}

    if now > int(row.get("otp_expires_at", 0) or 0):
        return {"ok": False, "message": "OTP expired"}

    attempts = int(row.get("otp_attempts") or 0)
    if attempts >= MAX_OTP_ATTEMPTS:
        sqlite_db.update(
            "customer_auth",
            {"otp_hash": "", "otp_expires_at": "", "otp_attempts": 0},
            {"customer_id": row["customer_id"]},
        )
        return {"ok": False, "message": "Too many failed OTP attempts. Please request a new OTP."}

    if row.get("otp_hash") != entered_hash:
        new_attempts = attempts + 1
        if new_attempts >= MAX_OTP_ATTEMPTS:
            sqlite_db.update(
                "customer_auth",
                {"otp_hash": "", "otp_expires_at": "", "otp_attempts": 0},
                {"customer_id": row["customer_id"]},
            )
            return {"ok": False, "message": "Too many failed OTP attempts. Please request a new OTP."}
        sqlite_db.update(
            "customer_auth",
            {"otp_attempts": new_attempts},
            {"customer_id": row["customer_id"]},
        )
        return {"ok": False, "message": "Invalid OTP"}

    # Update last login time and clear OTP
    now_str = time.strftime("%d/%m/%Y %H:%M:%S")
    sqlite_db.update("customers", {"last_login": now_str}, {
                     "customer_id": row["customer_id"]})
    sqlite_db.update(
        "customer_auth",
        {"otp_hash": "", "otp_expires_at": "", "otp_attempts": 0},
        {"customer_id": row["customer_id"]},
    )

    return {
        "ok": True,
        "id": row.get("customer_id"),
        "name": row.get("name"),
        "mobile": row.get("phone"),
        "table_number": row.get("table_number"),
    }


# ------------------------------------------------------------------
# ✅ STAFF AUTH ENDPOINTS
# ------------------------------------------------------------------

@auth_router.post("/staff/register")
def staff_register(
    payload: dict,
    current_staff: dict = Depends(require_roles("master", "admin")),
):
    try:
        print(">>> /auth/staff/register HIT", payload)

        name = str(payload.get("name",  "")).strip()
        email = str(payload.get("email", "")).strip().lower()
        phone = str(payload.get("phone", "")).strip()
        role = str(payload.get("role",  "staff")).strip().lower()

        if not name or not email:
            raise HTTPException(
                status_code=400, detail="Name and email are required")

        allowed_roles = {"admin", "manager", "chef", "staff"}
        if role not in allowed_roles:
            raise HTTPException(
                status_code=400, detail=f"Invalid role. Choose from: {', '.join(allowed_roles)}")
        if role == "admin" and current_staff.get("role") != "master":
            raise HTTPException(
                status_code=403, detail="Only master users can provision admin accounts")

        # Check for existing staff
        existing = sqlite_db.fetch_one(
            "SELECT * FROM staff WHERE LOWER(email) = ?", (email,))
        if existing:
            return {"status": "error", "message": f"A staff account with email {email} already exists. Please use the Login tab."}

        if phone:
            existing_phone = sqlite_db.fetch_one(
                "SELECT * FROM staff WHERE phone = ?", (phone,))
            if existing_phone:
                return {"status": "error", "message": f"Phone {phone} is already registered to another staff member."}

        # Create new staff record and send OTP
        otp = generate_otp()
        save_otp_for_dashboard_user(
            email, otp, name=name, phone=phone, role=role)

        gmail_client = GmailClient()
        gmail_client.send_otp_email(email, otp)

        return {"status": "otp_sent"}
    except HTTPException:
        raise
    except Exception as e:
        print("🔥 STAFF REGISTER ERROR:", str(e))
        raise HTTPException(status_code=500, detail=str(e))


@auth_router.post("/staff/login")
def staff_login(payload: dict, request: Request):
    try:
        method = str(payload.get("method", "email")).strip().lower()
        value = str(payload.get("value", "")).strip()

        if not value:
            raise HTTPException(
                status_code=400, detail="Email or phone is required")

        if method not in ("email", "phone"):
            raise HTTPException(
                status_code=400, detail="Invalid login method. Use 'email' or 'phone'.")

        client_ip = request.client.host if request.client else "unknown"
        _check_otp_rate_limit(f"staff_login:{client_ip}")
        _check_otp_rate_limit(f"staff_{method}:{value.lower()}")

        # ── EMAIL LOGIN (with OTP, non-disclosing) ─────────────────────────────
        if method == "email":
            email = value.lower()
            user = find_dashboard_user_by_email(email)
            if not user or not user.get("is_active"):
                return _STAFF_LOGIN_UNIFORM_RESPONSE

            otp = generate_otp()
            try:
                save_otp_for_dashboard_user(email, otp)
            except HTTPException as exc:
                # Mask resend cooldown so active accounts are indistinguishable
                # from unknown/inactive accounts while still preventing duplicate sends.
                if exc.status_code == 429:
                    return _STAFF_LOGIN_UNIFORM_RESPONSE
                raise

            try:
                gmail_client = GmailClient()
                gmail_client.send_otp_email(email, otp)
            except Exception:
                print("⚠️ Staff OTP email delivery failed")

            return _STAFF_LOGIN_UNIFORM_RESPONSE

        # ── PHONE LOGIN (sends OTP to registered email, non-disclosing) ───────
        else:
            user = find_dashboard_user_by_phone(value)
            if not user or not user.get("is_active"):
                return _STAFF_LOGIN_UNIFORM_RESPONSE

            registered_email = (user.get("email") or "").strip().lower()
            if not registered_email:
                return _STAFF_LOGIN_UNIFORM_RESPONSE

            otp = generate_otp()
            try:
                save_otp_for_dashboard_user(registered_email, otp)
            except HTTPException as exc:
                # Mask resend cooldown so active accounts are indistinguishable
                # from unknown/inactive accounts while still preventing duplicate sends.
                if exc.status_code == 429:
                    return _STAFF_LOGIN_UNIFORM_RESPONSE
                raise

            try:
                gmail_client = GmailClient()
                gmail_client.send_otp_email(registered_email, otp)
            except Exception:
                print("⚠️ Staff OTP email delivery failed")

            return _STAFF_LOGIN_UNIFORM_RESPONSE

    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Staff login request failed")


@auth_router.post("/staff/verify-otp")
def staff_verify_otp(payload: dict, request: Request):
    try:
        email = str(payload.get("email") or "").strip().lower()
        phone = str(payload.get("phone") or "").strip()
        otp = str(payload.get("otp") or "").strip()

        if (not email and not phone) or not otp:
            raise HTTPException(
                status_code=400, detail="Email or phone and OTP are required")

        client_ip = request.client.host if request.client else "unknown"
        identifier = email if email else f"phone:{phone}"
        _check_otp_rate_limit(f"staff_verify:{client_ip}")
        _check_otp_rate_limit(f"staff_verify_id:{identifier}")

        result = verify_otp_for_dashboard_user(
            email=email or None,
            otp=otp,
            phone=phone or None,
        )
        if not result["ok"]:
            return {"status": "error", "message": result["message"]}

        verified_email = result.get("email") or email
        access_token = create_access_token(
            subject=result["user_id"],
            role=result["role"],
            user_type=result["user_type"],
            email=verified_email,
            name=result.get("name") or "",
        )

        return {
            "status": "ok",
            "access_token": access_token,
            "token_type": "bearer",
            "staff_id": result["user_id"],
            "name":     result["name"],
            "email":    verified_email,
            "role":     result["role"],
        }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="OTP verification failed")


def generate_next_staff_id() -> str:
    return sqlite_db.next_sequential_id("staff", "staff_id", "Staff_", width=4)


def generate_next_master_id() -> str:
    return sqlite_db.next_sequential_id("master", "master_id", "master_", width=4)


def find_dashboard_user_by_email(email: str):
    email_clean = email.strip().lower()
    # 1. Check master
    row = sqlite_db.fetch_one(
        "SELECT * FROM master WHERE LOWER(email) = ?", (email_clean,))
    if row:
        return {
            "id": row.get("master_id"),
            "name": row.get("name"),
            "email": row.get("email"),
            "phone": row.get("phone"),
            "role": "master",  # Force role 'master' for users in master table
            "is_active": row.get("is_active"),
            "last_login": row.get("last_login"),
            "type": "master"
        }
    # 2. Check staff
    row = sqlite_db.fetch_one(
        "SELECT * FROM staff WHERE LOWER(email) = ?", (email_clean,))
    if row:
        return {
            "id": row.get("staff_id"),
            "name": row.get("name"),
            "email": row.get("email"),
            "phone": row.get("phone"),
            "role": row.get("role"),
            "is_active": row.get("is_active"),
            "last_login": row.get("last_login"),
            "type": "staff"
        }
    return None


def find_dashboard_user_by_phone(phone: str):
    phone_clean = str(phone).strip()
    # 1. Check master
    row = sqlite_db.fetch_one(
        "SELECT * FROM master WHERE phone = ?", (phone_clean,))
    if row:
        return {
            "id": row.get("master_id"),
            "name": row.get("name"),
            "email": row.get("email"),
            "phone": row.get("phone"),
            "role": "master",  # Force role 'master'
            "is_active": row.get("is_active"),
            "last_login": row.get("last_login"),
            "type": "master"
        }
    # 2. Check staff
    row = sqlite_db.fetch_one(
        "SELECT * FROM staff WHERE phone = ?", (phone_clean,))
    if row:
        return {
            "id": row.get("staff_id"),
            "name": row.get("name"),
            "email": row.get("email"),
            "phone": row.get("phone"),
            "role": row.get("role"),
            "is_active": row.get("is_active"),
            "last_login": row.get("last_login"),
            "type": "staff"
        }
    return None


def save_otp_for_dashboard_user(email: str, otp: str, name=None, phone=None, role="staff"):
    otp_hash = sha256(otp)
    now = int(time.time())
    expiry = now + 300
    email_clean = email.strip().lower()

    with sqlite_db.transaction():
        user = find_dashboard_user_by_email(email_clean)

        if user:
            u_id = user["id"]
            auth_table = "master_auth" if user["type"] == "master" else "staff_auth"
            id_col = "master_id" if user["type"] == "master" else "staff_id"

            auth_row = sqlite_db.fetch_one(
                f"SELECT * FROM {auth_table} WHERE {id_col} = ?", (u_id,))
            if auth_row:
                last_sent = int(auth_row.get("otp_sent_at") or 0)
                if last_sent and (now - last_sent) < OTP_RESEND_COOLDOWN_SECONDS:
                    raise HTTPException(
                        status_code=429, detail="Please wait before requesting another OTP.")
                sqlite_db.update(
                    auth_table,
                    {"otp_hash": otp_hash, "otp_expires_at": expiry,
                        "otp_attempts": 0, "otp_sent_at": now},
                    {id_col: u_id},
                )
            else:
                sqlite_db.insert(
                    auth_table,
                    {id_col: u_id, "otp_hash": otp_hash, "otp_expires_at": expiry,
                        "otp_attempts": 0, "otp_sent_at": now},
                )
        else:
            s_id = generate_next_staff_id()
            now_str = time.strftime("%d/%m/%Y %H:%M:%S")
            sqlite_db.insert("staff", {
                "staff_id":   s_id,
                "name":       name or "",
                "email":      email_clean,
                "phone":      phone or "",
                "role":       role,
                "is_active":  1,
                "created_at": now_str,
                "last_login": "",
            })
            sqlite_db.insert("staff_auth", {
                "staff_id":       s_id,
                "otp_hash":       otp_hash,
                "otp_expires_at": expiry,
                "otp_attempts":   0,
                "otp_sent_at":    now,
            })


def verify_otp_for_dashboard_user(
    email: str | None = None,
    otp: str = "",
    phone: str | None = None,
):
    entered_hash = sha256(otp)
    now = int(time.time())

    email_clean = email.strip().lower() if email else ""
    phone_clean = str(phone).strip() if phone else ""

    if not email_clean and not phone_clean:
        return {"ok": False, "message": _INVALID_OR_EXPIRED_OTP_MSG}

    # BEGIN IMMEDIATE transaction serializes concurrent OTP attempts and
    # prevents the same valid OTP from being consumed more than once.
    with sqlite_db.transaction():
        if email_clean:
            user = find_dashboard_user_by_email(email_clean)
        else:
            user = find_dashboard_user_by_phone(phone_clean)

        if not user or not user.get("is_active"):
            return {"ok": False, "message": _INVALID_OR_EXPIRED_OTP_MSG}

        auth_table = "master_auth" if user["type"] == "master" else "staff_auth"
        id_col = "master_id" if user["type"] == "master" else "staff_id"
        user_table = "master" if user["type"] == "master" else "staff"

        row = sqlite_db.fetch_one(f"""
            SELECT u.*, a.otp_hash, a.otp_expires_at, COALESCE(a.otp_attempts, 0) AS otp_attempts
            FROM {user_table} u
            LEFT JOIN {auth_table} a ON u.{id_col} = a.{id_col}
            WHERE u.{id_col} = ?
        """, (user["id"],))

        if not row or not row.get("otp_hash"):
            return {"ok": False, "message": _INVALID_OR_EXPIRED_OTP_MSG}
        if now > int(row.get("otp_expires_at", 0) or 0):
            return {"ok": False, "message": _INVALID_OR_EXPIRED_OTP_MSG}

        attempts = int(row.get("otp_attempts") or 0)
        if attempts >= MAX_OTP_ATTEMPTS:
            sqlite_db.update(
                auth_table,
                {"otp_hash": "", "otp_expires_at": "", "otp_attempts": 0},
                {id_col: user["id"]},
            )
            return {"ok": False, "message": _INVALID_OR_EXPIRED_OTP_MSG}

        if row.get("otp_hash") != entered_hash:
            new_attempts = attempts + 1
            if new_attempts >= MAX_OTP_ATTEMPTS:
                sqlite_db.update(
                    auth_table,
                    {"otp_hash": "", "otp_expires_at": "", "otp_attempts": 0},
                    {id_col: user["id"]},
                )
            else:
                sqlite_db.update(
                    auth_table,
                    {"otp_attempts": new_attempts},
                    {id_col: user["id"]},
                )
            return {"ok": False, "message": _INVALID_OR_EXPIRED_OTP_MSG}

        now_str = time.strftime("%d/%m/%Y %H:%M:%S")
        sqlite_db.update(user_table, {"last_login": now_str}, {id_col: user["id"]})
        sqlite_db.update(
            auth_table,
            {"otp_hash": "", "otp_expires_at": "", "otp_attempts": 0},
            {id_col: user["id"]},
        )

        return {
            "ok":        True,
            "user_id":   user["id"],
            "user_type": user["type"],
            "email":     (row.get("email") or user.get("email") or "").strip().lower(),
            "name":      row.get("name"),
            "role":      "master" if user["type"] == "master" else row.get("role"),
        }
