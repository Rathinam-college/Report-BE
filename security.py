"""
Zero-dependency security utilities for Rathinam Operations Portal (FastAPI + PostgreSQL).

Uses only Python stdlib + existing project dependencies (psycopg2, fastapi, starlette):
  - Cryptographic opaque session tokens (stored ONLY as SHA-256 hashes in PostgreSQL)
  - HttpOnly / SameSite=Lax / auto-Secure session cookies (with Bearer fallback)
  - Thread-safe sliding-window login rate limiter & temporary account lockout
  - Strict CORS origin allowlist & security response headers middleware helper
  - Centralized public vs authenticated vs admin-only route policy
  - File upload extension allowlist, size limits, and safe download headers
  - Minimum password strength policy for newly created/updated passwords
"""
import hashlib
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Any, Deque, Dict, Optional, Set, Tuple

from fastapi import HTTPException, Request, Response

import database as db

SESSION_COOKIE_NAME = os.getenv("SESSION_COOKIE_NAME", "rathinam_session").strip() or "rathinam_session"
SESSION_TTL_HOURS = max(1, min(168, int(os.getenv("SESSION_TTL_HOURS", "24"))))

# Default allowed origins cover production + local Vite dev/preview.
# Override via comma-separated ALLOWED_ORIGINS env var if deploying on another domain.
_DEFAULT_ALLOWED_ORIGINS = [
    "https://rguedu.in",
    "https://www.rguedu.in",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:4173",
    "http://127.0.0.1:4173",
]

# Allowed file upload extensions (explicit allowlist; blocks scripts/executables/active HTML/SVG).
ALLOWED_UPLOAD_EXTENSIONS: Set[str] = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp",
    ".pdf",
    ".xlsx", ".xls", ".csv",
    ".doc", ".docx",
    ".ppt", ".pptx",
    ".txt", ".json",
    ".mp4", ".webm", ".mp3", ".wav",
}

# Extensions that may be rendered inline safely; all others force Content-Disposition: attachment.
SAFE_INLINE_EXTENSIONS: Set[str] = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp",
    ".pdf",
    ".mp4", ".webm", ".mp3", ".wav",
}

MAX_UPLOAD_MB = max(1, min(100, int(os.getenv("MAX_UPLOAD_MB", "25"))))
MAX_SQL_RESTORE_MB = max(1, min(200, int(os.getenv("MAX_SQL_RESTORE_MB", "50"))))
MIN_PASSWORD_LENGTH = max(8, min(64, int(os.getenv("MIN_PASSWORD_LENGTH", "8"))))

# Routes accessible WITHOUT a session cookie/token.
PUBLIC_API_EXACT: Set[str] = {
    "/api/health",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/transport/feedback/form-options",
    "/api/transport/feedback/submit",
    "/api/transport/feedback/upload-damage-image",
    "/api/hostel/feedback/form-options",
    "/api/hostel/feedback/submit",
}

PUBLIC_API_PREFIXES: Tuple[str, ...] = (
    "/api/presentations/shared/",
    "/api/presentations/media/",
)

# Routes that strictly require role == 'admin' (for ANY HTTP method).
ADMIN_ONLY_PREFIXES: Tuple[str, ...] = (
    "/api/users",
    "/api/system/",
    "/api/transport/feedback/email-settings",
)

# Routes where GET is allowed for logged-in users, but mutations require role == 'admin'.
ADMIN_WRITE_PREFIXES: Tuple[str, ...] = (
    "/api/permissions/",
)

# ---------------------------------------------------------------------------
# Thread-safe in-memory rate limiting & brute-force protection
# ---------------------------------------------------------------------------
_RL_LOCK = threading.Lock()
_IP_LOGIN_FAILS: Dict[str, Deque[float]] = defaultdict(deque)
_USER_LOGIN_FAILS: Dict[str, Deque[float]] = defaultdict(deque)
_GENERIC_BUCKETS: Dict[Tuple[str, str], Deque[float]] = defaultdict(deque)

LOGIN_WINDOW_SECONDS = int(os.getenv("LOGIN_WINDOW_SECONDS", "300"))
LOGIN_MAX_IP_FAILS = int(os.getenv("LOGIN_MAX_IP_FAILS", "12"))
LOGIN_MAX_USER_FAILS = int(os.getenv("LOGIN_MAX_USER_FAILS", "5"))

_SESSION_TABLE_READY = False
_SESSION_TABLE_LOCK = threading.Lock()


def get_allowed_origins() -> list:
    raw = os.getenv("ALLOWED_ORIGINS", "").strip()
    if not raw:
        return list(_DEFAULT_ALLOWED_ORIGINS)
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    return origins or list(_DEFAULT_ALLOWED_ORIGINS)


