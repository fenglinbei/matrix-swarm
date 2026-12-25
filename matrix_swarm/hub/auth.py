from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket, status
from pydantic import BaseModel, Field
from starlette.datastructures import Headers

from .config import Settings
from .db import hash_token

LOOPBACK_HOSTS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
SESSION_COOKIE_NAME = "mx_session"
SESSION_MAX_AGE_SEC = 60 * 60 * 24 * 7  # 7 days

auth_router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class AuthLoginRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)


def is_loopback_host(host: str | None, settings: Settings) -> bool:
    """Return True only for genuine loopback clients (or testclient when explicitly enabled)."""
    if not host:
        return False
    if host in LOOPBACK_HOSTS:
        return True
    if host == "testclient" and settings.dev_allow_testclient:
        return True
    return False


def _extract_host_hostname(host_header: str | None) -> str | None:
    """Parse HTTP Host header safely and extract lowercased hostname without port."""
    raw = (host_header or "").strip()
    if not raw or any(ch in raw for ch in (" ", "\t", "\r", "\n", "/", "\\", "@", ",", "?")):
        return None
    low = raw.lower()
    if low == "::1":
        return "::1"
    if low.startswith("["):
        end = low.find("]")
        if end < 0:
            return None
        inner = low[1:end]
        rest = low[end + 1 :]
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return None
        return inner
    if ":" in low:
        host_part, port_part = low.rsplit(":", 1)
        if not host_part or not port_part.isdigit():
            return None
        return host_part
    return low


def is_loopback_host_header(host_header: str | None, settings: Settings) -> bool:
    """Validate Host header is strictly loopback (defends local mode against DNS Rebinding)."""
    hostname = _extract_host_hostname(host_header)
    if not hostname:
        return False
    if hostname in ("127.0.0.1", "localhost", "::1"):
        return True
    if settings.dev_allow_testclient and hostname in ("testserver", "testclient"):
        return True
    return False


def verify_local_host_header(headers: Headers, settings: Settings) -> None:
    """Block non-loopback Host headers in local mode to defeat DNS Rebinding attacks."""
    if not is_loopback_host_header(headers.get("host"), settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Host header not allowed in local mode",
        )


def _normalize_host_netloc(host: str, scheme: str = "http") -> str:
    cleaned = (host or "").strip().lower()
    if not cleaned:
        return ""
    if scheme == "http" and cleaned.endswith(":80"):
        return cleaned[:-3]
    if scheme == "https" and cleaned.endswith(":443"):
        return cleaned[:-4]
    return cleaned


def _extract_origin_scheme_and_netloc(origin: str) -> tuple[str, str] | None:
    raw = (origin or "").strip()
    if not raw or raw.lower() == "null":
        return None
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        return None
    return scheme, _normalize_host_netloc(parsed.netloc, scheme)


def verify_same_origin(headers: Headers, *, require_origin_signal: bool = False) -> None:
    """Block cross-origin / cross-site browser requests (defends localhost & cookie sessions against CSRF/RCE).

    When `require_origin_signal=True` (cookie-authenticated mutating requests), the request MUST carry
    either a matching `Origin` header or `Sec-Fetch-Site: same-origin`.
    """
    sec_fetch_site = headers.get("sec-fetch-site", "").strip().lower()
    if sec_fetch_site == "cross-site":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-origin request blocked",
        )

    origin = headers.get("origin")
    host_header = headers.get("host", "").strip()
    if origin is not None:
        parsed = _extract_origin_scheme_and_netloc(origin)
        if parsed is None or not host_header:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-origin request blocked",
            )
        origin_scheme, origin_netloc = parsed
        expected_netloc = _normalize_host_netloc(host_header, origin_scheme)
        if origin_netloc != expected_netloc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-origin request blocked",
            )
        return

    if require_origin_signal:
        if sec_fetch_site != "same-origin" or not host_header:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-origin request blocked: Origin or Sec-Fetch-Site same-origin required",
            )


def is_same_origin_headers(headers: Headers) -> bool:
    try:
        verify_same_origin(headers)
        return True
    except HTTPException:
        return False


def _is_testclient_csrf_exempt(client_host: str | None, settings: Settings) -> bool:
    return (
        client_host == "testclient"
        and settings.dev_allow_testclient
        and not settings.enforce_csrf_in_tests
    )


def ensure_csrf_token(settings: Settings) -> str:
    configured = (settings.csrf_token or "").strip()
    return configured if configured else secrets.token_hex(24)


