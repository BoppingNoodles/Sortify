"""Authentication and user profile router backed by Firebase ID tokens."""

import logging
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from firebase_admin import auth as firebase_auth
from firebase_admin.exceptions import FirebaseError

from backend.app.core.config import settings
from backend.app.services.firebase import ensure_firebase_app
from backend.app.services.history_service import (
    HistoryServiceError,
    get_history_service,
)
from backend.app.services.streak_calculator import calculate_streak

logger = logging.getLogger(__name__)

router = APIRouter()


def extract_bearer_token(authorization: str | None) -> str:
    """Validate presence and format of Authorization Bearer token."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or malformed Authorization header.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token


def verify_firebase_token(
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Verify a Firebase ID token synchronously in FastAPI's worker threadpool."""
    token = extract_bearer_token(authorization)
    try:
        ensure_firebase_app()
    except (ValueError, OSError, FirebaseError) as exc:
        logger.error("Firebase Admin initialization failed during auth: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service is unavailable.",
        ) from exc

    try:
        claims = firebase_auth.verify_id_token(token, check_revoked=False)
    except (
        firebase_auth.InvalidIdTokenError,
        firebase_auth.ExpiredIdTokenError,
        firebase_auth.RevokedIdTokenError,
        firebase_auth.UserDisabledError,
        ValueError,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except (firebase_auth.CertificateFetchError, FirebaseError) as exc:
        logger.error("Firebase token verification backend error: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service is unavailable.",
        ) from exc

    uid = claims.get("uid") or claims.get("sub")
    if not isinstance(uid, str) or not uid.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return {**claims, "uid": uid.strip()}


def _load_user_profile_stats(uid: str) -> dict[str, int]:
    """Look up scan stats for an authenticated user without failing profile reads."""
    try:
        user_uuid = UUID(uid)
    except ValueError:
        user_uuid = None

    if user_uuid is not None:
        try:
            service = get_history_service()
            total = 0
            timestamps: list[str | None] = []
            cursor = None
            while True:
                page = service.get_user_history(user_uuid, limit=100, cursor=cursor)
                scans = page["scans"]
                total += len(scans)
                timestamps.extend(scan.get("timestamp") for scan in scans)
                cursor = page["next_cursor"]
                if cursor is None:
                    break
            return {
                "current_streak": calculate_streak(timestamps),
                "total_scans": total,
                "points": total * 10,
            }
        except HistoryServiceError:
            return {"current_streak": 0, "total_scans": 0, "points": 0}

    if settings.HISTORY_STORAGE == "firestore":
        try:
            from backend.app.services.firestore_service import (
                FirestoreService,
                FirestoreServiceError,
            )

            stats = FirestoreService().get_user_stats(uid)
            return {
                "current_streak": stats["current_streak"],
                "total_scans": stats["total_scans"],
                "points": stats["points"],
            }
        except (FirestoreServiceError, ValueError, RuntimeError) as exc:
            logger.warning("Could not load Firestore stats for uid=%s: %s", uid, exc)

    return {"current_streak": 0, "total_scans": 0, "points": 0}


@router.get("/auth/me")
def get_current_user_profile(
    claims: dict[str, Any] = Depends(verify_firebase_token),  # noqa: B008
):
    """Retrieve profile and gamification stats for the authenticated Firebase user."""
    uid = claims["uid"]
    email = claims.get("email")
    display_name = (
        claims.get("name")
        or (email.split("@", 1)[0] if isinstance(email, str) and "@" in email else None)
        or "Sortify User"
    )
    stats = _load_user_profile_stats(uid)
    return {
        "uid": uid,
        "email": email,
        "display_name": display_name,
        "email_verified": bool(claims.get("email_verified", False)),
        **stats,
    }


@router.post("/auth/verify")
def verify_token(
    claims: dict[str, Any] = Depends(verify_firebase_token),  # noqa: B008
):
    """Verify validity of Firebase authorization header."""
    return {
        "valid": True,
        "uid": claims["uid"],
        "email": claims.get("email"),
        "email_verified": bool(claims.get("email_verified", False)),
    }
