"""Feedback router for capturing user bin corrections without storing photos."""

from fastapi import APIRouter, Depends, HTTPException, status

from backend.app.schemas import ScanFeedbackRequest, ScanFeedbackResponse
from backend.app.services.feedback_service import (
    FeedbackService,
    FeedbackServiceError,
)
from backend.app.services.feedback_service import (
    get_feedback_service as load_feedback_service,
)

router = APIRouter()


def get_feedback_service() -> FeedbackService:
    try:
        return load_feedback_service()
    except FeedbackServiceError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Feedback storage is unavailable",
        ) from exc


@router.post(
    "/feedback",
    status_code=status.HTTP_201_CREATED,
    response_model=ScanFeedbackResponse,
)
def submit_scan_feedback(
    payload: ScanFeedbackRequest,
    service: FeedbackService = Depends(get_feedback_service),  # noqa: B008
) -> ScanFeedbackResponse:
    """Record user-reported bin correction metadata for model evaluation."""
    try:
        return service.record_feedback(payload)
    except FeedbackServiceError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Feedback storage is unavailable",
        ) from exc
