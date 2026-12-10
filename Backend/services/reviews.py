# DineIQ\Backend\services\reviews.py

import uuid
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional
from services.dependencies import sheets, sqlite_db
from services.clean_nan import clean_nan
from services.security import assert_email_owner_or_staff, get_current_user, require_roles, STAFF_ROLES

# --- Pydantic Models ---

class ReviewSubmission(BaseModel):
    Review_ID: Optional[str] = None
    Customer_ID: Optional[str] = ""
    Customer_Name: Optional[str] = ""
    Customer_Email: Optional[str] = ""
    Food_Quality: int
    Service: int
    Cleanliness: int
    Value_For_Money: int
    Overall_Experience: int
    Additional_Comments: Optional[str] = ""
    Review_Type: str # Complaint, Suggestion, Appreciation, General Feedback

class ReviewUpdate(BaseModel):
    Urgency: Optional[str] = None
    Assigned_To: Optional[str] = None
    Actions_Needed: Optional[str] = None
    Internal_Comments: Optional[str] = None
    Status: Optional[str] = None

# --- Service Logic ---

class ReviewService:
    SHEET_NAME = "Customer_Reviews"
    COLUMNS = [
        "Review_ID", "Customer_ID", "Customer_Name", "Customer_Email", 
        "Review_Date_Time", "Food_Quality", "Service", "Cleanliness", 
        "Value_For_Money", "Overall_Experience", "Additional_Comments", 
        "Review_Type", "Urgency", "Assigned_To", "Actions_Needed", 
        "Internal_Comments", "Status"
    ]

    @staticmethod
    def calculate_urgency(overall_experience, review_type):
        """
        Auto-fills Urgency based on Overall_Experience and Review_Type.
        High if Overall Experience <= 2 or Review Type is 'Complaint'.
        Medium if Overall Experience is 3.
        Low if Overall Experience >= 4.
        """
        if review_type == "Complaint" or (overall_experience is not None and int(overall_experience) <= 2):
            return "High"
        elif overall_experience is not None and int(overall_experience) == 3:
            return "Medium"
        else:
            return "Low"

    def submit_review(self, review_data: dict):
        """
        Handles review submission from Webapp.
        If Review_ID is provided, it updates the existing entry.
        """
        review_id = review_data.get("Review_ID")
        is_update = bool(review_id)
        
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        overall_experience = review_data.get("Overall_Experience")
        review_type = review_data.get("Review_Type", "Appreciation")
        urgency = self.calculate_urgency(overall_experience, review_type)
        
        if is_update:
            # Update only the target review row directly in SQLite (no full-table rewrite)
            existing = sqlite_db.fetch_one("SELECT review_id FROM reviews WHERE review_id = ?", (review_id,))
            if not existing:
                return {"status": "error", "message": f"Review {review_id} not found"}

            sqlite_db.update(
                "reviews",
                {
                    "review_datetime": timestamp,
                    "food_quality": review_data.get("Food_Quality", 0),
                    "service": review_data.get("Service", 0),
                    "cleanliness": review_data.get("Cleanliness", 0),
                    "value_for_money": review_data.get("Value_For_Money", 0),
                    "overall_experience": overall_experience,
                    "comments": review_data.get("Additional_Comments", ""),
                    "review_type": review_type,
                    "urgency": urgency,
                    "assigned_to": "",
                    "actions_needed": "Internal Review",
                    "internal_comments": "",
                    "status": "New",
                },
                {"review_id": review_id},
            )
        else:
            # Create mode: resolve Customer_ID safely (NULL if unregistered to satisfy FK)
            customer_id = (review_data.get("Customer_ID") or "").strip() or None
            customer_email = (review_data.get("Customer_Email") or "").strip().lower()
            if customer_id:
                exists = sqlite_db.fetch_one("SELECT customer_id FROM customers WHERE customer_id = ?", (customer_id,))
                if not exists:
                    customer_id = None
            if not customer_id and customer_email:
                cust_row = sqlite_db.fetch_one(
                    "SELECT customer_id FROM customers WHERE LOWER(email) = ?",
                    (customer_email,),
                )
                if cust_row:
                    customer_id = cust_row["customer_id"]

            # Generate incremental ID like Rev_0001
            try:
                df = sheets.read_sheet(self.SHEET_NAME)
                if not df.empty and "Review_ID" in df.columns:
                    existing_ids = df["Review_ID"].tolist()
                    nums = []
                    for rid in existing_ids:
                        if isinstance(rid, str) and rid.startswith("Rev_"):
                            try:
                                nums.append(int(rid.split("_")[1]))
                            except (ValueError, IndexError):
                                pass
                    next_num = max(nums) + 1 if nums else 1
                else:
                    next_num = 1
            except Exception:
                next_num = 1
                
            review_id = f"Rev_{str(next_num).zfill(4)}"
            
            sqlite_db.insert("reviews", {
                "review_id": review_id,
                "customer_id": customer_id,
                "review_datetime": timestamp,
                "food_quality": review_data.get("Food_Quality", 0),
                "service": review_data.get("Service", 0),
                "cleanliness": review_data.get("Cleanliness", 0),
                "value_for_money": review_data.get("Value_For_Money", 0),
                "overall_experience": overall_experience,
                "comments": review_data.get("Additional_Comments", ""),
                "review_type": review_type,
                "urgency": urgency,
                "assigned_to": "",
                "actions_needed": "Internal Review",
                "internal_comments": "",
                "status": "New",
            })
            
        sheets.invalidate_cache(self.SHEET_NAME)
        return {"status": "success", "review_id": review_id}

    def get_latest_review_by_customer(self, email: str):
        """
        Fetches the latest review for a customer by email.
        """
        import pandas as pd
        df = sheets.read_sheet(self.SHEET_NAME)
        if df.empty or "Customer_Email" not in df.columns:
            return None
        
        target_email = email.strip().lower()
        subset = df[df["Customer_Email"].astype(str).str.strip().str.lower() == target_email].copy()
        if subset.empty:
            return None
        
        # Latest by timestamp
        subset["_parsed_dt"] = pd.to_datetime(subset["Review_Date_Time"], errors="coerce", format="mixed")
        latest = subset.sort_values(by="_parsed_dt", ascending=False).iloc[0].drop(labels=["_parsed_dt"])
        return latest.to_dict()

    def get_all_reviews(self):
        """
        Fetches all reviews for the Dashboard using SQLite and joins.
        """
        try:
            from services.dependencies import sqlite_db
            query = """
                SELECT r.*, c.name as Customer_Name, c.email as Customer_Email
                FROM reviews r
                LEFT JOIN customers c ON r.customer_id = c.customer_id
                ORDER BY r.review_datetime DESC
            """
            rows = sqlite_db.fetch_all(query)
            
            # Map to legacy names for frontend compatibility
            legacy_rows = []
            for r in rows:
                row_dict = dict(r)
                mapping = {
                    "review_id": "Review_ID",
                    "customer_id": "Customer_ID",
                    "review_datetime": "Review_Date_Time",
                    "food_quality": "Food_Quality",
                    "service": "Service",
                    "cleanliness": "Cleanliness",
                    "value_for_money": "Value_For_Money",
                    "overall_experience": "Overall_Experience",
                    "comments": "Additional_Comments",
                    "review_type": "Review_Type",
                    "urgency": "Urgency",
                    "assigned_to": "Assigned_To",
                    "actions_needed": "Actions_Needed",
                    "internal_comments": "Internal_Comments",
                    "status": "Status"
                }
                for k, v in mapping.items():
                    if k in row_dict:
                        row_dict[v] = row_dict[k]
                legacy_rows.append(row_dict)
            return legacy_rows
        except Exception as e:
            print(f"Error reading reviews: {e}")
            return []

    def update_review(self, review_id: str, update_data: dict):
        """
        Updates specific review fields from the Dashboard directly in SQLite.
        [Urgency, Assigned_To, Actions_Needed, Internal_Comments, Status]
        """
        existing = sqlite_db.fetch_one("SELECT review_id FROM reviews WHERE review_id = ?", (review_id,))
        if not existing:
            return {"status": "error", "message": f"Review {review_id} not found"}

        col_map = {
            "Urgency": "urgency",
            "Assigned_To": "assigned_to",
            "Actions_Needed": "actions_needed",
            "Internal_Comments": "internal_comments",
            "Status": "status",
        }
        sqlite_updates = {col_map[k]: v for k, v in update_data.items() if k in col_map}
        if sqlite_updates:
            sqlite_db.update("reviews", sqlite_updates, {"review_id": review_id})

        sheets.invalidate_cache(self.SHEET_NAME)
        return {"status": "success", "message": f"Review {review_id} updated"}

