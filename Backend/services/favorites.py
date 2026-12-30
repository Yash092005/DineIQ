from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status

import services.dependencies as dependencies
from services.security import get_current_user
import importlib

favorites_router = APIRouter()


def _get_db():
    return importlib.import_module("services.dependencies").sqlite_db


def _get_customer_id(current_user: dict) -> str:
    """Allow only authenticated customer accounts."""
    if (
        str(current_user.get("type", "")).lower() != "customer"
        or str(current_user.get("role", "")).lower() != "customer"
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Customer account required",
        )

    customer_id = str(current_user.get("sub", "")).strip()

    if not customer_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid customer identity",
        )

    customer = _get_db().fetch_one(
        "SELECT customer_id FROM customers WHERE customer_id = ?",
        (customer_id,),
    )

    if not customer:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Customer account not found",
        )

    return customer_id


def ensure_favorites_table() -> None:
    """Create the favourites table safely on existing databases."""
    with _get_db().transaction():
        _get_db().execute(
            """
            CREATE TABLE IF NOT EXISTS user_favorites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(customer_id, item_id),
                FOREIGN KEY(customer_id)
                    REFERENCES customers(customer_id)
                    ON DELETE CASCADE,
                FOREIGN KEY(item_id)
                    REFERENCES menu(item_id)
                    ON DELETE CASCADE
            )
            """
        )

        _get_db().execute(
            """
            CREATE INDEX IF NOT EXISTS idx_user_favorites_customer
            ON user_favorites(customer_id)
            """
        )


@favorites_router.get("")
def get_favorites(
    current_user: dict = Depends(get_current_user),
):
    customer_id = _get_customer_id(current_user)

    rows = _get_db().fetch_all(
        """
        SELECT
            m.item_id,
            m.name,
            m.category,
            m.description,
            m.current_price,
            m.base_price,
            f.created_at
        FROM user_favorites f
        INNER JOIN menu m ON m.item_id = f.item_id
        WHERE f.customer_id = ?
          AND UPPER(COALESCE(m.is_active, 'ACTIVE')) = 'ACTIVE'
        ORDER BY f.created_at DESC
        """,
        (customer_id,),
    )

    return {
        "status": "success",
        "favorites": rows,
        "count": len(rows),
    }


@favorites_router.post("/{item_id}", status_code=status.HTTP_201_CREATED)
def add_favorite(
    item_id: str,
    current_user: dict = Depends(get_current_user),
):
    customer_id = _get_customer_id(current_user)
    item_id = item_id.strip()

    if not item_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Menu item ID is required",
        )

    menu_item = _get_db().fetch_one(
        """
        SELECT item_id
        FROM menu
        WHERE item_id = ?
          AND UPPER(COALESCE(is_active, 'ACTIVE')) = 'ACTIVE'
        """,
        (item_id,),
    )

    if not menu_item:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active menu item not found",
        )

    existing = _get_db().fetch_one(
        """
        SELECT id FROM user_favorites
        WHERE customer_id = ? AND item_id = ?
        """,
        (customer_id, item_id),
    )

    if existing:
        return {
            "status": "success",
            "message": "Item is already in favourites",
            "item_id": item_id,
        }

    _get_db().insert(
        "user_favorites",
        {
            "customer_id": customer_id,
            "item_id": item_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
        queue_for_sync=False,
    )

    return {
        "status": "success",
        "message": "Item added to favourites",
        "item_id": item_id,
    }


@favorites_router.delete("/{item_id}")
def remove_favorite(
    item_id: str,
    current_user: dict = Depends(get_current_user),
):
    customer_id = _get_customer_id(current_user)

    deleted = _get_db().delete(
        "user_favorites",
        {
            "customer_id": customer_id,
            "item_id": item_id.strip(),
        },
        queue_for_sync=False,
    )

    return {
        "status": "success",
        "message": (
            "Item removed from favourites"
            if deleted
            else "Item was not in favourites"
        ),
        "item_id": item_id,
    }
