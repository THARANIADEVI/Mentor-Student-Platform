# Mentor–Student Platform

Python-first API for one-on-one mentor/student sessions. The specification calls for a Next.js frontend; this repository starts with the FastAPI backend and includes a frontend workspace placeholder.

## Backend

```powershell
cd backend
Copy-Item .env.example .env
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e .
uvicorn app.main:app --reload --port 8000
```

OpenAPI docs: http://localhost:8000/docs. SQLite is used for local development. Set `DATABASE_URL` to a PostgreSQL connection string for deployment and set a unique `JWT_SECRET`. Configure `CORS_ORIGINS` for the frontend origin.

## API overview

- `POST /api/auth/register`, `POST /api/auth/login`, `GET /api/me`
- `POST /api/sessions/create`, `POST /api/sessions/join?session_id=…`, `POST /api/sessions/end?session_id=…`, `GET /api/sessions/{id}`
- `GET /api/sessions/{id}/messages`
- `WS /ws/session/{id}?token=…` events: `chat`, `code`, `offer`, `answer`, `ice`, `typing`

WebRTC media runs in the browser; WebSocket events carry signaling only. The current in-memory WebSocket room manager supports one API process. Use Redis Pub/Sub before running multiple workers. Supabase Auth, Redis, deployment, and the Next.js UI are follow-up integrations.