def ensure_admin_token(settings: Settings) -> str:
    """Resolve configured MATRIX_ADMIN_TOKEN or auto-mint <data_dir>/admin-token (0o600) in token mode."""
    configured = (settings.admin_token or "").strip()
    if configured:
        return configured
    if settings.auth_mode != "token":
        return ""

    token_path = settings.admin_token_path
    try:
        if token_path.is_file():
            existing = token_path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
    except OSError:
        pass

    minted = f"mxa_{secrets.token_hex(24)}"
    raw_db_str = str(settings.db_path).strip()
    is_mem_cfg = raw_db_str == ":memory:" or "mode=memory" in raw_db_str
    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(token_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(minted + "\n")
        finally:
            os.chmod(token_path, 0o600)
    except OSError:
        if not is_mem_cfg:
            raise
    return minted


def _session_signing_key(admin_token: str) -> bytes:
    return hashlib.sha256(f"matrix-swarm:mx_session:v1:{admin_token}".encode("utf-8")).digest()


def sign_session_cookie(admin_token: str, *, now: int | None = None) -> str:
    ts = int(time.time()) if now is None else int(now)
    nonce = secrets.token_hex(12)
    payload = f"v1.{ts}.{nonce}"
    sig = hmac.new(_session_signing_key(admin_token), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session_cookie(
    cookie_value: str | None,
    admin_token: str,
    *,
    now: int | None = None,
) -> bool:
    if not cookie_value or not admin_token:
        return False
    parts = cookie_value.strip().split(".")
    if len(parts) != 4 or parts[0] != "v1":
        return False
    version, ts_str, nonce, provided_sig = parts
    try:
        issued_at = int(ts_str)
    except ValueError:
        return False
    if not nonce or len(provided_sig) != 64:
        return False
    current = int(time.time()) if now is None else int(now)
    if issued_at > current + 300 or (current - issued_at) > SESSION_MAX_AGE_SEC:
        return False
    payload = f"{version}.{ts_str}.{nonce}"
    expected_sig = hmac.new(
        _session_signing_key(admin_token),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(provided_sig, expected_sig)


def _extract_bearer_token(headers: Headers) -> str | None:
    auth_header = headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer "):
        return None
    token = auth_header[7:].strip()
    return token if token else ""


def _get_app_admin_token(app_state: Any, settings: Settings) -> str:
    tok = getattr(app_state, "admin_token", None)
    if isinstance(tok, str) and tok:
        return tok
    resolved = ensure_admin_token(settings)
    app_state.admin_token = resolved
    return resolved


def _get_app_csrf_token(app_state: Any, settings: Settings) -> str:
    tok = getattr(app_state, "csrf_token", None)
    if isinstance(tok, str) and tok:
        return tok
    resolved = ensure_csrf_token(settings)
    app_state.csrf_token = resolved
    return resolved


async def _is_valid_local_bearer(token: str, request: Request, settings: Settings) -> bool:
    """Accept ONLY admin_token OR the current DB token_hash of settings.local_node_id for local CLI/SDK calls."""
    if not token:
        return False
    admin_tok = _get_app_admin_token(request.app.state, settings)
    if admin_tok and hmac.compare_digest(token, admin_tok):
        return True
    db = getattr(request.app.state, "db", None)
    local_node_id = (settings.local_node_id or "local").strip() or "local"
    if db is not None:
        computed_hash = hash_token(token)
        async with db.execute(
            "SELECT token_hash FROM nodes WHERE id = ?",
            (local_node_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is not None and row["token_hash"] and hmac.compare_digest(computed_hash, str(row["token_hash"])):
            return True
    return False


def _verify_csrf_header(headers: Headers, expected_csrf: str) -> None:
    provided = headers.get("x-matrix-csrf", "").strip()
    if not provided or not expected_csrf or not hmac.compare_digest(provided, expected_csrf):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CSRF validation failed",
        )


def verify_proxy_headers(
    headers: Headers,
    client_host: str | None,
    settings: Settings,
) -> str:
    """Enforce defense-in-depth Proxy-Secret + X-Forwarded-Email verification."""
    if settings.dev_bypass_auth and is_loopback_host(client_host, settings):
        forwarded = headers.get("x-forwarded-email", "").strip().lower()
        if forwarded and forwarded in settings.allowed_email_set:
            return forwarded
        return settings.default_user_email

    # Reject if proxy_secret is empty/unconfigured in non-bypass mode
    if not settings.proxy_secret:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Proxy secret not configured",
        )

    provided_secret = headers.get("x-matrix-proxy-secret", "")
    if not provided_secret or not hmac.compare_digest(provided_secret, settings.proxy_secret):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid proxy secret",
        )

    email = headers.get("x-forwarded-email", "").strip().lower()
    if not email or email not in settings.allowed_email_set:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden user email",
        )

    return email


async def require_proxy_user(request: Request) -> str:
    """Unified FastAPI dependency for authenticated /api/* HTTP routes across local / token / proxy modes."""
    settings: Settings = request.app.state.settings
    client_host = request.client.host if request.client else None
    method = request.method.upper()
    is_mutating = method in MUTATING_METHODS
    mode = settings.auth_mode

    if mode == "local":
        if not is_loopback_host(client_host, settings):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Local mode only accepts loopback clients",
            )
        verify_local_host_header(request.headers, settings)
        if is_mutating:
            verify_same_origin(request.headers)
            bearer = _extract_bearer_token(request.headers)
            if bearer is not None:
                if not await _is_valid_local_bearer(bearer, request, settings):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="CSRF validation failed",
                    )
            elif not _is_testclient_csrf_exempt(client_host, settings):
                expected_csrf = _get_app_csrf_token(request.app.state, settings)
                _verify_csrf_header(request.headers, expected_csrf)

        email = settings.default_user_email
        request.state.auth_user = settings.default_auth_user or "local"
        request.state.user_email = email
        return email

    if mode == "token":
        admin_tok = _get_app_admin_token(request.app.state, settings)
        bearer = _extract_bearer_token(request.headers)
        if bearer is not None:
            if not bearer or not admin_tok or not hmac.compare_digest(bearer, admin_tok):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid admin token",
                )
            email = settings.default_user_email
            request.state.auth_user = settings.default_auth_user or "local"
            request.state.user_email = email
            return email

        cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
        if not verify_session_cookie(cookie_val, admin_tok):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )

        if is_mutating:
            if _is_testclient_csrf_exempt(client_host, settings):
                verify_same_origin(request.headers, require_origin_signal=False)
            else:
                verify_same_origin(request.headers, require_origin_signal=True)
                expected_csrf = _get_app_csrf_token(request.app.state, settings)
                _verify_csrf_header(request.headers, expected_csrf)

        email = settings.default_user_email
        request.state.auth_user = settings.default_auth_user or "local"
        request.state.user_email = email
        return email

    # Default / explicit "proxy" mode
    email = verify_proxy_headers(request.headers, client_host, settings)
    forwarded_user = request.headers.get("x-forwarded-user", "").strip()
    request.state.auth_user = forwarded_user or settings.default_auth_user
    request.state.user_email = email
    return email


