from datetime import datetime, timedelta, timezone
from hashlib import pbkdf2_hmac
from secrets import compare_digest, token_bytes

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from .config import settings
from .database import get_db
from .models import User

oauth = OAuth2PasswordBearer(tokenUrl="/api/auth/login")
PBKDF2_ITERATIONS = 310000


def hash_password(password: str) -> str:
    salt = token_bytes(16)
    derived = pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${salt.hex()}${derived.hex()}"


def check_password(password: str, hashed: str) -> bool:
    try:
        algorithm, salt, expected = hashed.split("$")
        actual = pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ITERATIONS
        ).hex()
        return algorithm == "pbkdf2_sha256" and compare_digest(actual, expected)
    except Exception:
        return False


def make_token(user: User) -> str:
    role = user.role.value if hasattr(user.role, "value") else str(user.role)
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {
            "sub": str(user.id),
            "role": role,
            "iat": now,
            "exp": now + timedelta(minutes=settings.access_token_minutes),
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )


def current_user(token: str = Depends(oauth), db: Session = Depends(get_db)) -> User:
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "exp"]},
        )
        uid = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, TypeError, ValueError):
        raise HTTPException(401, "Invalid or expired token") from None
    user = db.get(User, uid)
    if not user:
        raise HTTPException(401, "User not found")
    return user
