"""Metadata-only classification feedback storage (memory or Firestore)."""

from datetime import UTC, datetime
from functools import lru_cache
from threading import RLock
from uuid import UUID, uuid4

from backend.app.core.config import settings
from backend.app.schemas.schemas import ScanFeedbackRequest, ScanFeedbackResponse


class FeedbackServiceError(Exception):
    """Raised when configured feedback storage is unavailable."""


class FeedbackService:
    def __init__(self, db=None) -> None:
        self.db = db
        self._records: dict[UUID, dict] = {}
        self._lock = RLock()

    def record_feedback(self, request: ScanFeedbackRequest) -> ScanFeedbackResponse:
        feedback_id = uuid4()
        timestamp = datetime.now(UTC)
        payload = {
            **request.model_dump(mode="json"),
            "feedback_id": str(feedback_id),
            "timestamp": timestamp.isoformat(),
        }
        if self.db is None:
            with self._lock:
                self._records[feedback_id] = payload
        else:
            try:
                firestore_payload = {**payload, "timestamp": timestamp}
                self.db.collection("feedback").document(str(feedback_id)).set(
                    firestore_payload
                )
            except Exception as exc:
                raise FeedbackServiceError("Could not record scan feedback") from exc

        return ScanFeedbackResponse(
            feedback_id=feedback_id,
            timestamp=timestamp,
            predicted_category=request.predicted_category,
            corrected_category=request.corrected_category,
        )


_memory_feedback_service = FeedbackService()


@lru_cache(maxsize=1)
def get_feedback_service() -> FeedbackService:
    if settings.HISTORY_STORAGE == "memory":
        return _memory_feedback_service
    try:
        from backend.app.services.firebase import get_db

        return FeedbackService(get_db())
    except Exception as exc:
        raise FeedbackServiceError("Could not connect to feedback storage") from exc