# Clean alias for open-source downstream plugins
require_api_user = require_proxy_user


async def require_spa_access(request: Request) -> str | None:
    """Gate SPA HTML/JS fallback according to auth_mode.

    - proxy: fail-closed with full proxy header verification (403 when unauthed)
    - local: restrict to loopback clients (403 for non-loopback)
    - token: allow serving SPA shell so the browser can render the Admin Token Login dialog;
      all /api/* data endpoints still strictly require authentication (401).
    """
    settings: Settings = request.app.state.settings
    mode = settings.auth_mode
    if mode == "proxy":
        return await require_proxy_user(request)
    if mode == "local":
        client_host = request.client.host if request.client else None
        if not is_loopback_host(client_host, settings):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Local mode only accepts loopback clients",
            )
        verify_local_host_header(request.headers, settings)
        return settings.default_user_email
    # token mode: serve SPA shell; API calls remain gated by require_proxy_user (401)
    return None


def verify_websocket_user(websocket: WebSocket, settings: Settings) -> str | None:
    """Verify Origin and authentication for WebSocket connections; returns email or None."""
    if not is_same_origin_headers(websocket.headers):
        return None

    client_host = websocket.client.host if websocket.client else None
    mode = settings.auth_mode

    if mode == "local":
        if not is_loopback_host(client_host, settings):
            return None
        if not is_loopback_host_header(websocket.headers.get("host"), settings):
            return None
        return settings.default_user_email

    if mode == "token":
        admin_tok = _get_app_admin_token(websocket.app.state, settings)
        bearer = _extract_bearer_token(websocket.headers)
        if bearer is not None:
            if bearer and admin_tok and hmac.compare_digest(bearer, admin_tok):
                return settings.default_user_email
            return None
        cookie_val = websocket.cookies.get(SESSION_COOKIE_NAME)
        if verify_session_cookie(cookie_val, admin_tok):
            return settings.default_user_email
        return None

    try:
        return verify_proxy_headers(websocket.headers, client_host, settings)
    except HTTPException:
        return None


