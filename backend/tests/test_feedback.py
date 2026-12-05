"""Unit tests for POST /api/feedback endpoint and storage modes."""

from fastapi.testclient import TestClient

from backend.app.main import app, fastapi_app
from backend.app.routers.feedback import get_feedback_service
from backend.app.services.feedback_service import FeedbackService, FeedbackServiceError

client = TestClient(app)


def test_submit_feedback_success_in_memory():
    service = FeedbackService()
    fastapi_app.dependency_overrides[get_feedback_service] = lambda: service
    try:
        resp = client.post(
            "/api/feedback",
            json={
                "predicted_category": "Plastic",
                "corrected_category": "Paper",
                "confidence": 0.43,
                "location": "San Francisco",
                "model_version": "sortify_v3",
                "comment": "Paper plate",
            },
        )
    finally:
        fastapi_app.dependency_overrides.pop(get_feedback_service, None)

    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "recorded"
    assert body["predicted_category"] == "plastic"
    assert body["corrected_category"] == "paper"
    assert "feedback_id" in body


def test_submit_feedback_rejects_invalid_category():
    resp = client.post(
        "/api/feedback",
        json={
            "predicted_category": "plastic",
            "corrected_category": "electronics",
        },
    )
    assert resp.status_code == 422


def test_submit_feedback_returns_503_when_storage_fails():
    class FailingDB:
        def collection(self, _name):
            raise RuntimeError("firestore down")

    service = FeedbackService(db=FailingDB())
    fastapi_app.dependency_overrides[get_feedback_service] = lambda: service
    try:
        resp = client.post(
            "/api/feedback",
            json={
                "predicted_category": "plastic",
                "corrected_category": "compost",
            },
        )
    finally:
        fastapi_app.dependency_overrides.pop(get_feedback_service, None)
    assert resp.status_code == 503


def test_submit_feedback_503_when_service_init_fails(monkeypatch):
    from backend.app.routers import feedback as feedback_router

    def unavailable():
        raise FeedbackServiceError("unavailable")

    monkeypatch.setattr(feedback_router, "load_feedback_service", unavailable)
    resp = client.post(
        "/api/feedback",
        json={
            "predicted_category": "plastic",
            "corrected_category": "compost",
        },
    )
    assert resp.status_code == 503
