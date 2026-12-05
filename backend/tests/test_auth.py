"""Unit tests for Firebase ID token verification in auth router."""

import pytest
from fastapi.testclient import TestClient
from firebase_admin import auth as firebase_auth

from backend.app.main import app
from backend.app.routers import auth as auth_router

client = TestClient(app)


def test_verify_endpoint_calls_firebase_verify_id_token(monkeypatch):
    seen_tokens: list[tuple[str, bool]] = []

    def fake_verify(token: str, check_revoked: bool = False):
        seen_tokens.append((token, check_revoked))
        return {
            "uid": "uid-real-42",
            "email": "student@berkeley.edu",
            "name": "Student",
            "email_verified": True,
        }

    monkeypatch.setattr(auth_router, "ensure_firebase_app", lambda: None)
    monkeypatch.setattr(firebase_auth, "verify_id_token", fake_verify)

    resp = client.post(
        "/api/auth/verify",
        headers={"Authorization": "Bearer header.payload.sig"},
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "valid": True,
        "uid": "uid-real-42",
        "email": "student@berkeley.edu",
        "email_verified": True,
    }
    assert seen_tokens == [("header.payload.sig", False)]


def test_auth_me_returns_verified_claims_without_mock_identity(monkeypatch):
    monkeypatch.setattr(auth_router, "ensure_firebase_app", lambda: None)
    monkeypatch.setattr(
        firebase_auth,
        "verify_id_token",
        lambda token, check_revoked=False: {
            "uid": "uid-real-99",
            "email": "eco@sortify.org",
            "email_verified": False,
        },
    )

    resp = client.get(
        "/api/auth/me",
        headers={"Authorization": "Bearer real.jwt.token"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["uid"] == "uid-real-99"
    assert body["email"] == "eco@sortify.org"
    assert body["display_name"] == "eco"
    assert body["total_scans"] == 0
    assert body["points"] == 0


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: firebase_auth.InvalidIdTokenError("bad token"),
        lambda: firebase_auth.ExpiredIdTokenError("expired", cause=None),
        lambda: firebase_auth.RevokedIdTokenError("revoked"),
    ],
)
def test_invalid_or_expired_tokens_return_401(monkeypatch, exc_factory):
    def fake_verify(_token: str, check_revoked: bool = False):
        raise exc_factory()

    monkeypatch.setattr(auth_router, "ensure_firebase_app", lambda: None)
    monkeypatch.setattr(firebase_auth, "verify_id_token", fake_verify)

    resp = client.get(
        "/api/auth/me",
        headers={"Authorization": "Bearer expired.jwt.token"},
    )
    assert resp.status_code == 401
    assert resp.headers.get("www-authenticate") == "Bearer"


def test_firebase_cert_fetch_failure_returns_503(monkeypatch):
    def fake_verify(_token: str, check_revoked: bool = False):
        raise firebase_auth.CertificateFetchError("jwks unreachable", cause=None)

    monkeypatch.setattr(auth_router, "ensure_firebase_app", lambda: None)
    monkeypatch.setattr(firebase_auth, "verify_id_token", fake_verify)

    resp = client.post(
        "/api/auth/verify",
        headers={"Authorization": "Bearer some.jwt.token"},
    )
    assert resp.status_code == 503
