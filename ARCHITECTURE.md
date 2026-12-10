# Architecture and data model

```mermaid
flowchart LR
  Browser[Next.js client: Monaco + WebRTC] <-->|REST / WebSocket| API[FastAPI]
  Browser <-->|WebRTC media| Peer[Other participant]
  API --> DB[(PostgreSQL / local SQLite)]
  API --> Users[JWT auth and roles]
```

```mermaid
erDiagram
  USERS ||--o{ SESSIONS : mentors
  USERS ||--o{ SESSIONS : students
  USERS ||--o{ MESSAGES : sends
  SESSIONS ||--o{ MESSAGES : contains
  USERS {
    int id PK
    string email UK
    string password_hash
    enum role
  }
  SESSIONS {
    int id PK
    int mentor_id FK
    int student_id FK
    enum status
    datetime scheduled_at
    datetime start_time
    int duration_minutes
    string language
    text code
  }
  MESSAGES {
    int id PK
    int session_id FK
    int sender_id FK
    string kind
    text message
    datetime timestamp
  }
```

REST endpoints live under `/api`; the realtime endpoint is `/ws/session/{session_id}` and handles persisted chat, last-write-wins code synchronization, cursor positions, language changes, and WebRTC offer/answer/ICE signaling. Browser media is peer-to-peer. The in-memory hub is for a single API process; Redis Pub/Sub is the planned scale-out path.
