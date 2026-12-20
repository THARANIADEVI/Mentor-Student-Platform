# Mentor–Student Coding Platform

A collaborative mentoring app with a Next.js/TypeScript frontend and FastAPI backend. Core features include role-based accounts, mentor discovery, availability booking, scheduled sessions, room-code invitations, Monaco live editing in JavaScript/Python, optional code execution, cursor updates, persistent session chat, WebRTC calls, camera/microphone controls, screen sharing, session goals/notes/resources/action items, whiteboard, reviews, direct messaging, and session export.

## Run locally

Backend (Python 3.11+):

```bash
cd backend
cp .env.example .env
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\Activate.ps1
pip install -e ".[test]"
uvicorn app.main:app --reload --port 8000
```

Frontend (Node 20+):

```bash
cd frontend
cp .env.local.example .env.local
npm ci
npm run dev
```

Open http://localhost:3000. API docs are at http://localhost:8000/docs. SQLite (`sqlite:///./mentor_platform.db`) is the local default and uses WAL mode with a 30s busy timeout. For PostgreSQL/Supabase, set `DATABASE_URL`; see the commented example in `backend/.env.example`.

## Configuration and secure defaults

All backend settings are environment variables (see [`backend/.env.example`](backend/.env.example)):

| Variable | Default | Notes |
| --- | --- | --- |
| `DATABASE_URL` | `sqlite:///./mentor_platform.db` | Postgres URLs are normalized and credentials URL-encoded. |
| `JWT_SECRET` | insecure placeholder | Required for non-SQLite deployments; must be at least 32 characters. Minimum length and non-default values are also enforced when `ENVIRONMENT=production`. |
| `JWT_ALGORITHM` | `HS256` | Limited to HMAC algorithms (`HS256`/`HS384`/`HS512`). Auth uses `PyJWT` (replaced `python-jose`). |
| `ACCESS_TOKEN_MINUTES` | `720` | |
| `CORS_ORIGINS` | `http://localhost:3000` | Comma-separated explicit origins. Wildcard is rejected in production and credentials are disabled for wildcard. |
| `ENVIRONMENT` | `development` | Set to `production` on deployments. |
| `CODE_EXECUTION_ENABLED` | `false` | Remote code execution is opt-in. |
| `CODE_TIMEOUT_SECONDS`, `CODE_MAX_CHARS`, `CODE_MEMORY_LIMIT_MB` | `5`, `20000`, `512` | Applies CPU/address-space (Python)/file-size/open-file limits, Node heap cap, process-group kill on timeout, and sanitized temp environment. |
| `CODE_RUN_UID` | unset | Optional unprivileged UID when the API runs as root (POSIX). |
| `RATE_LIMIT_ENABLED`, `AUTH_RATE_LIMIT_PER_MINUTE`, `REGISTER_RATE_LIMIT_PER_MINUTE`, `CODE_RUN_RATE_LIMIT_PER_MINUTE` | `true`, `20`, `10`, `20` | In-process per-IP limits for login, registration, and code runs. |
| `WS_MESSAGES_PER_10S` | `400` | Per-connection WebSocket message budget; excess closes with code `4429`. |
| `MAX_REQUEST_BYTES` | `1000000` | Rejects oversized HTTP bodies (413) and WebSocket frames (1009). |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT` | `20`, `40`, `10` | When unset, SQLite uses 40/100 to absorb concurrent dev/load testing while Postgres keeps conservative 10/20 defaults. |

Security fixes and hardening included in this revision:

- **Authentication/authorization:** explicit `exp`/`sub` token requirements, algorithm allow-list, fail-closed `validate_settings()` on startup, role checks on mentor-only and student-only endpoints, participant checks on every session resource (closing IDOR paths), mentor-only review/availability lookups, and student self-booking enforced.
- **Concurrency correctness:** atomic conditional `UPDATE` claims for availability-slot booking and session join, with tests proving only one winner under races; ended/cancelled sessions cannot be joined or edited.
- **Input validation:** whitespace-only titles/notes/messages rejected, field length limits on all schemas, URL scheme validation for avatars/resources, and strict whiteboard payload normalization.
- **Abuse protection:** rate limiting (returns `429` with `Retry-After`), request-size limits, bounded WebSocket queues with slow-client eviction, per-connection WebSocket rate limits, and a two-second-per-send removal of dead sockets.
- **Transport/browser hardening:** security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`, `Cross-Origin-Opener-Policy`, HSTS behind HTTPS, `Cache-Control: no-store` for API), credentialed CORS only for explicit origins, and matching headers plus `poweredByHeader: false` in `next.config.js`.
- **Code execution:** disabled by default and documented as not a security sandbox. Resource limits, process-group termination, and a minimal environment are applied when enabled.
- **Dependencies:** `python-jose`/`ecdsa` removed in favor of `PyJWT>=2.10`; frontend dependencies updated (`next` 15.5.31, unused `socket.io-client` removed) with `postcss` overridden to a patched release.

