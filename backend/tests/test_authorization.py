from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import app


def _register(client: TestClient, role: str) -> str:
    response = client.post(
        "/api/auth/register",
        json={
            "email": f"{role}-{uuid4().hex}@example.com",
            "password": "long-enough-password",
            "role": role,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["access_token"]


def test_roles_schedule_and_privacy():
    with TestClient(app) as client:
        mentor = _register(client, "mentor")
        student = _register(client, "student")
        outsider = _register(client, "student")
        mentor_headers = {"Authorization": f"Bearer {mentor}"}
        student_headers = {"Authorization": f"Bearer {student}"}
        outsider_headers = {"Authorization": f"Bearer {outsider}"}

        assert (
            client.post("/api/sessions/create", headers=student_headers, json={}).status_code
            == 403
        )
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        created = client.post(
            "/api/sessions/create",
            headers=mentor_headers,
            json={"scheduled_at": future, "duration_minutes": 60},
        )
        assert created.status_code == 201
        session_id = created.json()["id"]
        assert (
            client.post(
                f"/api/sessions/join?session_id={session_id}", headers=student_headers
            ).status_code
            == 409
        )
        assert (
            client.get(f"/api/sessions/{session_id}", headers=outsider_headers).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/sessions/{session_id}/snapshots", headers=outsider_headers
            ).status_code
            == 404
        )
