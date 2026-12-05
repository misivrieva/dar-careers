"""Authenticate API requests and enforce browser session origin checks."""
from __future__ import annotations

import hmac
import threading
import time
from urllib.parse import urlsplit

import httpx
import jwt
from fastapi import Request
from starlette.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from .config import get_settings

_jwks: dict = {"keys": None, "at": 0.0}
_lock = threading.Lock()


class AccessConfigError(RuntimeError):
    pass


def check_config() -> None:
    s = get_settings()
    if (s.require_auth or s.google_client_id or s.google_client_secret or s.public_origin) and not s.google_login:
        raise AccessConfigError("Google login requires DAR_GOOGLE_CLIENT_ID, DAR_GOOGLE_CLIENT_SECRET and DAR_PUBLIC_ORIGIN")
    if s.google_login:
        origin = urlsplit(s.public_origin)
        if (not origin.hostname or origin.username is not None or origin.password is not None
                or origin.path or origin.query or origin.fragment
                or (origin.scheme != "https" and not (
                    not s.require_auth and origin.scheme == "http" and origin.hostname in {"localhost", "127.0.0.1", "::1"}
                ))):
            raise AccessConfigError("DAR_PUBLIC_ORIGIN must be an HTTPS origin without a trailing slash")
    if not s.google_login and bool(s.cf_access_team_domain) != bool(s.cf_access_aud):
        raise AccessConfigError("Cloudflare Access team domain and audience must be configured together")


def _keys(team: str):
    with _lock:
        if _jwks["keys"] and time.time() - _jwks["at"] < 3600:
            return _jwks["keys"]
        data = httpx.get(f"https://{team}/cdn-cgi/access/certs", timeout=10).json()
        _jwks["keys"] = {k["kid"]: jwt.algorithms.RSAAlgorithm.from_jwk(k) for k in data["keys"]}
        _jwks["at"] = time.time()
        return _jwks["keys"]


def verify_access_jwt(token: str) -> dict:
    s = get_settings()
    kid = jwt.get_unverified_header(token).get("kid")
    key = _keys(s.cf_access_team_domain).get(kid)
    if key is None:
        _jwks["keys"] = None  # key rotation: refetch once
        key = _keys(s.cf_access_team_domain).get(kid)
    claims = jwt.decode(token, key=key, algorithms=["RS256"], audience=s.cf_access_aud,
                        issuer=f"https://{s.cf_access_team_domain}", options={"require": ["exp", "sub"]})
    allowed = [e.strip().lower() for e in (s.allowed_emails or "").split(",") if e.strip()]
    if allowed and (claims.get("email") or "").lower() not in allowed:
        raise jwt.InvalidTokenError("email not allowed")
    return claims


def _is_local_direct(request: Request) -> bool:
    """A request made on this machine directly (not via Cloudflare). cloudflared always adds Cf-Connecting-Ip,
    so tunnelled traffic never counts as local even though it also arrives from 127.0.0.1."""
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "localhost") and "cf-connecting-ip" not in request.headers and "cf-ray" not in request.headers


async def guard(request: Request, call_next):
    s = get_settings()
    path = request.url.path
    if not path.startswith("/api") or path == "/api/health" or request.method == "OPTIONS":
        return await call_next(request)
    if s.api_shared_secret:
        got = request.headers.get("x-dar-secret", "")
        if not hmac.compare_digest(got.encode(), s.api_shared_secret.encode()):
            return JSONResponse({"detail": "unauthorised"}, status_code=401)
    if s.google_login:
        from .routes.auth import CALLBACK, session_user

        if request.method == "GET" and path in {"/api/auth/google", CALLBACK}:
            return await call_next(request)
        if request.method not in {"GET", "HEAD"} and request.headers.get("origin") != s.public_origin:
            return JSONResponse({"detail": "Request must come from DAR Careers."}, status_code=403)
        user_id = await run_in_threadpool(session_user, request)
        if user_id is None and not (request.method == "POST" and path == "/api/auth/logout"):
            return JSONResponse({"detail": "Sign in with Google to continue."}, status_code=401,
                                headers={"Cache-Control": "no-store"})
        request.state.google_user_id = user_id
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response
    if s.cf_access_team_domain and s.cf_access_aud:
        token = request.headers.get("cf-access-jwt-assertion") or request.cookies.get("CF_Authorization")
        authorization = request.headers.get("authorization", "")
        if not token and authorization.startswith("Bearer "):
            token = authorization[7:]
        if not token:
            return JSONResponse({"detail": "unauthorised"}, status_code=401)
        try:
            claims = await run_in_threadpool(verify_access_jwt, token)
            subject = claims.get("sub")
            if not isinstance(subject, str) or not subject.strip() or len(subject) > 255:
                raise jwt.InvalidTokenError("missing user subject")
            request.state.identity = (s.cf_access_team_domain, subject)
        except Exception:
            return JSONResponse({"detail": "unauthorised"}, status_code=401)
    return await call_next(request)
