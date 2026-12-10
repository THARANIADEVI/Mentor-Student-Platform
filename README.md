# Mentor–Student Coding Platform

A collaborative mentoring app with a Next.js/TypeScript frontend and FastAPI backend. Core features include role-based accounts, scheduled sessions, room-code invitations, Monaco live editing in JavaScript/Python, cursor updates, persistent session chat, WebRTC calls, camera/microphone controls, and screen sharing.

## Run locally

Backend (Python 3.11+):

```powershell
cd backend
Copy-Item .env.example .env
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[test]"
uvicorn app.main:app --reload --port 8000
```

Frontend (Node 20+):

```powershell
cd frontend
Copy-Item .env.local.example .env.local
npm ci
npm run dev
```

Open http://localhost:3000. API docs are at http://localhost:8000/docs. SQLite is the local default. For PostgreSQL, set `DATABASE_URL` and configure `CORS_ORIGINS` and a unique `JWT_SECRET` in the backend environment.

## Routes

- Auth: `POST /api/auth/register`, `POST /api/auth/login`, `GET /api/me`
- Sessions: `POST /api/sessions/create`, `POST /api/sessions/join`, `POST /api/sessions/end`, `GET /api/sessions`, `GET /api/sessions/{id}`
- Messages: `GET /api/sessions/{id}/messages`
- Realtime: `WS /ws/session/{id}?token=...` (chat, code, cursor, language, SDP/ICE)

## Checks

```powershell
cd backend
python -m pytest -q
cd ..\frontend
npm run build
```

WebRTC streams media directly between browsers. The included signaling and STUN setup supports development; production networks may require TURN. The in-memory WebSocket room manager is single-process; use shared Pub/Sub before horizontally scaling the API.
