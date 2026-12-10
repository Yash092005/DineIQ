"""
Secure CLI script to provision the initial master account in SQLite.

Usage (from Backend/ or repo root):
  python Backend/sqliteDB/seed_master.py --name "Owner" --email "owner@example.com" --phone "9999999999" --confirm
"""
import argparse
import os
import re
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.sqlite import SQLiteClient, DEFAULT_DB_PATH

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _next_master_id(db: SQLiteClient) -> str:
    row = db.fetch_one(
        "SELECT MAX(CAST(SUBSTR(master_id, 8) AS INTEGER)) AS max_num "
        "FROM master WHERE master_id LIKE 'master_%'"
    )
    next_num = int(row["max_num"]) + 1 if row and row["max_num"] is not None else 1
    while True:
        candidate = f"master_{next_num:04d}"
        if not db.fetch_one("SELECT 1 FROM master WHERE master_id = ?", (candidate,)):
            return candidate
        next_num += 1


def provision_master(
    name: str,
    email: str,
    phone: str,
    db_path: str | None = None,
    confirm: bool = False,
    allow_additional: bool = False,
) -> str:
    clean_name = (name or "").strip()
    clean_email = (email or "").strip().lower()
    clean_phone = (phone or "").strip()

    if len(clean_name) < 2:
        raise ValueError("Master name must be at least 2 characters.")
    if not EMAIL_RE.match(clean_email):
        raise ValueError(f"Invalid email address: {clean_email!r}")
    if not clean_phone:
        raise ValueError("Phone number is required.")

    target_path = db_path or os.getenv("DB_PATH") or str(DEFAULT_DB_PATH)
    is_uri = target_path.startswith("file:")
    if target_path != ":memory:" and not is_uri and os.path.exists(target_path) and not confirm:
        raise PermissionError(
            f"Database '{target_path}' already exists. Pass --confirm to modify it."
        )

    db = SQLiteClient(db_path=target_path)
    try:
        tables = {
            r["name"]
            for r in db.fetch_all(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if not tables:
            db.ensure_schema()

        with db.transaction():
            existing_masters = db.fetch_all("SELECT master_id, email, phone FROM master")
            for m in existing_masters:
                if str(m.get("email") or "").strip().lower() == clean_email:
                    raise ValueError(f"A master account with email '{clean_email}' already exists ({m['master_id']}).")
                if str(m.get("phone") or "").strip() == clean_phone:
                    raise ValueError(f"A master account with phone '{clean_phone}' already exists ({m['master_id']}).")

            if existing_masters and not allow_additional:
                raise PermissionError(
                    "A master account already exists. Pass --allow-additional with --confirm to add another."
                )

            master_id = _next_master_id(db)
            now_str = time.strftime("%d/%m/%Y %H:%M:%S")
            db.insert(
                "master",
                {
                    "master_id": master_id,
                    "name": clean_name,
                    "email": clean_email,
                    "phone": clean_phone,
                    "role": "master",
                    "is_active": 1,
                    "created_at": now_str,
                    "last_login": "",
                },
                queue_for_sync=False,
            )
            db.insert(
                "master_auth",
                {
                    "master_id": master_id,
                    "otp_hash": "",
                    "otp_expires_at": "",
                },
                queue_for_sync=False,
            )
            return master_id
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description="Provision the initial DineIQ master account.")
    parser.add_argument("--name", required=True, help="Full name of the master user")
    parser.add_argument("--email", required=True, help="Email address of the master user")
    parser.add_argument("--phone", required=True, help="Phone number of the master user")
    parser.add_argument("--db-path", default=None, help="Optional SQLite DB path override")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Required when modifying an existing database",
    )
    parser.add_argument(
        "--allow-additional",
        action="store_true",
        help="Allow adding another master account when one already exists",
    )
    args = parser.parse_args()

    try:
        master_id = provision_master(
            name=args.name,
            email=args.email,
            phone=args.phone,
            db_path=args.db_path,
            confirm=args.confirm,
            allow_additional=args.allow_additional,
        )
        print(f"Master account provisioned successfully: {master_id}")
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