> **Code execution warning:** `CODE_EXECUTION_ENABLED=true` runs arbitrary user code with the API process's privileges. The resource limits are not isolation. Use a dedicated container or an external sandboxed runner for untrusted production use.

## Database (Supabase Postgres)

- **New Supabase project:** run [`supabase/full_schema.sql`](supabase/full_schema.sql) in the SQL Editor. It creates all 14 tables, indexes, the `updated_at` trigger, helper functions, RLS policies, and realtime publication entries.
- **Existing/older project:** run [`supabase/upgrade_existing.sql`](supabase/upgrade_existing.sql). It is additive and idempotent and upgrades the original 4-table schema (or a partially upgraded one) to the full model, including missing profile/scheduling columns, enum-to-varchar alignment, and RLS policies.
- `DATABASE_URL` may be the Supabase connection pooler URL with a raw password (for example containing `@`); `backend/app/database.py` normalizes and URL-encodes the credentials.
- `backend/tests/test_schema_sql.py` checks that every SQLAlchemy model column is provisioned by both SQL scripts, so schema drift is caught by `pytest`.

## Deployment

- **Frontend (Vercel):** set `NEXT_PUBLIC_API_URL` to the deployed Render API origin (for example `https://mentor-student-platform-api.onrender.com`) in Production, then redeploy.
- **Backend (Render):** the blueprint in [`render.yaml`](render.yaml) starts `uvicorn app.main:app` from `backend/`, sets `ENVIRONMENT=production`, and health-checks `/api/health`. Set `DATABASE_URL` (Supabase Postgres URL), `JWT_SECRET` (generated by the blueprint), and `CORS_ORIGINS` (comma-separated origins including the Vercel production domain and `http://localhost:3000`) in the Render service environment. Code execution stays disabled unless you explicitly set `CODE_EXECUTION_ENABLED=true`.
- If the API sits behind a reverse proxy, configure Uvicorn's proxy headers (`FORWARDED_ALLOW_IPS`) so rate limiting sees client IPs. In-process rate limits and the in-memory WebSocket hub are per worker; horizontal scaling needs shared storage (for example Redis) for rate limits and Pub/Sub for WebSocket fan-out.

## Routes

- Auth/Profile: `POST /api/auth/register`, `POST /api/auth/login`, `GET/PUT /api/me`, `GET /api/users/students` (mentors only)
- Discovery: `GET /api/mentors`, `GET /api/mentors/{id}`, `GET /api/mentors/{id}/availability`, `GET /api/mentors/{id}/reviews`, `GET /api/mentors/{id}/packages`
- Availability/Packages: `POST/DELETE /api/me/availability/{id}`, `POST /api/me/packages`, `DELETE /api/me/packages/{id}`
- Sessions: `POST /api/sessions/create`, `POST /api/sessions/join`, `POST /api/sessions/end`, `POST /api/sessions/{id}/cancel`, `PATCH /api/sessions/{id}`, `GET /api/sessions`, `GET /api/sessions/{id}`, `GET /api/sessions/{id}/export`
- Session workspace: messages, notes, goals, action-items, resources, snapshots, whiteboard, run, reviews
- Direct messages: `GET /api/conversations`, `GET /api/messages?partner_id=`, `POST /api/messages`
- Realtime: `WS /ws/session/{id}?token=...` (chat, code, cursor, language, whiteboard, SDP/ICE, snapshot)

