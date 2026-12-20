import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import _reset_rate_limits, app, run_code


def account(client: TestClient, role: str) -> tuple[int, str]:
    response = client.post(
        "/api/auth/register",
        json={
            "email": f"{role}-{uuid4().hex}@example.com",
            "password": "safe-password-123",
            "role": role,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["user"]["id"], response.json()["access_token"]


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _mentor_session(client: TestClient) -> tuple[int, str, int, str]:
    student_id, student = account(client, "student")
    mentor_id, mentor = account(client, "mentor")
    created = client.post(
        "/api/sessions/create", headers=auth(mentor), json={"student_id": student_id}
    )
    assert created.status_code == 201, created.text
    return created.json()["id"], mentor, student_id, student


def test_security_headers_and_cors():
    with TestClient(app) as client:
        response = client.get("/api/health", headers={"Origin": "http://localhost:3000"})
        assert response.status_code == 200
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["access-control-allow-origin"] == "http://localhost:3000"
        assert response.headers["cache-control"] == "no-store"

        evil = client.get("/api/health", headers={"Origin": "https://evil.example"})
        assert "access-control-allow-origin" not in evil.headers


def test_rejects_missing_tampered_and_unsigned_tokens():
    with TestClient(app) as client:
        assert client.get("/api/me").status_code == 401
        marker = client.get("/api/me", headers={"Authorization": "Bearer not-a-jwt"})
        assert marker.status_code == 401

        user_id, token = account(client, "student")
        tampered = token[:-2] + ("aa" if not token.endswith("aa") else "bb")
        assert client.get("/api/me", headers=auth(tampered)).status_code == 401

        unsigned = jwt.encode(
            {"sub": str(user_id), "role": "student", "exp": int(time.time()) + 3600},
            key="",
            algorithm="none",
        )
        assert client.get("/api/me", headers=auth(unsigned)).status_code == 401


def test_oversized_request_is_rejected():
    with TestClient(app) as client:
        payload = "x" * (config.settings.max_request_bytes + 100)
        response = client.post(
            "/api/auth/login",
            content=payload,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 413


def test_idor_role_boundaries_and_cancelled_sessions():
    with TestClient(app) as client:
        outsider_id, outsider = account(client, "student")
        session_id, mentor, _, student = _mentor_session(client)
        outsider_headers = auth(outsider)
        student_headers = auth(student)

        # Non-participants cannot read or mutate session data.
        assert client.get(f"/api/sessions/{session_id}", headers=outsider_headers).status_code == 404
        assert (
            client.get(
                f"/api/sessions/{session_id}/messages", headers=outsider_headers
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/sessions/{session_id}/notes",
                headers=outsider_headers,
                json={"content": "intrusion"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/sessions/end?session_id={session_id}", headers=outsider_headers
            ).status_code
            == 404
        )
        # A student cannot join a session assigned to another student.
        assert (
            client.post(
                f"/api/sessions/join?session_id={session_id}", headers=outsider_headers
            ).status_code
            == 403
        )
        # Role-restricted endpoints.
        assert (
            client.post(
                "/api/me/packages", headers=student_headers, json={"name": "x"}
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/me/availability",
                headers=student_headers,
                json={
                    "starts_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                    "ends_at": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
                },
            ).status_code
            == 403
        )
        # Non-mentor review lookups (such as feedback received by a student)
        # must not be exposed through the public mentor route.
        assert (
            client.get(f"/api/mentors/{outsider_id}/reviews", headers=student_headers).status_code
            == 404
        )
        # Non-mentor availability lookup leaks nothing.
        assert (
            client.get(f"/api/mentors/{outsider_id}/availability", headers=student_headers).status_code
            == 404
        )
        # A student cannot book on behalf of another student.
        slot_start = datetime.now(timezone.utc) + timedelta(hours=3)
        slot = client.post(
            "/api/me/availability",
            headers=auth(mentor),
            json={
                "starts_at": slot_start.isoformat(),
                "ends_at": (slot_start + timedelta(minutes=30)).isoformat(),
            },
        )
        assert slot.status_code == 201
        mentor_id = client.get("/api/me", headers=auth(mentor)).json()["id"]
        response = client.post(
            "/api/sessions/create",
            headers=student_headers,
            json={"mentor_id": mentor_id, "slot_id": slot.json()["id"], "student_id": outsider_id},
        )
        assert response.status_code == 403
        # Cancelled sessions cannot be joined or edited.
        assert (
            client.post(
                f"/api/sessions/{session_id}/cancel", headers=auth(mentor)
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/sessions/join?session_id={session_id}", headers=student_headers
            ).status_code
            == 409
        )
        assert (
            client.patch(
                f"/api/sessions/{session_id}",
                headers=student_headers,
                json={"title": "edited"},
            ).status_code
            == 409
        )


def test_whitespace_and_length_validation():
    with TestClient(app) as client:
        session_id, mentor, _, student = _mentor_session(client)
        headers = auth(student)

        assert (
            client.post(
                f"/api/sessions/{session_id}/goals", headers=headers, json={"title": "   "}
            ).status_code
            == 422
        )
        assert (
            client.post(
                f"/api/sessions/{session_id}/notes", headers=headers, json={"content": " \n "}
            ).status_code
            == 422
        )
        assert (
            client.post(
                f"/api/sessions/{session_id}/action-items",
                headers=headers,
                json={"title": "  "},
            ).status_code
            == 422
        )
        assert (
            client.post(
                f"/api/sessions/{session_id}/resources",
                headers=headers,
                json={"title": "x", "url": "javascript:alert(1)"},
            ).status_code
            == 422
        )
        assert (
            client.put(
                "/api/me/profile", headers=headers, json={"avatar_url": "javascript:alert(1)"}
            ).status_code
            == 422
        )
        assert (
            client.put(
                "/api/me/profile", headers=headers, json={"full_name": "x" * 500}
            ).status_code
            == 422
        )
        sender_id = client.get("/api/me", headers=headers).json()["id"]
        assert (
            client.post(
                "/api/messages", headers=headers, json={"recipient_id": sender_id, "message": "x"}
            ).status_code
            == 422
        )


def test_validate_settings_rejects_insecure_production_config(monkeypatch):
    monkeypatch.setattr(config.settings, "jwt_secret", "change-me-before-deploy")
    monkeypatch.setattr(config.settings, "database_url", "postgresql://u:p@db.example/app")
    with pytest.raises(RuntimeError):
        config.validate_settings()

    monkeypatch.setattr(config.settings, "database_url", "sqlite:///./local.db")
    monkeypatch.setattr(config.settings, "environment", "production")
    monkeypatch.setattr(config.settings, "jwt_secret", "change-me-before-deploy")
    with pytest.raises(RuntimeError):
        config.validate_settings()

    monkeypatch.setattr(config.settings, "environment", "development")
    config.validate_settings()  # insecure secret is tolerated for local SQLite only

    monkeypatch.setattr(config.settings, "database_url", "postgresql://u:p@db.example/app")
    monkeypatch.setattr(config.settings, "jwt_secret", "a" * 48)
    monkeypatch.setattr(config.settings, "cors_origins", "*")
    monkeypatch.setattr(config.settings, "environment", "production")
    with pytest.raises(RuntimeError):
        config.validate_settings()


def test_code_execution_limits_and_disabled_switch(monkeypatch):
    monkeypatch.setattr(config.settings, "code_timeout_seconds", 1)
    result = run_code("python", "while True: pass")
    assert result["exit_code"] == 124
    assert "timed out" in result["stderr"].lower()

    result = run_code("python", "import os; print(os.environ.get('JWT_SECRET'))")
    assert "None" in result["stdout"]

    with TestClient(app) as client:
        session_id, mentor, _, _ = _mentor_session(client)
        monkeypatch.setattr(config.settings, "code_execution_enabled", False)
        response = client.post(
            f"/api/sessions/{session_id}/run",
            headers=auth(mentor),
            json={"language": "python", "code": "print(1)"},
        )
        assert response.status_code == 503


def test_whiteboard_rejects_malformed_payloads_without_crashing():
    with TestClient(app) as client:
        session_id, mentor, _, _ = _mentor_session(client)
        with client.websocket_connect(f"/ws/session/{session_id}?token={mentor}") as ws:
            assert ws.receive_json()["type"] == "init"
            ws.send_json(
                {"type": "whiteboard", "event_type": "stroke", "payload": {"points": "bad"}}
            )
            error = ws.receive_json()
            assert error["type"] == "error"
            ws.send_json({"type": "cursor", "position": {"lineNumber": "abc"}})
            ws.send_json({"type": "whiteboard", "event_type": "stroke", "payload": {"points": [[1, 2], [3, 4]]}})
        board = client.get(f"/api/sessions/{session_id}/whiteboard", headers=auth(mentor))
        assert board.status_code == 200
        assert board.json()[0]["payload"] == {"points": [[1.0, 2.0], [3.0, 4.0]]}


def test_concurrent_slot_booking_has_one_winner():
    with TestClient(app) as client:
        _, mentor = account(client, "mentor")
        mentor_id = client.get("/api/me", headers=auth(mentor)).json()["id"]
        students = [account(client, "student") for _ in range(5)]
        start = datetime.now(timezone.utc) + timedelta(hours=4)
        slot = client.post(
            "/api/me/availability",
            headers=auth(mentor),
            json={"starts_at": start.isoformat(), "ends_at": (start + timedelta(minutes=30)).isoformat()},
        )
        assert slot.status_code == 201
        slot_id = slot.json()["id"]

        def book(token: str) -> int:
            with TestClient(app) as worker:
                return worker.post(
                    "/api/sessions/create",
                    headers=auth(token),
                    json={"mentor_id": mentor_id, "slot_id": slot_id},
                ).status_code

        with ThreadPoolExecutor(max_workers=5) as pool:
            statuses = list(pool.map(lambda s: book(s[1]), students))
        assert statuses.count(201) == 1, statuses
        assert all(code in (201, 409) for code in statuses), statuses


def test_rate_limiting_blocks_bruteforce(monkeypatch):
    _reset_rate_limits()
    monkeypatch.setattr(config.settings, "rate_limit_enabled", True)
    monkeypatch.setattr(config.settings, "auth_rate_limit_per_minute", 3)
    with TestClient(app) as client:
        statuses = [
            client.post(
                "/api/auth/login",
                json={"email": "nobody@example.com", "password": "wrong-password"},
            ).status_code
            for _ in range(4)
        ]
    assert statuses[:3] == [401, 401, 401]
    assert statuses[3] == 429
    _reset_rate_limits()
