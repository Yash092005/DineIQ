
"""
Idempotent DineIQ demo menu seeder.

- Preserves existing demo item IDs and order references.
- Updates only categories of the original 10 demo items.
- Inserts missing demo items.
- Can seed an empty database automatically during application startup.
"""


import argparse
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.sqlite import SQLiteClient, DEFAULT_DB_PATH


def item(item_id, name, category, price, description):
    return {
        "item_id": item_id,
        "name": name,
        "category": category,
        "base_price": price,
        "low_cap_price": round(price * 0.90, 2),
        "high_cap_price": round(price * 1.10, 2),
        "current_price": price,
        "description": description,
        "is_active": "ACTIVE",
    }


DEMO_MENU = [
    # Existing 10 dishes — IDs must never change.
    item("DEMO_001", "Paneer Tikka", "Starter", 220,
         "Marinated paneer grilled in a tandoor."),
    item("DEMO_002", "Veg Manchurian", "Starter", 180,
         "Crispy vegetable balls tossed in Indo-Chinese sauce."),
    item("DEMO_003", "Chicken Tikka", "Starter", 280,
         "Juicy chicken pieces marinated and tandoor grilled."),
    item("DEMO_004", "Paneer Butter Masala", "Gravy", 260,
         "Paneer cooked in a rich tomato and butter gravy."),
    item("DEMO_005", "Dal Tadka", "Gravy", 190,
         "Yellow lentils tempered with aromatic spices."),
    item("DEMO_006", "Veg Biryani", "Rice", 230,
         "Aromatic basmati rice cooked with seasonal vegetables."),
    item("DEMO_007", "Butter Naan", "Bread", 55,
         "Soft tandoor-baked naan finished with butter."),
    item("DEMO_008", "Masala Dosa", "More Items", 140,
         "Crispy dosa filled with spiced potato masala."),
    item("DEMO_009", "Fresh Lime Soda", "Beverages",
         90, "Refreshing lime soda, sweet or salted."),
    item("DEMO_010", "Gulab Jamun", "Dessert", 100,
         "Soft milk-solid dumplings soaked in sugar syrup."),

    # New dishes.
    item("DEMO_011", "Chicken Biryani", "Rice", 280,
         "Fragrant basmati rice layered with spiced chicken."),
    item("DEMO_012", "Jeera Rice", "Rice", 150,
         "Steamed basmati rice tempered with cumin."),
    item("DEMO_013", "Paneer Pulao", "Rice", 210,
         "Basmati rice cooked with paneer and mild spices."),
    item("DEMO_014", "Steamed Rice", "Rice",
         110, "Plain steamed basmati rice."),

    item("DEMO_015", "Garlic Naan", "Bread", 70,
         "Tandoor-baked naan topped with garlic and coriander."),
    item("DEMO_016", "Tandoori Roti", "Bread", 35,
         "Whole wheat roti baked in a traditional tandoor."),
    item("DEMO_017", "Cheese Kulcha", "Bread",
         95, "Soft kulcha stuffed with cheese."),
    item("DEMO_018", "Laccha Paratha", "Bread",
         65, "Flaky layered whole wheat paratha."),

    item("DEMO_019", "Butter Chicken", "Gravy", 290,
         "Chicken simmered in creamy tomato makhani gravy."),
    item("DEMO_020", "Kadai Paneer", "Gravy", 250,
         "Paneer cooked with capsicum and kadai spices."),

    item("DEMO_021", "Aloo Gobi", "Dry Veg", 170,
         "Potato and cauliflower tossed with Indian spices."),
    item("DEMO_022", "Bhindi Masala", "Dry Veg", 180,
         "Fresh okra sautéed with onion and spices."),
    item("DEMO_023", "Veg Kolhapuri", "Dry Veg", 210,
         "Mixed vegetables tossed in a spicy Kolhapuri masala."),
    item("DEMO_024", "Jeera Aloo", "Dry Veg", 150,
         "Potatoes tossed with cumin and fresh coriander."),

    item("DEMO_025", "Hara Bhara Kebab", "Starter", 190,
         "Spinach and green pea patties with Indian spices."),
    item("DEMO_026", "Crispy Corn", "Starter", 160,
         "Crispy fried corn tossed with seasoning."),

    item("DEMO_027", "Rasmalai", "Dessert", 120,
         "Soft cottage cheese dumplings in chilled saffron milk."),
    item("DEMO_028", "Chocolate Brownie",
         "Dessert", 140, "Rich chocolate brownie."),
    item("DEMO_029", "Malai Kulfi", "Dessert", 90,
         "Traditional creamy Indian frozen dessert."),

    item("DEMO_030", "Masala Chaas", "Beverages", 65,
         "Chilled buttermilk with roasted cumin and herbs."),
    item("DEMO_031", "Mango Lassi", "Beverages", 110,
         "Creamy yogurt drink blended with mango."),
    item("DEMO_032", "Cold Coffee", "Beverages",
         130, "Chilled coffee blended with milk."),

    item("DEMO_033", "Veg Hakka Noodles", "More Items",
         190, "Stir-fried noodles with vegetables."),
    item("DEMO_034", "Idli Sambar", "More Items", 120,
         "Steamed idlis served with sambar and chutney."),
    item("DEMO_035", "Pav Bhaji", "More Items", 160,
         "Spiced vegetable mash served with buttered pav."),
]


def seed_demo_menu(db: SQLiteClient, only_if_empty: bool = False):
    inserted = 0
    updated = 0
    skipped = 0

    with db.transaction():
        count_row = db.fetch_one("SELECT COUNT(*) AS total FROM menu")
        current_count = int(count_row["total"] or 0) if count_row else 0

        if only_if_empty and current_count > 0:
            return {
                "inserted": 0,
                "updated": 0,
                "skipped": len(DEMO_MENU),
                "message": "Menu already contains data; startup seeding skipped.",
            }

        for dish in DEMO_MENU:
            existing = db.fetch_one(
                "SELECT item_id FROM menu WHERE item_id = ?",
                (dish["item_id"],),
            )

            if existing:
                if dish["item_id"] in {f"DEMO_{i:03d}" for i in range(1, 11)}:
                    # Preserve every existing field except category.
                    db.update(
                        "menu",
                        {"category": dish["category"]},
                        {"item_id": dish["item_id"]},
                        queue_for_sync=False,
                    )
                    updated += 1
                else:
                    skipped += 1
                continue

            db.insert("menu", dish, queue_for_sync=False)
            inserted += 1

    return {
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "message": "Demo menu seeding completed.",
    }


def main():
    parser = argparse.ArgumentParser(description="Seed the DineIQ demo menu.")
    parser.add_argument("--db-path", default=None)
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Required when the target database file already exists.",
    )
    args = parser.parse_args()

    target_path = args.db_path or os.getenv("DB_PATH") or str(DEFAULT_DB_PATH)

    if (
        target_path != ":memory:"
        and not target_path.startswith("file:")
        and os.path.exists(target_path)
        and not args.confirm
    ):
        raise SystemExit(
            "Database already exists. Review your backup and rerun with --confirm."
        )

    db = SQLiteClient(db_path=target_path)
    try:
        db.ensure_schema()
        result = seed_demo_menu(db)
        print(result)
    finally:
        db.close()


if __name__ == "__main__":
    main()
