import os
import time
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from services.dependencies import sqlite_db

JWT_ALGORITHM = "HS256"
DEFAULT_JWT_EXPIRY_SECONDS = 28800  # 8 hours

STAFF_ROLES = {"master", "admin", "manager", "chef", "staff"}
_bearer_scheme = HTTPBearer(auto_error=False)


def _get_jwt_secret() -> str:
    secret = os.getenv("JWT_SECRET") or os.getenv("DINEIQ_JWT_SECRET")
    if not secret or not secret.strip():
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Server authentication secret is not configured",
        )
    return secret.strip()


def _get_jwt_expiry_seconds() -> int:
    raw = os.getenv("JWT_EXPIRY_SECONDS", str(DEFAULT_JWT_EXPIRY_SECONDS))
    try:
        val = int(raw)
        return val if val > 0 else DEFAULT_JWT_EXPIRY_SECONDS
    except ValueError:
        return DEFAULT_JWT_EXPIRY_SECONDS


def create_access_token(
    subject: str,
    role: str,
    user_type: str,
    email: str = "",
    name: str = "",
    expires_in: int | None = None,
) -> str:
    secret = _get_jwt_secret()
    now = int(time.time())
    ttl = expires_in if expires_in is not None else _get_jwt_expiry_seconds()
    payload = {
        "sub": str(subject),
        "role": str(role).strip().lower(),
        "type": str(user_type).strip().lower(),
        "email": email,
        "name": name,
        "iat": now,
        "exp": now + ttl,
    }
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> dict:
    secret = _get_jwt_secret()
    try:
        payload = jwt.decode(token, secret, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not payload.get("sub") or not payload.get("role"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token claims",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return payload


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> dict:
    if not credentials or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return decode_access_token(credentials.credentials)


def get_optional_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> dict | None:
    if not credentials or not credentials.credentials:
        return None
    if credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication scheme",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return decode_access_token(credentials.credentials)


def assert_email_owner_or_staff(current_user: dict, target_email: str) -> None:
    role = str(current_user.get("role", "")).lower()
    if role in STAFF_ROLES:
        return
    token_email = str(current_user.get("email", "")).strip().lower()
    if not token_email or token_email != str(target_email or "").strip().lower():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: you may only access your own resources",
        )


def get_current_staff(user: dict = Depends(get_current_user)) -> dict:
    user_type = str(user.get("type", "")).lower()
    role = str(user.get("role", "")).lower()
    if user_type not in {"staff", "master"} or role not in STAFF_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Staff authentication required",
        )

    table = "master" if user_type == "master" else "staff"
    id_col = "master_id" if user_type == "master" else "staff_id"
    row = sqlite_db.fetch_one(
        f"SELECT {id_col} AS id, is_active FROM {table} WHERE {id_col} = ?",
        (user["sub"],),
    )
    if not row or not row.get("is_active"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Staff account is inactive or no longer exists",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def require_roles(*allowed_roles: str):
    allowed = {r.strip().lower() for r in allowed_roles}

    def _checker(staff: dict = Depends(get_current_staff)) -> dict:
        if str(staff.get("role", "")).lower() not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions for this action",
            )
        return staff

    return _checker