async def require_agent_node(request: Request) -> dict:
    """FastAPI dependency for /ingest/v1/* verifying Bearer token against nodes.token_hash."""
    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
        )
    token = auth_header[7:].strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Empty bearer token",
        )

    computed_hash = hash_token(token)
    db = request.app.state.db
    async with db.execute("SELECT * FROM nodes WHERE token_hash = ?", (computed_hash,)) as cur:
        row = await cur.fetchone()

    if row is None or not hmac.compare_digest(computed_hash, row["token_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid node token",
        )

    return dict(row)


@auth_router.get("/session")
async def get_auth_session(request: Request) -> dict[str, Any]:
    """Return current auth mode, authentication status, and same-origin CSRF token."""
    verify_same_origin(request.headers)

    settings: Settings = request.app.state.settings
    client_host = request.client.host if request.client else None
    mode = settings.auth_mode
    csrf_token = _get_app_csrf_token(request.app.state, settings)

    if mode == "local":
        if not is_loopback_host(client_host, settings):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Local mode only accepts loopback clients",
            )
        verify_local_host_header(request.headers, settings)
        return {
            "authenticated": True,
            "auth_mode": "local",
            "user_email": settings.default_user_email,
            "auth_user": settings.default_auth_user or "local",
            "csrf_token": csrf_token,
            "login_url": settings.login_url,
        }

    if mode == "token":
        admin_tok = _get_app_admin_token(request.app.state, settings)
        authenticated = False
        bearer = _extract_bearer_token(request.headers)
        if bearer is not None:
            authenticated = bool(bearer and admin_tok and hmac.compare_digest(bearer, admin_tok))
        else:
            authenticated = verify_session_cookie(request.cookies.get(SESSION_COOKIE_NAME), admin_tok)

        if authenticated:
            return {
                "authenticated": True,
                "auth_mode": "token",
                "user_email": settings.default_user_email,
                "auth_user": settings.default_auth_user or "local",
                "csrf_token": csrf_token,
                "login_url": settings.login_url,
            }
        return {
            "authenticated": False,
            "auth_mode": "token",
            "user_email": None,
            "auth_user": None,
            "csrf_token": None,
            "login_url": settings.login_url,
        }

    # proxy mode
    try:
        email = verify_proxy_headers(request.headers, client_host, settings)
        forwarded_user = request.headers.get("x-forwarded-user", "").strip()
        return {
            "authenticated": True,
            "auth_mode": "proxy",
            "user_email": email,
            "auth_user": forwarded_user or settings.default_auth_user,
            "csrf_token": csrf_token,
            "login_url": settings.login_url,
        }
    except HTTPException:
        return {
            "authenticated": False,
            "auth_mode": "proxy",
            "user_email": None,
            "auth_user": None,
            "csrf_token": None,
            "login_url": settings.login_url,
        }


@auth_router.post("/login")
async def auth_login(
    body: AuthLoginRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """Authenticate in token mode using MATRIX_ADMIN_TOKEN and issue an HttpOnly SameSite=Strict cookie."""
    verify_same_origin(request.headers)

    settings: Settings = request.app.state.settings
    if settings.auth_mode != "token":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token login is only enabled when auth_mode='token'",
        )

    expected_token = _get_app_admin_token(request.app.state, settings)
    provided = body.token.strip()
    if not expected_token or not provided or not hmac.compare_digest(provided, expected_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin token",
        )

    cookie_val = sign_session_cookie(expected_token)
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").strip().lower() == "https"
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=cookie_val,
        max_age=SESSION_MAX_AGE_SEC,
        path="/",
        httponly=True,
        samesite="strict",
        secure=is_https,
    )
    csrf_token = _get_app_csrf_token(request.app.state, settings)
    return {
        "ok": True,
        "authenticated": True,
        "auth_mode": "token",
        "user_email": settings.default_user_email,
        "auth_user": settings.default_auth_user or "local",
        "csrf_token": csrf_token,
    }


@auth_router.post("/logout")
async def auth_logout(
    request: Request,
    response: Response,
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    """Clear the mx_session authentication cookie (requires authentication + same-origin + CSRF/Bearer)."""
    verify_same_origin(request.headers)
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="strict",
    )
    return {"ok": True}