## Checks and test results

Run these from the repository root after installing dependencies:

```bash
cd backend
python -m pytest -q          # 19 passed
ruff check app tests scripts # All checks passed
pip-audit -r requirements.txt # No known vulnerabilities found (pip install pip-audit)
pip-audit                    # No known vulnerabilities found in the venv

cd ../frontend
npm run lint                 # clean
npm run build                # production build succeeds
npm audit --audit-level=moderate # found 0 vulnerabilities
```

`backend/tests/test_security.py` covers security headers/CORS, missing/tampered/unsigned JWTs, oversized requests, role and IDOR boundaries, cancelled-session guards, whitespace/length validation, fail-closed production settings, code-execution disabled switch/timeout/environment isolation, malformed whiteboard payloads, concurrent slot booking (one winner), and login rate limiting. `backend/tests/test_authorization.py`, `test_workflows.py`, `test_extended_features.py`, and `test_schema_sql.py` cover the remaining flows and schema drift.

### Load, stress and WebSocket checks

`backend/scripts/load_test.py` registers throwaway accounts, so run it only against a disposable database. Start a local API (rate limits disabled for the benchmark) and run the modes:

```bash
cd backend
DATABASE_URL=sqlite:////tmp/load.db \
JWT_SECRET=load-test-secret-0123456789abcdef0123456789 \
RATE_LIMIT_ENABLED=false \
uvicorn app.main:app --host 127.0.0.1 --port 8765 --workers 1

# in another shell
.venv/bin/python scripts/load_test.py --mode all --base-url http://127.0.0.1:8765
# individual modes: --mode load | stress | ws
```

Latest results on the development machine (16 logical CPUs, Python 3.15.3, single Uvicorn worker, SQLite with the default pool override):

| Check | Result |
| --- | --- |
| Load: 100 concurrent students for 10s | 1,938 requests, 178 rps, **0 errors (0.00%)**, p50 349 ms, p95 1,631 ms, p99 2,599 ms |
| Stress ramp (default ceiling 80 workers, 10→80) | 10: 440 rps, p95 38 ms; 20: 452 rps, p95 69 ms; 40: 381 rps, p95 293 ms; 80: 187 rps, p95 1,226 ms; **0 errors at every level** |
| Stress beyond default (`--max-workers 160`) | 160 workers: 115 rps, p95 4,568 ms, 0 errors — script stops and reports degradation above the 3s p95 threshold, marking the single-worker/SQLite saturation knee |
| WebSocket fan-out: 40 clients × 10 messages | Expected 15,600 / received 15,600 chat frames, 0 errors, 0.41s |

The default `--mode all` invocation therefore exits successfully; pass `--max-workers 160` (or higher) to find where a deployment saturates. Multi-worker Uvicorn plus PostgreSQL raises the HTTP ceiling, but remember the in-memory WebSocket hub and rate limiter are per process.

## Known limitations

- WebRTC streams media directly between browsers; the included signaling and STUN setup supports development, and production networks may require TURN.
- The in-memory rate limiter and WebSocket room manager are single-process; use a shared store/Pub/Sub before horizontally scaling the API.
- Auth tokens are stored in `localStorage` by the frontend; for stricter XSS posture, migrate to httpOnly cookies with CSRF protection.
- Code execution is intentionally limited (not sandboxed) and disabled by default.
