"""Who is logged in, and what they may do.

Two roles. `admin` is the agency: everything. `client` is a person at the
client company who answers their own leads: inbox, drafts, send, schedule,
templates, sequences, CRM. Admin-only routes call `require_admin`, which is
enforced here on the server; hiding a button in the page is only cosmetic.

Users live in the `users` table (one container = one client = one database),
managed with `python -m app.users`. Until the first user is added, the old
shared APP_PASSWORD still logs in, as admin, so nothing breaks on deploy.

A session carries the user id, the role, the container it was issued by and
the user's `session_version`. Disabling a user or resetting their password
bumps the version, which signs every open session of theirs out at once.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import threading
import time

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

from app import client_assets
from app.config import settings

log = logging.getLogger(__name__)

ROLES = ("admin", "client")
# Bound to the container, so a cookie issued by one client's dashboard is
# worthless at another's even if both happen to share a SECRET_KEY.
INSTANCE = client_assets.CLIENT_LABEL
_DEFAULT_SECRET = "dev-secret-change-me"


def install_session_middleware(app):
    if settings.secret_key == _DEFAULT_SECRET or len(settings.secret_key) < 32:
        log.warning(
            "SECRET_KEY is missing, default or short. Anyone who knows it can forge a "
            "login cookie. Set a long random SECRET_KEY, a different one per container."
        )
    https_only = (os.getenv("PUBLIC_BASE_URL", "").lower().startswith("https://"))
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        https_only=https_only,
        same_site="lax",
        max_age=14 * 24 * 3600,
    )


# ---------------------------------------------------------------- passwords

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _algo, n, r, p, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt_hex), n=int(n), r=int(r), p=int(p),
            dklen=len(digest_hex) // 2,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


# ------------------------------------------------------------- brute force

# In-memory and per process, which is enough for one container behind
# Cloudflare: it turns guessing a password into a matter of years.
_FAILS: dict[str, list[float]] = {}
_FAILS_LOCK = threading.Lock()
_WINDOW_S = 15 * 60
_MAX_FAILS = 8


def client_ip(request: Request) -> str:
    return (
        request.headers.get("cf-connecting-ip")
        or (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        or (request.client.host if request.client else "")
    )


def login_blocked(key: str) -> bool:
    now = time.time()
    with _FAILS_LOCK:
        recent = [t for t in _FAILS.get(key, []) if now - t < _WINDOW_S]
        _FAILS[key] = recent
        return len(recent) >= _MAX_FAILS


def note_login_failure(key: str) -> None:
    with _FAILS_LOCK:
        _FAILS.setdefault(key, []).append(time.time())


def clear_login_failures(key: str) -> None:
    with _FAILS_LOCK:
        _FAILS.pop(key, None)


# ----------------------------------------------------------------- sessions

def authenticate(username: str, password: str) -> dict | None:
    """The user row as a dict on success, else None. Falls back to the shared
    APP_PASSWORD as an admin only while no user has been created yet."""
    from app import db

    username = (username or "").strip().lower()
    with db.db_session() as conn:
        has_users = conn.execute("SELECT 1 FROM users WHERE disabled = 0 LIMIT 1").fetchone() is not None
        if username:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            if row and not row["disabled"] and verify_password(password, row["pw_hash"]):
                return dict(row)
    if not has_users and settings.app_password and hmac.compare_digest(
        password.encode(), settings.app_password.encode()
    ):
        return {"id": 0, "username": username or "admin", "role": "admin", "session_version": 0}
    return None


def start_session(request: Request, user: dict) -> None:
    request.session.clear()  # no carrying a pre-login session across (fixation)
    request.session.update({
        "authed": True,
        "uid": int(user["id"]),
        "user": user["username"],
        "role": user["role"],
        "sv": int(user.get("session_version") or 0),
        "inst": INSTANCE,
    })


def current_user(request: Request) -> dict | None:
    """{"id", "username", "role"} for a valid session, else None."""
    s = request.session
    if not s.get("authed"):
        return None
    # Sessions from before roles existed carry only "authed": they were all
    # Andrew with the shared password, so they stay admin until they expire,
    # unless real users now exist, in which case they must log in again.
    uid = s.get("uid")
    if uid is None:
        from app import db
        with db.db_session() as conn:
            if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                return None
        return {"id": 0, "username": "admin", "role": "admin"}
    if s.get("inst") != INSTANCE:
        return None
    if uid == 0:
        from app import db
        with db.db_session() as conn:
            if conn.execute("SELECT 1 FROM users WHERE disabled = 0 LIMIT 1").fetchone():
                return None  # the bootstrap login stops working once real users exist
        return {"id": 0, "username": s.get("user") or "admin", "role": "admin"}
    from app import db
    with db.db_session() as conn:
        row = conn.execute(
            "SELECT id, username, role, disabled, session_version FROM users WHERE id = ?", (uid,)
        ).fetchone()
    if not row or row["disabled"] or int(row["session_version"]) != int(s.get("sv") or 0):
        return None
    return {"id": row["id"], "username": row["username"], "role": row["role"]}


def is_authed(request: Request) -> bool:
    return current_user(request) is not None


def is_admin(request: Request) -> bool:
    user = current_user(request)
    return bool(user and user["role"] == "admin")


def acting_user(request: Request) -> str:
    user = current_user(request)
    return user["username"] if user else ""


def _deny(request: Request, status: int):
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            {"error": "Please log in again." if status == 401 else "Only the agency can change this."},
            status_code=status,
        )
    if status == 401:
        return RedirectResponse(url="/login", status_code=303)
    return RedirectResponse(url="/dashboard", status_code=303)


def require_auth(request: Request):
    if not is_authed(request):
        return _deny(request, 401)
    return None


def require_admin(request: Request):
    user = current_user(request)
    if user is None:
        return _deny(request, 401)
    if user["role"] != "admin":
        log.info("admin-only route refused for %s: %s", user["username"], request.url.path)
        return _deny(request, 403)
    return None
