"""Same-origin Google OpenID Connect sign-in and revocable browser sessions."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import timedelta
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from ..config import Settings, get_settings
from ..database import SessionLocal, get_db
from ..models import LoginSession, now
from ..services.notifications import record_verified_email
from .deps import account_user

router = APIRouter(prefix="/api/auth")
ISSUER = "https://accounts.google.com"
AUTHORIZE = f"{ISSUER}/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
KEYS = jwt.PyJWKClient("https://www.googleapis.com/oauth2/v3/certs", timeout=5)
SESSION_COOKIE = "dar_session"
STATE_COOKIE = "dar_oauth"
SESSION_AGE = timedelta(hours=12)
STATE_AGE = timedelta(minutes=10)
CALLBACK = "/api/auth/google/callback"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _state_key(s: Settings) -> bytes:
    return hmac.digest(s.google_client_secret.encode(), b"DAR Careers Google state v1", "sha256")


def _cookie(s: Settings) -> dict:
    return {"httponly": True, "samesite": "lax", "secure": s.public_origin.startswith("https://")}


def session_user(request: Request) -> int | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    with SessionLocal() as db:
        session = db.get(LoginSession, _hash(token))
        return session.user_id if session and session.expires_at > now() else None


@router.get("/google")
def google_start():
    s = get_settings()
    if not s.google_login:
        raise HTTPException(404, "Google sign-in is unavailable.")
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    cookie = jwt.encode({"state": state, "nonce": nonce, "verifier": verifier, "exp": now() + STATE_AGE},
                        _state_key(s), algorithm="HS256")
    query = urlencode({
        "client_id": s.google_client_id, "redirect_uri": s.public_origin + CALLBACK,
        "response_type": "code", "scope": "openid email", "state": state, "nonce": nonce,
        "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "select_account",
    })
    response = RedirectResponse(f"{AUTHORIZE}?{query}", status_code=303)
    response.set_cookie(STATE_COOKIE, cookie, max_age=int(STATE_AGE.total_seconds()), path=CALLBACK, **_cookie(s))
    response.headers["Cache-Control"] = "no-store"
    return response


def _google_claims(code: str, verifier: str, s: Settings) -> dict:
    response = httpx.post(TOKEN_ENDPOINT, data={
        "client_id": s.google_client_id, "client_secret": s.google_client_secret,
        "redirect_uri": s.public_origin + CALLBACK, "grant_type": "authorization_code",
        "code": code, "code_verifier": verifier,
    }, timeout=10)
    response.raise_for_status()
    token = response.json()["id_token"]
    key = KEYS.get_signing_key_from_jwt(token)
    return jwt.decode(token, key.key, algorithms=["RS256"], audience=s.google_client_id,
                      issuer=[ISSUER, "accounts.google.com"], options={"require": ["exp", "iat", "sub", "nonce"]})


@router.get("/google/callback")
def google_callback(request: Request, code: str = "", state: str = "", db: Session = Depends(get_db)):
    s = get_settings()
    if not s.google_login:
        raise HTTPException(404, "Google sign-in is unavailable.")
    response = RedirectResponse("/?login=failed", status_code=303)
    response.delete_cookie(STATE_COOKIE, path=CALLBACK, **_cookie(s))
    response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    try:
        flow = jwt.decode(request.cookies.get(STATE_COOKIE, ""), _state_key(s), algorithms=["HS256"],
                          options={"require": ["exp", "state", "nonce", "verifier"]})
        if not code or not hmac.compare_digest(state.encode(), flow["state"].encode()):
            return response
        claims = _google_claims(code, flow["verifier"], s)
        if claims["nonce"] != flow["nonce"] or claims.get("email_verified") is not True:
            return response
        if claims.get("azp", s.google_client_id) != s.google_client_id:
            return response
        subject = claims["sub"]
        if not isinstance(subject, str) or not 0 < len(subject) <= 255:
            return response
    except (httpx.HTTPError, jwt.PyJWTError, ValueError, KeyError, TypeError):
        return response

    user = account_user(db, ISSUER, subject)
    record_verified_email(db, user.id, claims.get("email"))
    old_token = request.cookies.get(SESSION_COOKIE)
    if old_token:
        db.query(LoginSession).filter_by(token_hash=_hash(old_token)).delete()
    db.query(LoginSession).filter(LoginSession.expires_at <= now()).delete()
    token = secrets.token_urlsafe(32)
    db.add(LoginSession(token_hash=_hash(token), user_id=user.id, expires_at=now() + SESSION_AGE))
    db.commit()
    response.headers["Location"] = "/"
    response.set_cookie(SESSION_COOKIE, token, max_age=int(SESSION_AGE.total_seconds()), **_cookie(s))
    return response


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    s = get_settings()
    if not s.google_login:
        raise HTTPException(404, "Google sign-in is unavailable.")
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        db.query(LoginSession).filter_by(token_hash=_hash(token)).delete()
        db.commit()
    response = JSONResponse({"signed_out": True}, headers={"Cache-Control": "no-store"})
    response.delete_cookie(SESSION_COOKIE, **_cookie(s))
    return response