review_service = ReviewService()

# --- FastAPI Router ---

reviews_router = APIRouter()

@reviews_router.post("/submit")
async def submit_review_api(
    review: ReviewSubmission,
    current_user: dict = Depends(get_current_user),
):
    try:
        payload = review.model_dump()
        role = str(current_user.get("role", "")).lower()
        if role not in STAFF_ROLES:
            payload["Customer_ID"] = current_user["sub"]
            payload["Customer_Email"] = current_user.get("email") or payload.get("Customer_Email", "")
            payload["Customer_Name"] = current_user.get("name") or payload.get("Customer_Name", "")
            if payload.get("Review_ID"):
                existing = sqlite_db.fetch_one(
                    "SELECT customer_id FROM reviews WHERE review_id = ?",
                    (payload["Review_ID"],),
                )
                if existing and existing.get("customer_id") != current_user["sub"]:
                    raise HTTPException(status_code=403, detail="Access denied: cannot modify another customer's review")
        result = review_service.submit_review(payload)
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@reviews_router.get("/list")
async def list_reviews_api(
    _current_staff: dict = Depends(require_roles("master", "admin", "manager")),
):
    try:
        reviews = review_service.get_all_reviews()
        return reviews
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@reviews_router.get("/customer/{email}")
async def get_latest_review_api(
    email: str,
    current_user: dict = Depends(get_current_user),
):
    assert_email_owner_or_staff(current_user, email)
    try:
        review = review_service.get_latest_review_by_customer(email)
        if not review:
            return {"status": "not_found"}
        cleaned_review = clean_nan(review)
        return cleaned_review
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@reviews_router.patch("/update/{review_id}")
async def update_review_api(
    review_id: str,
    review_update: ReviewUpdate,
    _current_staff: dict = Depends(require_roles("master", "admin", "manager")),
):
    try:
        update_dict = {k: v for k, v in review_update.model_dump().items() if v is not None}
        result = review_service.update_review(review_id, update_dict)
        if result["status"] == "error":
            raise HTTPException(status_code=404, detail=result["message"])
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
