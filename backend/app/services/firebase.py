"""Firebase Admin initialization and Firestore client helpers."""

import logging
import os
import time
from pathlib import Path

import firebase_admin
from firebase_admin import credentials, firestore

logger = logging.getLogger(__name__)
app = None


def ensure_firebase_app():
    """Initialize the default Firebase Admin app once if not already present."""
    global app
    if not firebase_admin._apps:
        cred_env = os.getenv(
            "FIREBASE_CREDENTIALS_PATH", "backend/serviceAccountKey.json"
        )
        cred_path = Path(cred_env)

        if cred_path.exists():
            cred = credentials.Certificate(str(cred_path))
            app = firebase_admin.initialize_app(cred)
            logger.info("Firebase Admin SDK initialized with service account")
        else:
            project_id = os.getenv("FIREBASE_PROJECT_ID") or os.getenv(
                "GOOGLE_CLOUD_PROJECT"
            )
            options = {"projectId": project_id} if project_id else None
            app = firebase_admin.initialize_app(options=options)
            logger.info(
                "Firebase Admin SDK initialized with default application credentials"
            )
    else:
        app = firebase_admin.get_app()
    return app


def get_db():
    ensure_firebase_app()
    return firestore.client()


def verify_firebase_connection() -> float:
    """Health check: writes and deletes a temporary document in Firestore. Returns latency in ms."""
    db = get_db()
    start = time.time()
    doc_ref = db.collection("test").document("ping")
    doc_ref.set({"status": "active"})
    doc_ref.delete()
    return (time.time() - start) * 1000
