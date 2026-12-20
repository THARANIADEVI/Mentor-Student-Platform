import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import jwt
from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, or_, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as SATimeoutError
from sqlalchemy.orm import Session

from .auth import check_password, current_user, hash_password, make_token
from .config import settings, validate_settings
from .database import Base, engine, get_db
from .models import (
    AvailabilitySlot,
    CodeRun,
    CodeSnapshot,
    DirectMessage,
    Goal,
    GoalStatus,
    MentorPackage,
    MentorSession,
    Message,
    Resource,
    Review,
    Role,
    SessionActionItem,
    SessionNote,
    SessionStatus,
    User,
    WhiteboardEvent,
)

try:  # POSIX only
    import resource as _resource
except ImportError:  # pragma: no cover - Windows
    _resource = None

logger = logging.getLogger("mentor_platform")
validate_settings()

Base.metadata.create_all(bind=engine)

app = FastAPI(
    title="Mentor Student Platform API",
    version="2.0.1",
    description="1-on-1 mentoring with live code, WebRTC, chat, discovery, goals and reviews.",
    openapi_url="/api/openapi.json",
)

cors_origins = [x.strip() for x in settings.cors_origins.split(",") if x.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    # Credentialed CORS with a wildcard origin is unsafe and invalid in browsers.
    allow_credentials="*" not in cors_origins,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.exception_handler(SATimeoutError)
async def _db_pool_timeout(_request: Request, _exc: Exception):
    logger.warning("Database connection pool exhausted: %s", engine.pool.status())
    return JSONResponse(
        {"detail": "Server is busy. Please retry shortly."},
        status_code=503,
        headers={"Retry-After": "1"},
    )


@app.exception_handler(OperationalError)
async def _db_operational_error(_request: Request, _exc: Exception):
    logger.exception("Database operational error")
    return JSONResponse(
        {"detail": "Database temporarily unavailable. Please retry."},
        status_code=503,
        headers={"Retry-After": "1"},
    )


# ---------------------------------------------------------------------------
# Abuse protection, request limits and security headers
# ---------------------------------------------------------------------------

_rate_lock = threading.Lock()
_rate_windows: dict[str, deque[float]] = defaultdict(deque)


def _rate_limited(bucket: str, limit: int, window_seconds: float = 60.0) -> bool:
    now = time.monotonic()
    with _rate_lock:
        entries = _rate_windows[bucket]
        while entries and entries[0] <= now - window_seconds:
            entries.popleft()
        if len(entries) >= limit:
            return True
        entries.append(now)
        if len(_rate_windows) > 10000:
            for key in [k for k, v in _rate_windows.items() if not v]:
                _rate_windows.pop(key, None)
        return False


def _reset_rate_limits() -> None:
    with _rate_lock:
        _rate_windows.clear()


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@app.middleware("http")
async def security_and_limits(request: Request, call_next):
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > settings.max_request_bytes:
                return JSONResponse({"detail": "Request body too large"}, status_code=413)
        except ValueError:
            return JSONResponse({"detail": "Invalid Content-Length"}, status_code=400)

    if settings.rate_limit_enabled:
        ip = _client_ip(request)
        path = request.url.path
        if path == "/api/auth/register":
            limit = settings.register_rate_limit_per_minute
        elif path == "/api/auth/login":
            limit = settings.auth_rate_limit_per_minute
        elif path.startswith("/api/sessions/") and path.endswith("/run"):
            limit = settings.code_run_rate_limit_per_minute
        else:
            limit = None
        if limit and _rate_limited(f"{ip}:{path}", limit):
            return JSONResponse(
                {"detail": "Too many requests. Please try again later."},
                status_code=429,
                headers={"Retry-After": "60"},
            )

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(self), microphone=(self), display-capture=(self)"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    if request.url.scheme == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class Register(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    role: Role
    full_name: str | None = None


class Login(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class ProfileUpdate(BaseModel):
    full_name: str | None = Field(default=None, max_length=120)
    headline: str | None = Field(default=None, max_length=200)
    bio: str | None = Field(default=None, max_length=5000)
    skills: str | None = Field(default=None, max_length=2000)
    avatar_url: str | None = Field(default=None, max_length=500)
    timezone: str | None = Field(default=None, max_length=80)
    hourly_rate: int | None = Field(default=None, ge=0, le=10000)
    is_available: bool | None = None


class AvailabilityCreate(BaseModel):
    starts_at: datetime
    ends_at: datetime


class SessionCreate(BaseModel):
    student_id: int | None = None
    mentor_id: int | None = None
    slot_id: int | None = None
    title: str | None = Field(default=None, max_length=200)
    agenda: str | None = Field(default=None, max_length=5000)
    scheduled_at: datetime | None = None
    duration_minutes: int = Field(default=60, ge=15, le=240)


class SessionUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    agenda: str | None = Field(default=None, max_length=5000)
    scheduled_at: datetime | None = None
    duration_minutes: int | None = Field(default=None, ge=15, le=240)


class JoinRequest(BaseModel):
    session_id: int


class ReviewCreate(BaseModel):
    rating: int = Field(ge=1, le=5)
    comment: str | None = Field(default=None, max_length=4000)


class GoalCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    due_at: datetime | None = None


class GoalUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    status: GoalStatus | None = None
    due_at: datetime | None = None


class NoteCreate(BaseModel):
    content: str = Field(min_length=1, max_length=10000)


class ActionItemCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class ActionItemUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    is_done: bool | None = None


class PackageCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=5000)
    sessions_count: int = Field(default=4, ge=1, le=100)
    session_minutes: int = Field(default=60, ge=15, le=240)
    price_cents: int = Field(default=0, ge=0)
    currency: str = Field(default="USD", max_length=10)
    active: bool = True


class ResourceCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    url: str = Field(min_length=1, max_length=1000)
    description: str | None = Field(default=None, max_length=5000)


class DirectMessageCreate(BaseModel):
    recipient_id: int
    message: str = Field(min_length=1, max_length=5000)


class RunCreate(BaseModel):
    language: Literal["javascript", "python"]
    code: str = Field(default="", max_length=20000)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def enum_value(value) -> str:
    return value.value if hasattr(value, "value") else str(value)


def clean_text(value: str | None, label: str, max_length: int) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise HTTPException(422, f"{label} is required")
    return cleaned[:max_length]


def clean_optional(value: str | None, max_length: int) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()[:max_length]
    return cleaned or None


def clamp_int(value, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def mentor_stats(db: Session, ids: list[int]) -> dict[int, tuple[float | None, int, int]]:
    """Batch rating/session counters for a list of mentor IDs (avoids N+1)."""
    if not ids:
        return {}
    stats: dict[int, list] = {uid: [None, 0, 0] for uid in ids}
    for uid, avg, count in (
        db.query(Review.reviewee_id, func.avg(Review.rating), func.count(Review.id))
        .filter(Review.reviewee_id.in_(ids))
        .group_by(Review.reviewee_id)
        .all()
    ):
        stats[uid][0] = avg
        stats[uid][1] = count
    for uid, count in (
        db.query(MentorSession.mentor_id, func.count(MentorSession.id))
        .filter(
            MentorSession.mentor_id.in_(ids),
            MentorSession.status == SessionStatus.ended.value,
        )
        .group_by(MentorSession.mentor_id)
        .all()
    ):
        stats[uid][2] = count
    return {
        uid: (
            round(float(values[0]), 2) if values[0] is not None else None,
            int(values[1] or 0),
            int(values[2] or 0),
        )
        for uid, values in stats.items()
    }


def user_out(
    user: User,
    db: Session | None = None,
    stats: tuple[float | None, int, int] | None = None,
) -> dict:
    data = {
        "id": user.id,
        "email": user.email,
        "role": enum_value(user.role),
        "full_name": user.full_name,
        "headline": user.headline,
        "bio": user.bio,
        "skills": user.skills,
        "avatar_url": user.avatar_url,
        "timezone": user.timezone,
        "hourly_rate": user.hourly_rate,
        "is_available": user.is_available,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }
    if enum_value(user.role) == Role.mentor.value and (stats is not None or db is not None):
        if stats is None:
            stats = mentor_stats(db, [user.id]).get(user.id, (None, 0, 0))
        data["rating"], data["review_count"], data["sessions_completed"] = stats
    return data


def session_out(session: MentorSession, include_code: bool = False) -> dict:
    data = {
        "id": session.id,
        "mentor_id": session.mentor_id,
        "student_id": session.student_id,
        "slot_id": session.slot_id,
        "title": session.title,
        "agenda": session.agenda,
        "status": enum_value(session.status),
        "start_time": session.start_time,
        "scheduled_at": session.scheduled_at,
        "ended_at": session.ended_at,
        "cancelled_at": session.cancelled_at,
        "duration_minutes": session.duration_minutes,
        "language": session.language,
        "created_at": session.created_at,
    }
    if include_code:
        data["code"] = session.code
    return data


def participant(session: MentorSession | None, user: User) -> MentorSession:
    if not session or user.id not in (session.mentor_id, session.student_id):
        raise HTTPException(404, "Session not found")
    return session


def auto_end(session: MentorSession, db: Session) -> None:
    if session.status != SessionStatus.active.value or not session.start_time:
        return
    started = as_utc(session.start_time)
    if started and started.timestamp() + session.duration_minutes * 60 <= datetime.now(timezone.utc).timestamp():
        session.status = SessionStatus.ended.value
        session.ended_at = datetime.now(timezone.utc)
        db.add(Message(session_id=session.id, sender_id=None, message="Session ended", kind="system"))
        db.commit()


def require_future(value: datetime, label: str = "Time") -> datetime:
    value = as_utc(value)
    if not value or value.timestamp() < datetime.now(timezone.utc).timestamp() - 60:
        raise HTTPException(422, f"{label} must be in the future")
    return value


def _apply_code_limits(
    timeout_seconds: int, memory_mb: int, run_uid: int | None, limit_address_space: bool
):
    """Return a preexec_fn applying POSIX resource limits (runs in the child)."""

    def apply_limits() -> None:
        if _resource is not None:
            memory = max(64, memory_mb) * 1024 * 1024
            cpu = max(1, int(timeout_seconds))
            limits = [
                (_resource.RLIMIT_CPU, (cpu, cpu + 1)),
                (_resource.RLIMIT_FSIZE, (1_000_000, 1_000_000)),
                (_resource.RLIMIT_CORE, (0, 0)),
                (_resource.RLIMIT_NOFILE, (64, 64)),
            ]
            # Node reserves several GB of virtual address space for V8 while
            # using far less resident memory, so cap its heap via a CLI flag
            # instead of RLIMIT_AS.
            if limit_address_space:
                limits.append((_resource.RLIMIT_AS, (memory, memory)))
            for kind, value in limits:
                try:
                    _resource.setrlimit(kind, value)
                except (ValueError, OSError):
                    pass
        if run_uid is not None and hasattr(os, "geteuid") and os.geteuid() == 0:
            try:
                os.setgid(run_uid)
                os.setuid(run_uid)
            except OSError:
                pass

    return apply_limits


def run_code(language: str, code: str) -> dict:
    """Run user code with resource limits.

    This is not a security sandbox: the child still runs as the API user and
    can read files the API process can read. Keep ``CODE_EXECUTION_ENABLED``
    off in production unless the API runs inside a dedicated container or an
    isolated execution service.
    """
    if not settings.code_execution_enabled:
        raise HTTPException(503, "Code execution is disabled on this server")
    if not code.strip():
        raise HTTPException(422, "Code is required")
    if len(code) > settings.code_max_chars:
        raise HTTPException(422, f"Code exceeds {settings.code_max_chars} characters")

    started = time.perf_counter()
    suffix = ".py" if language == "python" else ".js"
    timeout_seconds = max(1, settings.code_timeout_seconds)
    posix = os.name == "posix"

    def clip(text: str) -> str:
        return text[-20000:] if len(text) > 20000 else text

    with tempfile.TemporaryDirectory(prefix="mentor-run-") as tmp:
        if posix and settings.code_run_uid is not None:
            os.chmod(tmp, 0o777)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": tmp,
            "TMP": tmp,
            "TEMP": tmp,
            "TMPDIR": tmp,
        }
        if os.environ.get("SYSTEMROOT"):
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

        program = Path(tmp) / f"program{suffix}"
        program.write_text(code, encoding="utf-8")
        if language == "python":
            command = [sys.executable, str(program)]
        else:
            heap_mb = max(64, settings.code_memory_limit_mb)
            command = ["node", f"--max-old-space-size={heap_mb}", str(program)]
        popen_kwargs: dict = {
            "cwd": tmp,
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "errors": "replace",
        }
        if posix:
            popen_kwargs["start_new_session"] = True
            popen_kwargs["preexec_fn"] = _apply_code_limits(
                timeout_seconds,
                settings.code_memory_limit_mb,
                settings.code_run_uid,
                limit_address_space=(language == "python"),
            )
        try:
            proc = subprocess.Popen(command, **popen_kwargs)
        except FileNotFoundError:
            raise HTTPException(503, f"{language.title()} runtime is not installed") from None

        try:
            stdout, stderr = proc.communicate(timeout=timeout_seconds)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            if posix:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    proc.kill()
            else:
                proc.kill()
            stdout, stderr = proc.communicate()
            stderr = (stderr or "") + f"\nExecution timed out after {timeout_seconds}s"
            exit_code = 124
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    return {
        "stdout": clip(stdout or ""),
        "stderr": clip(stderr or ""),
        "exit_code": exit_code,
        "duration_ms": int((time.perf_counter() - started) * 1000),
    }


# ---------------------------------------------------------------------------
# Realtime hub
# ---------------------------------------------------------------------------


class Connection:
    """A room member with a single ordered sender task.

    Serializing sends per socket avoids concurrent ``send_json`` calls and
    lets broadcasts stay non-blocking: a slow client fills its bounded queue
    and is disconnected instead of stalling everyone else in the room.
    """

    def __init__(self, websocket: WebSocket, max_queue: int = 1024) -> None:
        self.websocket = websocket
        self.queue: asyncio.Queue[dict | None] = asyncio.Queue(maxsize=max_queue)
        self.closed = False
        self.sender_task: asyncio.Task | None = None

    def start(self) -> None:
        self.sender_task = asyncio.create_task(self._sender())

    async def _sender(self) -> None:
        try:
            while True:
                payload = await self.queue.get()
                if payload is None:
                    break
                await self.websocket.send_json(payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.closed = True
            logger.info("Realtime send failed; connection marked closed")

    def enqueue(self, payload: dict) -> bool:
        if self.closed:
            return False
        try:
            self.queue.put_nowait(payload)
        except asyncio.QueueFull:
            self.closed = True
            return False
        return True

    async def send(self, payload: dict) -> bool:
        if not self.enqueue(payload):
            await self.close(code=1013)
            return False
        return True

    async def close(self, code: int = 1000) -> None:
        self.closed = True
        task, self.sender_task = self.sender_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await self.websocket.close(code=code)
        except Exception:
            pass


class Hub:
    def __init__(self) -> None:
        self.rooms: dict[int, set[Connection]] = {}

    async def connect(
        self, room: int, websocket: WebSocket, init_payload: dict | None = None
    ) -> Connection:
        await websocket.accept()
        connection = Connection(websocket)
        if init_payload is not None:
            connection.enqueue(init_payload)
        self.rooms.setdefault(room, set()).add(connection)
        connection.start()
        return connection

    def disconnect(self, room: int, connection: Connection) -> None:
        self.rooms.get(room, set()).discard(connection)
        if not self.rooms.get(room):
            self.rooms.pop(room, None)

    async def broadcast(
        self, room: int, payload: dict, exclude: Connection | None = None
    ) -> None:
        for connection in tuple(self.rooms.get(room, set())):
            if connection is exclude:
                continue
            if not connection.enqueue(payload):
                logger.warning("Disconnecting slow realtime client in room %s", room)
                self.disconnect(room, connection)
                asyncio.create_task(connection.close(code=1013))


hub = Hub()


# ---------------------------------------------------------------------------
# Health and auth
# ---------------------------------------------------------------------------


@app.get("/api/health")
def health(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
        database = "ok"
    except Exception:
        database = "unavailable"
    return {"status": "ok", "version": "2.0.1", "database": database}


@app.post("/api/auth/register", status_code=201)
def register(data: Register, db: Session = Depends(get_db)):
    email = str(data.email).lower()
    if db.query(User).filter_by(email=email).first():
        raise HTTPException(409, "Email already registered")
    user = User(
        email=email,
        password_hash=hash_password(data.password),
        role=data.role.value,
        full_name=clean_optional(data.full_name, 120),
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Email already registered") from None
    db.refresh(user)
    return {
        "access_token": make_token(user),
        "token_type": "bearer",
        "user": user_out(user),
    }


@app.post("/api/auth/login")
def login(data: Login, db: Session = Depends(get_db)):
    user = db.query(User).filter_by(email=str(data.email).lower()).first()
    if not user or not check_password(data.password, user.password_hash):
        raise HTTPException(401, "Invalid email or password")
    return {
        "access_token": make_token(user),
        "token_type": "bearer",
        "user": user_out(user),
    }


@app.get("/api/me")
def me(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return user_out(user, db)


@app.put("/api/me/profile")
def update_profile(
    data: ProfileUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    if data.avatar_url is not None:
        avatar = data.avatar_url.strip()
        if avatar and not avatar.startswith(("http://", "https://")):
            raise HTTPException(422, "Avatar URL must start with http:// or https://")
        data.avatar_url = avatar or None
    for field in (
        "full_name",
        "headline",
        "bio",
        "skills",
        "avatar_url",
        "timezone",
        "hourly_rate",
        "is_available",
    ):
        value = getattr(data, field)
        if value is not None:
            setattr(user, field, value.strip() if isinstance(value, str) else value)
    if not user.timezone:
        user.timezone = "UTC"
    db.commit()
    db.refresh(user)
    return user_out(user, db)


@app.get("/api/users/students")
def students(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if enum_value(user.role) != Role.mentor.value:
        raise HTTPException(403, "Mentors only")
    return [user_out(x) for x in db.query(User).filter_by(role=Role.student.value).order_by(User.email).all()]


# ---------------------------------------------------------------------------
# Mentor discovery, availability and async messaging
# ---------------------------------------------------------------------------


@app.get("/api/mentors")
def mentors(
    q: str | None = None,
    skill: str | None = None,
    min_rating: float | None = Query(default=None, ge=0, le=5),
    available_only: bool = True,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    query = db.query(User).filter(User.role == Role.mentor.value)
    if available_only:
        query = query.filter(User.is_available.is_(True))
    if q:
        like = f"%{q.lower()}%"
        query = query.filter(
            or_(
                func.lower(func.coalesce(User.full_name, "")).like(like),
                func.lower(func.coalesce(User.headline, "")).like(like),
                func.lower(func.coalesce(User.bio, "")).like(like),
                func.lower(func.coalesce(User.skills, "")).like(like),
                func.lower(User.email).like(like),
            )
        )
    if skill:
        query = query.filter(func.lower(func.coalesce(User.skills, "")).like(f"%{skill.lower()}%"))

    rows = query.order_by(User.created_at.desc()).limit(500).all()
    stats = mentor_stats(db, [mentor.id for mentor in rows])
    results = []
    for mentor in rows:
        item = user_out(mentor, stats=stats.get(mentor.id, (None, 0, 0)))
        if min_rating and (item.get("rating") or 0) < min_rating:
            continue
        results.append(item)
    return results


@app.get("/api/mentors/{mentor_id}")
def mentor_detail(mentor_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    mentor = db.get(User, mentor_id)
    if not mentor or enum_value(mentor.role) != Role.mentor.value:
        raise HTTPException(404, "Mentor not found")
    detail = user_out(mentor, db)
    detail["reviews"] = [
        {
            "id": review.id,
            "rating": review.rating,
            "comment": review.comment,
            "created_at": review.created_at.isoformat(),
            "reviewer": {"id": review.reviewer_id},
        }
        for review in db.query(Review)
        .filter(Review.reviewee_id == mentor_id)
        .order_by(Review.created_at.desc())
        .limit(50)
        .all()
    ]
    detail["packages"] = [
        {
            "id": p.id,
            "name": p.name,
            "description": p.description,
            "sessions_count": p.sessions_count,
            "session_minutes": p.session_minutes,
            "price_cents": p.price_cents,
            "currency": p.currency,
        }
        for p in db.query(MentorPackage)
        .filter(MentorPackage.mentor_id == mentor_id, MentorPackage.active.is_(True))
        .order_by(MentorPackage.created_at.desc())
        .all()
    ]
    return detail


@app.get("/api/mentors/{mentor_id}/reviews")
def mentor_reviews(mentor_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    mentor = db.get(User, mentor_id)
    if not mentor or enum_value(mentor.role) != Role.mentor.value:
        raise HTTPException(404, "Mentor not found")
    return [
        {
            "id": review.id,
            "rating": review.rating,
            "comment": review.comment,
            "created_at": review.created_at.isoformat(),
        }
        for review in db.query(Review)
        .filter(Review.reviewee_id == mentor_id)
        .order_by(Review.created_at.desc())
        .all()
    ]


@app.get("/api/mentors/{mentor_id}/packages")
def mentor_packages(mentor_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    mentor = db.get(User, mentor_id)
    if not mentor or enum_value(mentor.role) != Role.mentor.value:
        raise HTTPException(404, "Mentor not found")
    return [{
        "id": p.id, "name": p.name, "description": p.description, "sessions_count": p.sessions_count,
        "session_minutes": p.session_minutes, "price_cents": p.price_cents, "currency": p.currency, "active": p.active
    } for p in db.query(MentorPackage).filter(MentorPackage.mentor_id == mentor_id, MentorPackage.active.is_(True)).order_by(MentorPackage.created_at.desc()).all()]


@app.post("/api/me/packages", status_code=201)
def create_package(data: PackageCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if enum_value(user.role) != Role.mentor.value:
        raise HTTPException(403, "Mentors only")
    currency = clean_text(data.currency, "Currency", 10).upper()
    if not currency.isalpha() or not (3 <= len(currency) <= 10):
        raise HTTPException(422, "Currency must be a 3-10 letter code")
    p = MentorPackage(
        mentor_id=user.id,
        name=clean_text(data.name, "Package name", 120),
        description=clean_optional(data.description, 5000),
        sessions_count=data.sessions_count,
        session_minutes=data.session_minutes,
        price_cents=data.price_cents,
        currency=currency,
        active=data.active,
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    return {
        "id": p.id, "name": p.name, "description": p.description,
        "sessions_count": p.sessions_count, "session_minutes": p.session_minutes,
        "price_cents": p.price_cents, "currency": p.currency, "active": p.active,
    }


@app.delete("/api/me/packages/{package_id}")
def delete_package(package_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = db.get(MentorPackage, package_id)
    if not p or p.mentor_id != user.id:
        raise HTTPException(404, "Package not found")
    db.delete(p)
    db.commit()
    return {"deleted": True}


@app.get("/api/mentors/{mentor_id}/availability")
def mentor_availability(
    mentor_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    mentor = db.get(User, mentor_id)
    if not mentor or enum_value(mentor.role) != Role.mentor.value:
        raise HTTPException(404, "Mentor not found")
    now = datetime.now(timezone.utc)
    slots = (
        db.query(AvailabilitySlot)
        .filter(
            AvailabilitySlot.mentor_id == mentor_id,
            AvailabilitySlot.is_booked.is_(False),
            AvailabilitySlot.starts_at > now,
        )
        .order_by(AvailabilitySlot.starts_at)
        .all()
    )
    return [
        {
            "id": slot.id,
            "starts_at": slot.starts_at,
            "ends_at": slot.ends_at,
            "duration_minutes": int(
                (as_utc(slot.ends_at) - as_utc(slot.starts_at)).total_seconds() / 60
            ),
        }
        for slot in slots
    ]


@app.post("/api/me/availability", status_code=201)
def add_availability(
    data: AvailabilityCreate, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    if enum_value(user.role) != Role.mentor.value:
        raise HTTPException(403, "Mentors only")
    starts = require_future(data.starts_at, "Start time")
    ends = as_utc(data.ends_at)
    if not ends or ends <= starts:
        raise HTTPException(422, "End time must be after start time")
    duration_seconds = (ends - starts).total_seconds()
    if duration_seconds < 15 * 60:
        raise HTTPException(422, "Slots must be at least 15 minutes")
    if duration_seconds > 12 * 60 * 60:
        raise HTTPException(422, "Slots cannot be longer than 12 hours")
    overlap = (
        db.query(AvailabilitySlot)
        .filter(
            AvailabilitySlot.mentor_id == user.id,
            AvailabilitySlot.starts_at < ends,
            AvailabilitySlot.ends_at > starts,
        )
        .first()
    )
    if overlap:
        raise HTTPException(409, "Slot overlaps an existing slot")
    slot = AvailabilitySlot(mentor_id=user.id, starts_at=starts, ends_at=ends)
    db.add(slot)
    db.commit()
    db.refresh(slot)
    return {"id": slot.id, "starts_at": slot.starts_at, "ends_at": slot.ends_at, "is_booked": False}


@app.delete("/api/me/availability/{slot_id}")
def delete_availability(slot_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    slot = db.get(AvailabilitySlot, slot_id)
    if not slot or slot.mentor_id != user.id:
        raise HTTPException(404, "Slot not found")
    if slot.is_booked:
        raise HTTPException(409, "Booked slots cannot be removed")
    db.delete(slot)
    db.commit()
    return {"deleted": True}


@app.get("/api/conversations")
def conversations(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.query(DirectMessage).filter(
        or_(DirectMessage.sender_id == user.id, DirectMessage.recipient_id == user.id)
    ).order_by(DirectMessage.created_at.desc()).all()
    partners: dict[int, dict] = {}
    for row in rows:
        partner_id = row.recipient_id if row.sender_id == user.id else row.sender_id
        if partner_id in partners:
            continue
        partner = db.get(User, partner_id)
        unread = (
            db.query(func.count(DirectMessage.id))
            .filter(
                DirectMessage.sender_id == partner_id,
                DirectMessage.recipient_id == user.id,
                DirectMessage.read_at.is_(None),
            )
            .scalar()
            or 0
        )
        partners[partner_id] = {
            "user": user_out(partner) if partner else None,
            "last_message": row.message,
            "last_at": row.created_at.isoformat(),
            "unread": unread,
        }
    return list(partners.values())


@app.get("/api/messages")
def direct_messages(
    partner_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(DirectMessage)
        .filter(
            or_(
                (DirectMessage.sender_id == user.id) & (DirectMessage.recipient_id == partner_id),
                (DirectMessage.sender_id == partner_id) & (DirectMessage.recipient_id == user.id),
            )
        )
        .order_by(DirectMessage.created_at)
        .all()
    )
    now = datetime.now(timezone.utc)
    changed = False
    for row in rows:
        if row.recipient_id == user.id and row.read_at is None:
            row.read_at = now
            changed = True
    if changed:
        db.commit()
    return [
        {
            "id": row.id,
            "sender_id": row.sender_id,
            "recipient_id": row.recipient_id,
            "message": row.message,
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


@app.post("/api/messages", status_code=201)
def send_direct_message(
    data: DirectMessageCreate, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    if data.recipient_id == user.id:
        raise HTTPException(422, "Choose another person")
    if not db.get(User, data.recipient_id):
        raise HTTPException(404, "Recipient not found")
    message = DirectMessage(
        sender_id=user.id,
        recipient_id=data.recipient_id,
        message=clean_text(data.message, "Message", 5000),
    )
    db.add(message)
    db.commit()
    db.refresh(message)
    return {
        "id": message.id,
        "sender_id": message.sender_id,
        "recipient_id": message.recipient_id,
        "message": message.message,
        "created_at": message.created_at.isoformat(),
    }


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


@app.post("/api/sessions/create", status_code=201)
def create_session(
    data: SessionCreate, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    role = enum_value(user.role)
    if role == Role.student.value and not data.mentor_id:
        raise HTTPException(403, "Students book mentors through an availability slot")
    mentor_id = data.mentor_id or user.id
    slot = None

    if role == Role.student.value:
        mentor = db.get(User, data.mentor_id)
        if not mentor or enum_value(mentor.role) != Role.mentor.value:
            raise HTTPException(404, "Mentor not found")
        if not data.slot_id:
            raise HTTPException(422, "Book an available time slot")
    else:
        if data.mentor_id and data.mentor_id != user.id:
            raise HTTPException(403, "Mentors can only create their own sessions")

    if role == Role.student.value:
        if data.student_id not in (None, user.id):
            raise HTTPException(403, "Students can only book for themselves")
        student_id: int | None = user.id
    else:
        student_id = data.student_id
        if student_id:
            student = db.get(User, student_id)
            if not student or enum_value(student.role) != Role.student.value:
                raise HTTPException(404, "Student not found")

    if data.slot_id:
        slot = db.get(AvailabilitySlot, data.slot_id)
        if not slot or slot.mentor_id != mentor_id:
            raise HTTPException(409, "Selected slot is unavailable")
        scheduled = require_future(slot.starts_at, "Slot time")
        duration = max(15, min(240, int((as_utc(slot.ends_at) - scheduled).total_seconds() / 60)))
        if slot.is_booked:
            raise HTTPException(409, "Selected slot is unavailable")
        # Atomic conditional claim prevents two students booking the same slot.
        claimed = (
            db.query(AvailabilitySlot)
            .filter(AvailabilitySlot.id == slot.id, AvailabilitySlot.is_booked.is_(False))
            .update({AvailabilitySlot.is_booked: True}, synchronize_session=False)
        )
        if claimed != 1:
            db.rollback()
            raise HTTPException(409, "Selected slot is unavailable")
    else:
        scheduled = require_future(data.scheduled_at, "Schedule") if data.scheduled_at else None
        duration = data.duration_minutes

    session = MentorSession(
        mentor_id=mentor_id,
        student_id=student_id,
        slot_id=slot.id if data.slot_id else None,
        title=(clean_optional(data.title, 200) or "1-on-1 mentoring session"),
        agenda=clean_optional(data.agenda, 5000),
        scheduled_at=scheduled,
        duration_minutes=duration,
    )
    db.add(session)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(session)
    mentor = db.get(User, mentor_id)
    db.add(
        Message(
            session_id=session.id,
            sender_id=None,
            message=f"Session created with {mentor.email if mentor else 'mentor'}",
            kind="system",
        )
    )
    db.commit()
    return session_out(session)


@app.get("/api/sessions")
def list_sessions(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = (
        db.query(MentorSession)
        .filter(
            or_(MentorSession.mentor_id == user.id, MentorSession.student_id == user.id)
        )
        .order_by(MentorSession.created_at.desc())
        .all()
    )
    for session in rows:
        auto_end(session, db)
    return [session_out(session) for session in rows]


@app.post("/api/sessions/join")
def join_session(
    session_id: int | None = None,
    payload: JoinRequest | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    sid = session_id or (payload.session_id if payload else None)
    if not sid:
        raise HTTPException(422, "session_id is required")
    session = db.get(MentorSession, sid)
    if not session:
        raise HTTPException(404, "Session not found")
    if enum_value(user.role) != Role.student.value:
        raise HTTPException(403, "Only students can join as student")
    if session.student_id not in (None, user.id):
        raise HTTPException(403, "Session is assigned to another student")
    auto_end(session, db)
    if session.status == SessionStatus.ended.value:
        raise HTTPException(409, "Session has ended")
    if session.status == SessionStatus.cancelled.value:
        raise HTTPException(409, "Session was cancelled")
    if session.scheduled_at:
        when = as_utc(session.scheduled_at)
        if when and when.timestamp() > datetime.now(timezone.utc).timestamp() + 60:
            raise HTTPException(409, "Session is not open yet")
    now = datetime.now(timezone.utc)
    # Atomic join: only one student can claim an unassigned session.
    claimed = (
        db.query(MentorSession)
        .filter(
            MentorSession.id == session.id,
            or_(MentorSession.student_id.is_(None), MentorSession.student_id == user.id),
            MentorSession.status.notin_(
                [SessionStatus.ended.value, SessionStatus.cancelled.value]
            ),
        )
        .update(
            {
                MentorSession.student_id: user.id,
                MentorSession.status: SessionStatus.active.value,
                MentorSession.start_time: func.coalesce(MentorSession.start_time, now),
            },
            synchronize_session=False,
        )
    )
    if claimed != 1:
        db.rollback()
        raise HTTPException(409, "Session is no longer available")
    db.commit()
    db.refresh(session)
    db.add(
        Message(
            session_id=session.id,
            sender_id=None,
            message=f"{user.email} joined the session",
            kind="system",
        )
    )
    db.commit()
    return session_out(session)


@app.post("/api/sessions/end")
def end_session(
    session_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    session = participant(db.get(MentorSession, session_id), user)
    if session.status == SessionStatus.cancelled.value:
        raise HTTPException(409, "Cancelled sessions cannot be ended")
    if session.status != SessionStatus.ended.value:
        session.status = SessionStatus.ended.value
        session.ended_at = datetime.now(timezone.utc)
        db.add(
            Message(session_id=session.id, sender_id=None, message="Session ended", kind="system")
        )
        db.commit()
    return session_out(session)


@app.get("/api/sessions/{session_id}")
def get_session(
    session_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    session = participant(db.get(MentorSession, session_id), user)
    auto_end(session, db)
    return session_out(session, True)


@app.patch("/api/sessions/{session_id}")
def update_session(
    session_id: int,
    data: SessionUpdate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    session = participant(db.get(MentorSession, session_id), user)
    if session.status in (SessionStatus.ended.value, SessionStatus.cancelled.value):
        raise HTTPException(409, "Ended or cancelled sessions cannot be edited")
    if data.title is not None:
        session.title = clean_optional(data.title, 200) or session.title
    if data.agenda is not None:
        session.agenda = clean_optional(data.agenda, 5000)
    if data.scheduled_at is not None:
        session.scheduled_at = require_future(data.scheduled_at, "Schedule")
    if data.duration_minutes is not None:
        session.duration_minutes = data.duration_minutes
    db.commit()
    db.refresh(session)
    return session_out(session)


@app.post("/api/sessions/{session_id}/cancel")
def cancel_session(session_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    session = participant(db.get(MentorSession, session_id), user)
    if session.status == SessionStatus.ended.value:
        raise HTTPException(409, "Session already ended")
    if session.status == SessionStatus.cancelled.value:
        return session_out(session)
    session.status = SessionStatus.cancelled.value
    session.cancelled_at = datetime.now(timezone.utc)
    if session.slot_id:
        slot = db.get(AvailabilitySlot, session.slot_id)
        if slot:
            slot.is_booked = False
    db.add(Message(session_id=session.id, sender_id=None, message="Session cancelled", kind="system"))
    db.commit()
    db.refresh(session)
    return session_out(session)


@app.post("/api/sessions/{session_id}/action-items", status_code=201)
def add_action_item(session_id: int, data: ActionItemCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    participant(db.get(MentorSession, session_id), user)
    item = SessionActionItem(
        session_id=session_id,
        owner_id=user.id,
        title=clean_text(data.title, "Title", 200),
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return {"id": item.id, "title": item.title, "is_done": item.is_done, "created_at": item.created_at.isoformat()}


@app.get("/api/sessions/{session_id}/action-items")
def list_action_items(session_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    participant(db.get(MentorSession, session_id), user)
    return [{"id": i.id, "title": i.title, "is_done": i.is_done, "created_at": i.created_at.isoformat()}
            for i in db.query(SessionActionItem).filter_by(session_id=session_id).order_by(SessionActionItem.created_at).all()]


@app.patch("/api/sessions/{session_id}/action-items/{item_id}")
def update_action_item(session_id: int, item_id: int, data: ActionItemUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    participant(db.get(MentorSession, session_id), user)
    item = db.get(SessionActionItem, item_id)
    if not item or item.session_id != session_id:
        raise HTTPException(404, "Action item not found")
    if data.title is not None:
        item.title = clean_text(data.title, "Title", 200)
    if data.is_done is not None:
        item.is_done = data.is_done
    db.commit()
    db.refresh(item)
    return {"id": item.id, "title": item.title, "is_done": item.is_done}


@app.get("/api/sessions/{session_id}/export")
def export_session(session_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    session = participant(db.get(MentorSession, session_id), user)
    msgs = db.query(Message).filter_by(session_id=session_id).order_by(Message.timestamp).all()
    notes = db.query(SessionNote).filter_by(session_id=session_id).order_by(SessionNote.created_at).all()
    goals = db.query(Goal).filter_by(session_id=session_id).order_by(Goal.created_at).all()
    actions = db.query(SessionActionItem).filter_by(session_id=session_id).order_by(SessionActionItem.created_at).all()
    resources = db.query(Resource).filter_by(session_id=session_id).order_by(Resource.created_at).all()
    runs = db.query(CodeRun).filter_by(session_id=session_id).order_by(CodeRun.created_at.desc()).limit(20).all()
    return {
        "session": session_out(session, True),
        "messages": [{"sender_id": m.sender_id, "kind": m.kind, "message": m.message, "timestamp": m.timestamp.isoformat()} for m in msgs],
        "notes": [{"content": n.content, "created_at": n.created_at.isoformat()} for n in notes],
        "goals": [{"title": g.title, "status": enum_value(g.status)} for g in goals],
        "action_items": [{"title": a.title, "is_done": a.is_done} for a in actions],
        "resources": [{"title": r.title, "url": r.url} for r in resources],
        "code_runs": [{"language": r.language, "stdout": r.stdout, "stderr": r.stderr, "exit_code": r.exit_code} for r in runs],
    }


@app.get("/api/sessions/{session_id}/messages")
def get_messages(
    session_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    participant(db.get(MentorSession, session_id), user)
    return [
        {
            "id": message.id,
            "sender_id": message.sender_id,
            "message": message.message,
            "kind": message.kind,
            "timestamp": message.timestamp.isoformat(),
        }
        for message in db.query(Message)
        .filter_by(session_id=session_id)
        .order_by(Message.timestamp)
        .all()
    ]


@app.get("/api/sessions/{session_id}/snapshots")
def get_snapshots(
    session_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    participant(db.get(MentorSession, session_id), user)
    return [
        {
            "id": snapshot.id,
            "author_id": snapshot.author_id,
            "code": snapshot.code,
            "language": snapshot.language,
            "created_at": snapshot.created_at.isoformat(),
        }
        for snapshot in db.query(CodeSnapshot)
        .filter_by(session_id=session_id)
        .order_by(CodeSnapshot.created_at.desc())
        .limit(50)
        .all()
    ]


@app.post("/api/sessions/{session_id}/run")
def run_session_code(
    session_id: int,
    data: RunCreate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    session = participant(db.get(MentorSession, session_id), user)
    auto_end(session, db)
    if session.status == SessionStatus.ended.value:
        raise HTTPException(409, "Session has ended")
    if session.status == SessionStatus.cancelled.value:
        raise HTTPException(409, "Session was cancelled")
    result = run_code(data.language, data.code)
    run = CodeRun(
        session_id=session_id,
        user_id=user.id,
        language=data.language,
        code=data.code,
        **result,
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return {"id": run.id, "created_at": run.created_at.isoformat(), **result}


@app.get("/api/sessions/{session_id}/runs")
def get_runs(
    session_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    participant(db.get(MentorSession, session_id), user)
    return [
        {
            "id": run.id,
            "language": run.language,
            "code": run.code,
            "stdout": run.stdout,
            "stderr": run.stderr,
            "exit_code": run.exit_code,
            "duration_ms": run.duration_ms,
            "created_at": run.created_at.isoformat(),
        }
        for run in db.query(CodeRun)
        .filter_by(session_id=session_id)
        .order_by(CodeRun.created_at.desc())
        .limit(50)
        .all()
    ]


@app.get("/api/sessions/{session_id}/goals")
def get_goals(
    session_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    participant(db.get(MentorSession, session_id), user)
    return [
        {
            "id": goal.id,
            "title": goal.title,
            "description": goal.description,
            "status": enum_value(goal.status),
            "due_at": goal.due_at,
            "created_at": goal.created_at.isoformat(),
        }
        for goal in db.query(Goal).filter_by(session_id=session_id).order_by(Goal.created_at).all()
    ]


@app.post("/api/sessions/{session_id}/goals", status_code=201)
def add_goal(
    session_id: int,
    data: GoalCreate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    participant(db.get(MentorSession, session_id), user)
    goal = Goal(
        session_id=session_id,
        owner_id=user.id,
        title=clean_text(data.title, "Title", 200),
        description=clean_optional(data.description, 5000),
        due_at=as_utc(data.due_at),
    )
    db.add(goal)
    db.commit()
    db.refresh(goal)
    return {
        "id": goal.id,
        "title": goal.title,
        "description": goal.description,
        "status": enum_value(goal.status),
        "due_at": goal.due_at,
        "created_at": goal.created_at.isoformat(),
    }


@app.patch("/api/sessions/{session_id}/goals/{goal_id}")
def update_goal(
    session_id: int,
    goal_id: int,
    data: GoalUpdate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    participant(db.get(MentorSession, session_id), user)
    goal = db.get(Goal, goal_id)
    if not goal or goal.session_id != session_id:
        raise HTTPException(404, "Goal not found")
    if data.title is not None:
        goal.title = clean_text(data.title, "Title", 200)
    if data.description is not None:
        goal.description = clean_optional(data.description, 5000)
    if data.status is not None:
        goal.status = data.status.value
    if data.due_at is not None:
        goal.due_at = as_utc(data.due_at)
    db.commit()
    db.refresh(goal)
    return {
        "id": goal.id,
        "title": goal.title,
        "description": goal.description,
        "status": enum_value(goal.status),
        "due_at": goal.due_at,
    }


@app.delete("/api/sessions/{session_id}/goals/{goal_id}")
def delete_goal(
    session_id: int,
    goal_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    participant(db.get(MentorSession, session_id), user)
    goal = db.get(Goal, goal_id)
    if not goal or goal.session_id != session_id:
        raise HTTPException(404, "Goal not found")
    db.delete(goal)
    db.commit()
    return {"deleted": True}


@app.get("/api/sessions/{session_id}/notes")
def get_notes(
    session_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    participant(db.get(MentorSession, session_id), user)
    return [
        {
            "id": note.id,
            "author_id": note.author_id,
            "content": note.content,
            "created_at": note.created_at.isoformat(),
        }
        for note in db.query(SessionNote)
        .filter_by(session_id=session_id)
        .order_by(SessionNote.created_at.desc())
        .all()
    ]


@app.post("/api/sessions/{session_id}/notes", status_code=201)
def add_note(
    session_id: int,
    data: NoteCreate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    participant(db.get(MentorSession, session_id), user)
    note = SessionNote(
        session_id=session_id,
        author_id=user.id,
        content=clean_text(data.content, "Note content", 10000),
    )
    db.add(note)
    db.commit()
    db.refresh(note)
    return {
        "id": note.id,
        "author_id": note.author_id,
        "content": note.content,
        "created_at": note.created_at.isoformat(),
    }


@app.get("/api/sessions/{session_id}/resources")
def get_resources(
    session_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    participant(db.get(MentorSession, session_id), user)
    return [
        {
            "id": resource.id,
            "title": resource.title,
            "url": resource.url,
            "description": resource.description,
            "created_at": resource.created_at.isoformat(),
        }
        for resource in db.query(Resource)
        .filter_by(session_id=session_id)
        .order_by(Resource.created_at.desc())
        .all()
    ]


@app.post("/api/sessions/{session_id}/resources", status_code=201)
def add_resource(
    session_id: int,
    data: ResourceCreate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    participant(db.get(MentorSession, session_id), user)
    url = data.url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(422, "Resource URL must start with http:// or https://")
    resource = Resource(
        session_id=session_id,
        author_id=user.id,
        title=clean_text(data.title, "Title", 200),
        url=url[:1000],
        description=clean_optional(data.description, 5000),
    )
    db.add(resource)
    db.commit()
    db.refresh(resource)
    return {
        "id": resource.id,
        "title": resource.title,
        "url": resource.url,
        "description": resource.description,
        "created_at": resource.created_at.isoformat(),
    }


def parse_whiteboard_payload(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def normalize_whiteboard_payload(raw) -> dict | None:
    """Validate and bound client whiteboard data. Returns None if invalid."""
    if not isinstance(raw, dict):
        return None
    points = raw.get("points")
    if points is None:
        return {}
    if not isinstance(points, list) or len(points) > 5000:
        return None
    clean_points = []
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            return None
        x, y = point
        if (
            isinstance(x, bool)
            or isinstance(y, bool)
            or not isinstance(x, (int, float))
            or not isinstance(y, (int, float))
        ):
            return None
        clean_points.append([round(float(x), 2), round(float(y), 2)])
    encoded = json.dumps({"points": clean_points})
    if len(encoded) > 50000:
        return None
    return {"points": clean_points}


@app.get("/api/sessions/{session_id}/whiteboard")
def get_whiteboard(
    session_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    participant(db.get(MentorSession, session_id), user)
    return [
        {
            "id": event.id,
            "event_type": event.event_type,
            "payload": parse_whiteboard_payload(event.payload),
            "created_at": event.created_at.isoformat(),
        }
        for event in db.query(WhiteboardEvent)
        .filter_by(session_id=session_id)
        .order_by(WhiteboardEvent.created_at)
        .limit(500)
        .all()
    ]


@app.post("/api/sessions/{session_id}/reviews", status_code=201)
def add_review(
    session_id: int,
    data: ReviewCreate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    session = participant(db.get(MentorSession, session_id), user)
    auto_end(session, db)
    if session.status != SessionStatus.ended.value:
        raise HTTPException(409, "Reviews are available after the session ends")
    if session.student_id is None:
        raise HTTPException(422, "No student attended this session")
    reviewee_id = session.mentor_id if user.id == session.student_id else session.student_id
    if user.id not in (session.mentor_id, session.student_id):
        raise HTTPException(404, "Session not found")
    existing = (
        db.query(Review)
        .filter_by(session_id=session_id, reviewer_id=user.id)
        .first()
    )
    if existing:
        raise HTTPException(409, "You already reviewed this session")
    review = Review(
        session_id=session_id,
        reviewer_id=user.id,
        reviewee_id=reviewee_id,
        rating=data.rating,
        comment=clean_optional(data.comment, 4000),
    )
    db.add(review)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "You already reviewed this session") from None
    db.refresh(review)
    return {
        "id": review.id,
        "rating": review.rating,
        "comment": review.comment,
        "reviewee_id": review.reviewee_id,
        "created_at": review.created_at.isoformat(),
    }


# ---------------------------------------------------------------------------
# Realtime session channel
# ---------------------------------------------------------------------------


@app.websocket("/ws/session/{session_id}")
async def session_ws(
    websocket: WebSocket,
    session_id: int,
    token: str = Query(...),
    db: Session = Depends(get_db),
):
    user = None
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "exp"]},
        )
        user = db.get(User, int(payload["sub"]))
        session = db.get(MentorSession, session_id)
        if not user or not session or user.id not in (session.mentor_id, session.student_id):
            await websocket.close(code=4403)
            return
        auto_end(session, db)
        if session.status == SessionStatus.ended.value:
            await websocket.close(code=4409)
            return
        if session.status == SessionStatus.cancelled.value:
            await websocket.close(code=4409)
            return
    except Exception:
        await websocket.close(code=4401)
        return

    connection = await hub.connect(
        session_id,
        websocket,
        {
            "type": "init",
            "code": session.code,
            "language": session.language,
            "user_id": user.id,
            "title": session.title,
        },
    )
    window_start = time.monotonic()
    window_count = 0
    try:
        while True:
            try:
                frame = await websocket.receive()
            except Exception:
                break
            if frame.get("type") == "websocket.disconnect":
                break
            raw = frame.get("text")
            if raw is None:
                raw = frame.get("bytes") or b""
            if len(raw) > settings.max_request_bytes:
                await websocket.close(code=1009)
                break
            try:
                data = json.loads(raw)
            except ValueError:
                # Malformed JSON: drop it and keep the socket.
                continue

            now = time.monotonic()
            if now - window_start > 10:
                window_start = now
                window_count = 0
            window_count += 1
            if window_count > settings.ws_messages_per_10s:
                await websocket.close(code=4429)
                break

            if not isinstance(data, dict):
                continue
            kind = data.get("type")

            try:
                if kind == "chat":
                    message = str(data.get("message", "")).strip()[:5000]
                    if not message:
                        continue
                    chat_kind = "code" if data.get("kind") == "code" else "text"
                    chat = Message(
                        session_id=session_id,
                        sender_id=user.id,
                        message=message,
                        kind=chat_kind,
                    )
                    db.add(chat)
                    db.commit()
                    db.refresh(chat)
                    await hub.broadcast(
                        session_id,
                        {
                            "type": "chat",
                            "id": chat.id,
                            "sender_id": user.id,
                            "message": message,
                            "kind": chat_kind,
                            "timestamp": chat.timestamp.isoformat(),
                        },
                        exclude=connection,
                    )
                elif kind == "code":
                    session.code = str(data.get("code", ""))[:200000]
                    db.commit()
                    await hub.broadcast(
                        session_id,
                        {"type": "code", "code": session.code, "sender_id": user.id},
                        exclude=connection,
                    )
                elif kind == "language":
                    language = data.get("language")
                    if language not in ("javascript", "python"):
                        continue
                    session.language = language
                    db.commit()
                    await hub.broadcast(
                        session_id,
                        {"type": "language", "language": language, "sender_id": user.id},
                        exclude=connection,
                    )
                elif kind == "snapshot":
                    db.refresh(session)
                    snapshot = CodeSnapshot(
                        session_id=session_id,
                        author_id=user.id,
                        code=session.code,
                        language=session.language,
                    )
                    db.add(snapshot)
                    db.commit()
                    db.refresh(snapshot)
                    if not await connection.send(
                        {
                            "type": "snapshot_saved",
                            "id": snapshot.id,
                            "created_at": snapshot.created_at.isoformat(),
                        }
                    ):
                        break
                elif kind == "cursor":
                    position = data.get("position", {})
                    if not isinstance(position, dict):
                        position = {}
                    line = clamp_int(position.get("lineNumber"), 1, 1, 100000)
                    column = clamp_int(position.get("column"), 1, 1, 10000)
                    await hub.broadcast(
                        session_id,
                        {
                            "type": "cursor",
                            "position": {"lineNumber": line, "column": column},
                            "sender_id": user.id,
                        },
                        exclude=connection,
                    )
                elif kind == "whiteboard":
                    event_type = "clear" if data.get("event_type") == "clear" else "stroke"
                    normalized = normalize_whiteboard_payload(data.get("payload") or {})
                    if normalized is None:
                        if not await connection.send(
                            {"type": "error", "message": "Invalid whiteboard payload"}
                        ):
                            break
                        continue
                    if event_type == "clear":
                        normalized = {}
                    event = WhiteboardEvent(
                        session_id=session_id,
                        author_id=user.id,
                        event_type=event_type,
                        payload=json.dumps(normalized),
                    )
                    db.add(event)
                    db.commit()
                    db.refresh(event)
                    await hub.broadcast(
                        session_id,
                        {
                            "type": "whiteboard",
                            "event_type": event_type,
                            "payload": normalized,
                            "sender_id": user.id,
                            "created_at": event.created_at.isoformat(),
                        },
                        exclude=connection,
                    )
                elif kind in ("offer", "answer", "ice"):
                    await hub.broadcast(
                        session_id, {**data, "sender_id": user.id}, exclude=websocket
                    )
            except WebSocketDisconnect:
                break
            except Exception:
                db.rollback()
                logger.exception("Failed to process websocket message")
    finally:
        hub.disconnect(session_id, connection)
        await connection.close()
        db.close()