def is_api_docs_enabled() -> bool:
    return os.getenv("ENABLE_API_DOCS", "false").strip().lower() in ("1", "true", "yes")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_https_request(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if proto == "https":
        return True
    return str(request.url.scheme).lower() == "https"


def get_client_ip(request: Request) -> str:
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf_ip:
        return cf_ip[:64]
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            return first[:64]
    if request.client and request.client.host:
        return str(request.client.host)[:64]
    return "unknown"


def _prune(dq: Deque[float], now: float, window_s: int) -> None:
    cutoff = now - window_s
    while dq and dq[0] < cutoff:
        dq.popleft()


def check_login_rate_limit(ip: str, username: str) -> None:
    now = time.monotonic()
    ukey = (username or "").strip().lower()[:100]
    with _RL_LOCK:
        ip_dq = _IP_LOGIN_FAILS[ip]
        _prune(ip_dq, now, LOGIN_WINDOW_SECONDS)
        if len(ip_dq) >= LOGIN_MAX_IP_FAILS:
            retry_after = max(1, int(LOGIN_WINDOW_SECONDS - (now - ip_dq[0])))
            raise HTTPException(
                status_code=429,
                detail=f"Too many failed login attempts from this network. Please wait {retry_after} seconds and try again.",
                headers={"Retry-After": str(retry_after)},
            )
        if ukey:
            u_dq = _USER_LOGIN_FAILS[ukey]
            _prune(u_dq, now, LOGIN_WINDOW_SECONDS)
            if len(u_dq) >= LOGIN_MAX_USER_FAILS:
                retry_after = max(1, int(LOGIN_WINDOW_SECONDS - (now - u_dq[0])))
                raise HTTPException(
                    status_code=429,
                    detail=f"Account temporarily locked after repeated failed attempts. Try again in {retry_after} seconds.",
                    headers={"Retry-After": str(retry_after)},
                )


def record_login_failure(ip: str, username: str) -> None:
    now = time.monotonic()
    ukey = (username or "").strip().lower()[:100]
    with _RL_LOCK:
        ip_dq = _IP_LOGIN_FAILS[ip]
        _prune(ip_dq, now, LOGIN_WINDOW_SECONDS)
        ip_dq.append(now)
        if ukey:
            u_dq = _USER_LOGIN_FAILS[ukey]
            _prune(u_dq, now, LOGIN_WINDOW_SECONDS)
            u_dq.append(now)


def clear_login_failures(ip: str, username: str) -> None:
    ukey = (username or "").strip().lower()[:100]
    with _RL_LOCK:
        if ukey in _USER_LOGIN_FAILS:
            _USER_LOGIN_FAILS.pop(ukey, None)
        if ip in _IP_LOGIN_FAILS:
            _IP_LOGIN_FAILS.pop(ip, None)


def check_sensitive_rate_limit(ip: str, bucket: str, max_hits: int = 12, window_s: int = 60) -> None:
    now = time.monotonic()
    key = (ip, bucket)
    with _RL_LOCK:
        dq = _GENERIC_BUCKETS[key]
        _prune(dq, now, window_s)
        if len(dq) >= max_hits:
            retry_after = max(1, int(window_s - (now - dq[0])))
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded. Please wait {retry_after} seconds before trying again.",
                headers={"Retry-After": str(retry_after)},
            )
        dq.append(now)


# ---------------------------------------------------------------------------
# PostgreSQL-backed revocable session storage (SHA-256 token hashes only)
# ---------------------------------------------------------------------------
def ensure_auth_tables() -> None:
    global _SESSION_TABLE_READY
    if _SESSION_TABLE_READY:
        return
    with _SESSION_TABLE_LOCK:
        if _SESSION_TABLE_READY:
            return
        db.execute_commit(
            """
            CREATE TABLE IF NOT EXISTS auth_sessions (
                id SERIAL PRIMARY KEY,
                user_id INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash VARCHAR(64) UNIQUE NOT NULL,
                ip_address VARCHAR(64) NOT NULL DEFAULT '',
                user_agent VARCHAR(255) NOT NULL DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_seen_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL,
                revoked_at TIMESTAMP DEFAULT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_auth_sessions_user_id ON auth_sessions(user_id);
            CREATE INDEX IF NOT EXISTS idx_auth_sessions_expires_at ON auth_sessions(expires_at);
            """
        )
        _SESSION_TABLE_READY = True


def extract_token(request: Request) -> Optional[str]:
    cookie_tok = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_tok and cookie_tok.strip():
        return cookie_tok.strip()
    auth_hdr = request.headers.get("authorization") or ""
    if auth_hdr.lower().startswith("bearer "):
        tok = auth_hdr[7:].strip()
        if tok:
            return tok
    return None


def create_session(user_id: int, request: Request) -> Tuple[str, datetime]:
    ensure_auth_tables()
    raw_token = secrets.token_urlsafe(48)
    tok_hash = hash_token(raw_token)
    expires_at = datetime.utcnow() + timedelta(hours=SESSION_TTL_HOURS)
    ip = get_client_ip(request)
    ua = (request.headers.get("user-agent") or "")[:255]

    db.execute_commit(
        """
        INSERT INTO auth_sessions (user_id, token_hash, ip_address, user_agent, expires_at)
        VALUES (%s, %s, %s, %s, %s);
        """,
        (user_id, tok_hash, ip, ua, expires_at),
    )

    # Opportunistic cleanup of stale expired/revoked sessions (non-fatal)
    try:
        db.execute_commit(
            "DELETE FROM auth_sessions WHERE expires_at < CURRENT_TIMESTAMP OR (revoked_at IS NOT NULL AND revoked_at < CURRENT_TIMESTAMP - INTERVAL '7 days');"
        )
    except Exception:
        pass

    return raw_token, expires_at


