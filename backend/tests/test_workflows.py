from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import app


def test_auth_session_chat_and_collaboration():
    with TestClient(app) as client:
        suffix = "case-" + uuid4().hex

        def register(role: str) -> str:
            response = client.post(
                "/api/auth/register",
                json={
                    "email": f"{suffix}-{role}@example.com",
                    "password": "safe-password-123",
                    "role": role,
                },
            )
            assert response.status_code == 201
            return response.json()["access_token"]

        mentor, student = register("mentor"), register("student")
        mentor_headers = {"Authorization": f"Bearer {mentor}"}
        student_headers = {"Authorization": f"Bearer {student}"}

        assert client.get("/api/me", headers=mentor_headers).json()["role"] == "mentor"
        created = client.post(
            "/api/sessions/create", headers=mentor_headers, json={"duration_minutes": 30}
        )
        assert created.status_code == 201
        session_id = created.json()["id"]
        assert (
            client.post(
                f"/api/sessions/join?session_id={session_id}", headers=student_headers
            ).status_code
            == 200
        )
        with client.websocket_connect(f"/ws/session/{session_id}?token={mentor}") as ws:
            assert ws.receive_json()["type"] == "init"
            ws.send_json({"type": "code", "code": "print(42)"})
            ws.send_json({"type": "language", "language": "python"})
            ws.send_json({"type": "snapshot"})
            assert ws.receive_json()["type"] == "snapshot_saved"
            ws.send_json({"type": "chat", "message": "hello"})
        room = client.get(f"/api/sessions/{session_id}", headers=mentor_headers).json()
        assert room["code"] == "print(42)" and room["language"] == "python"
        messages = client.get(
            f"/api/sessions/{session_id}/messages", headers=mentor_headers
        ).json()
        assert any(m["message"] == "hello" for m in messages)
        snapshots = client.get(
            f"/api/sessions/{session_id}/snapshots", headers=mentor_headers
        ).json()
        assert (
            snapshots
            and snapshots[0]["code"] == "print(42)"
            and snapshots[0]["language"] == "python"
        )
        assert (
            client.post(
                f"/api/sessions/end?session_id={session_id}", headers=mentor_headers
            ).json()["status"]
            == "ended"
        )
