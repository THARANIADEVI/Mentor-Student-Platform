# Next.js frontend

Next.js (App Router), TypeScript, Tailwind CSS and Monaco Editor. The backend exposes FastAPI native WebSockets at `/ws/session/{id}`, so the browser uses the native `WebSocket` API (no Socket.io client is bundled).

## Run locally

```bash
cp .env.local.example .env.local   # set NEXT_PUBLIC_API_URL if not http://localhost:8000
npm ci
npm run dev
```

Open http://localhost:3000.

## Checks

```bash
npm run lint
npm run build
npm audit
```

`next.config.js` pins the tracing root to this directory and adds security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`).