def set_session_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_HOURS * 3600,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
        path="/",
    )


def clear_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
    )


def resolve_session_user(request: Request) -> Optional[Dict[str, Any]]:
    raw_token = extract_token(request)
    if not raw_token:
        return None
    ensure_auth_tables()
    tok_hash = hash_token(raw_token)
    row = db.execute_query(
        """
        SELECT u.id, u.username, u.email, u.full_name, u.role, u.department, u.is_active, s.id AS session_id
        FROM auth_sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = %s
          AND s.revoked_at IS NULL
          AND s.expires_at > CURRENT_TIMESTAMP;
        """,
        (tok_hash,),
        fetch_all=False,
    )
    if not row or not row.get("is_active"):
        return None
    return {
        "id": int(row["id"]),
        "username": str(row.get("username") or ""),
        "email": str(row.get("email") or ""),
        "full_name": str(row.get("full_name") or row.get("username") or ""),
        "role": str(row.get("role") or "viewer"),
        "department": str(row.get("department") or ""),
        "is_active": bool(row.get("is_active")),
    }


def revoke_session_token(raw_token: Optional[str]) -> None:
    if not raw_token:
        return
    try:
        ensure_auth_tables()
        db.execute_commit(
            "UPDATE auth_sessions SET revoked_at = CURRENT_TIMESTAMP WHERE token_hash = %s AND revoked_at IS NULL;",
            (hash_token(raw_token),),
        )
    except Exception:
        pass


def revoke_all_user_sessions(user_id: int) -> int:
    ensure_auth_tables()
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE auth_sessions SET revoked_at = CURRENT_TIMESTAMP WHERE user_id = %s AND revoked_at IS NULL;",
                (user_id,),
            )
            count = cur.rowcount or 0
        conn.commit()
        return count
    finally:
        db.release_db_connection(conn)


# ---------------------------------------------------------------------------
# Route Policy & Security Headers
# ---------------------------------------------------------------------------
def is_public_path(path: str, method: str) -> bool:
    if method.upper() == "OPTIONS":
        return True
    if path in PUBLIC_API_EXACT:
        return True
    if any(path.startswith(pref) for pref in PUBLIC_API_PREFIXES):
        return True
    return False


def requires_auth(path: str) -> bool:
    return (
        path.startswith("/api/")
        or path == "/api"
        or path.startswith("/media/")
        or path.startswith("/uploads/")
    )


def requires_admin(path: str, method: str) -> bool:
    m = method.upper()
    if any(path.startswith(pref) or path == pref.rstrip("/") for pref in ADMIN_ONLY_PREFIXES):
        return True
    if path == "/api/logs" and m == "GET":
        return True
    if m in ("POST", "PUT", "PATCH", "DELETE") and any(path.startswith(pref) for pref in ADMIN_WRITE_PREFIXES):
        return True
    return False


def apply_security_headers(request: Request, response: Response, norm_path: str) -> None:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("X-XSS-Protection", "0")
    if is_https_request(request):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if (
        norm_path.startswith("/api/auth/")
        or norm_path.startswith("/api/users")
        or norm_path.startswith("/api/system/")
        or norm_path.startswith("/api/logs")
    ):
        response.headers["Cache-Control"] = "no-store"


# ---------------------------------------------------------------------------
# Upload & Password Validation Helpers
# ---------------------------------------------------------------------------
def validate_upload_file(filename: str, content_len: int, *, sql_restore: bool = False) -> None:
    clean_name = os.path.basename(str(filename or "")).strip()
    if not clean_name or "\x00" in clean_name:
        raise HTTPException(status_code=400, detail="Invalid filename")
    ext = os.path.splitext(clean_name)[1].lower()
    if sql_restore:
        if ext != ".sql":
            raise HTTPException(status_code=400, detail="Only .sql files are accepted for database restore")
        max_bytes = MAX_SQL_RESTORE_MB * 1024 * 1024
        if content_len > max_bytes:
            raise HTTPException(status_code=413, detail=f"SQL backup exceeds {MAX_SQL_RESTORE_MB} MB limit")
        return
    if ext not in ALLOWED_UPLOAD_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"File type '{ext or 'unknown'}' is not allowed for security reasons.",
        )
    max_bytes = MAX_UPLOAD_MB * 1024 * 1024
    if content_len > max_bytes:
        raise HTTPException(status_code=413, detail=f"File exceeds {MAX_UPLOAD_MB} MB upload limit")


def is_safe_inline_extension(path: str) -> bool:
    return os.path.splitext(str(path or ""))[1].lower() in SAFE_INLINE_EXTENSIONS


def validate_password_strength(password: str) -> None:
    pw = str(password or "")
    if len(pw) < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.",
        )
