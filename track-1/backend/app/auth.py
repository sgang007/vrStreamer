"""Authentication — REAL sign-up/sign-in, a one-click demo session and mock SSO.

Ships working end to end: pbkdf2-hashed passwords, JWT bearer tokens, a `require_user`
dependency for protected routes, and `api/auth/demo` which signs the seeded demo user in
without a credential form. Extend users with app-specific fields via `app.db` — do NOT
rebuild or duplicate this module.

Routes (all under the /api prefix the proxy expects):
    POST api/auth/signup        {email, password, name?}  -> {token, user, csrf_token}
    POST api/auth/signin        {email, password}         -> {token, user, csrf_token}
    POST api/auth/demo                                    -> {token, user, csrf_token}
    POST api/auth/sso/start     {provider, email?}        -> {sso_url, state, request_id}
    POST api/auth/sso/callback  {state, code?}            -> {token, user, csrf_token}
    POST api/auth/signout                                 -> clears the session cookie
    GET  api/auth/me            (Authorization: Bearer)   -> user

Session transport — the JWT is returned TWO ways and both stay valid:
  * in the JSON body as `token` (what the frontend sends as `Authorization: Bearer …`);
  * in a secure HTTP-only `cl_session` cookie (httponly, samesite=lax) so a page reload
    survives without touching localStorage.
Because a cookie travels automatically, cookie auth is only honoured when the request also
echoes the readable `cl_csrf` cookie back in the `X-CSRF-Token` header (the standard
double-submit defence). Requests carrying an `Authorization` header ignore cookies
entirely, so nothing about the bearer flow changes.

The SSO identity provider is a MOCK: deterministic, local, no network call is ever made.
"""

import hashlib
import os
import secrets
import time

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app import db

# Stable per-deploy signing key: injected by the environment in preview/production; the
# fallback keeps local dev running (set a real APP_SECRET_KEY when deploying).
SECRET_KEY = os.environ.get("APP_SECRET_KEY") or "dev-secret-change-me"
TOKEN_TTL_SECONDS = 7 * 24 * 3600
_PBKDF2_ITERATIONS = 200_000

DEMO_EMAIL = "demo@example.com"
DEMO_NAME = "Demo User"

# Session cookies. `cl_session` is HTTP-only (JavaScript can never read the JWT);
# `cl_csrf` is deliberately readable so the client can echo it in X-CSRF-Token.
SESSION_COOKIE = "cl_session"
CSRF_COOKIE = "cl_csrf"
CSRF_HEADER = "x-csrf-token"
# Secure cookies require HTTPS — off by default so http://localhost previews still work.
COOKIE_SECURE = (os.environ.get("APP_COOKIE_SECURE") or "").lower() in ("1", "true", "yes")

SSO_STATE_TTL_SECONDS = 10 * 60
SSO_ISSUER_BASE = "https://idp.cloudlaunch.dev/mock"
SSO_REQUESTS = "sso_requests"

router = APIRouter(prefix="/api/auth", tags=["auth"])


class SignupIn(BaseModel):
    email: str = Field(min_length=3)
    password: str = Field(min_length=6)
    name: str = ""


class SigninIn(BaseModel):
    email: str
    password: str


class SSOStartIn(BaseModel):
    provider: str = "okta-sso"
    email: str = ""
    redirect_uri: str = "/auth/callback"


class SSOCallbackIn(BaseModel):
    state: str = ""
    request_id: str = ""
    code: str = ""
    email: str = ""


def _hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt),
                                 _PBKDF2_ITERATIONS).hex()
    return f"{salt}${digest}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
    except ValueError:
        return False
    return secrets.compare_digest(_hash_password(password, salt), stored)


def _public_user(user: dict) -> dict:
    return {k: v for k, v in user.items() if k != "password_hash"}


def _issue_token(user: dict) -> str:
    now = int(time.time())
    return jwt.encode({"sub": user["id"], "email": user["email"], "iat": now,
                       "exp": now + TOKEN_TTL_SECONDS}, SECRET_KEY, algorithm="HS256")


def set_session_cookies(response: Response, token: str, csrf_token: str) -> None:
    """Attach the HTTP-only session cookie + its readable CSRF companion."""
    response.set_cookie(SESSION_COOKIE, token, max_age=TOKEN_TTL_SECONDS, path="/",
                        httponly=True, samesite="lax", secure=COOKIE_SECURE)
    response.set_cookie(CSRF_COOKIE, csrf_token, max_age=TOKEN_TTL_SECONDS, path="/",
                        httponly=False, samesite="lax", secure=COOKIE_SECURE)


def clear_session_cookies(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")


def _session(user: dict, response: Response | None = None, **extra) -> dict:
    """The one session shape every sign-in path returns (bearer token + cookie)."""
    token = _issue_token(user)
    csrf_token = secrets.token_urlsafe(24)
    if response is not None:
        set_session_cookies(response, token, csrf_token)
    return {"token": token, "user": _public_user(user), "csrf_token": csrf_token,
            "token_type": "bearer", "expires_in": TOKEN_TTL_SECONDS, **extra}


def _cookie_token(request: Request | None) -> str:
    """The cookie session, but only for requests that pass the double-submit CSRF check."""
    if request is None:
        return ""
    token = request.cookies.get(SESSION_COOKIE) or ""
    if not token:
        return ""
    csrf_cookie = request.cookies.get(CSRF_COOKIE) or ""
    csrf_header = request.headers.get(CSRF_HEADER) or ""
    if not csrf_cookie or not secrets.compare_digest(csrf_cookie, csrf_header):
        return ""
    return token


def require_user(authorization: str = Header(default=""),
                 request: Request = None) -> dict:
    """FastAPI dependency for protected routes: `user: dict = Depends(require_user)`.

    Prefers the `Authorization: Bearer …` header; falls back to the HTTP-only session
    cookie when no header is present (and the CSRF header matches).
    """
    if authorization.lower().startswith("bearer "):
        token = authorization[7:]
    else:
        token = _cookie_token(request)
        if not token:
            raise HTTPException(401, "missing bearer token")
    try:
        claims = jwt.decode(token, SECRET_KEY, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(401, "invalid or expired token")
    user = db.find_one("users", {"id": claims.get("sub")})
    if not user:
        raise HTTPException(401, "user no longer exists")
    return _public_user(user)


def ensure_demo_user() -> dict:
    user = db.find_one("users", {"email": DEMO_EMAIL})
    if user:
        return user
    return db.insert("users", {
        "email": DEMO_EMAIL,
        "name": DEMO_NAME,
        "is_demo": True,
        "password_hash": _hash_password(secrets.token_urlsafe(16)),  # never signed in by password
        "created_at": int(time.time()),
    })


@router.post("/signup")
def signup(body: SignupIn, response: Response):
    email = body.email.strip().lower()
    if "@" not in email:
        raise HTTPException(422, "enter a valid email address")
    if db.find_one("users", {"email": email}):
        raise HTTPException(409, "an account with this email already exists")
    user = db.insert("users", {
        "email": email,
        "name": body.name.strip() or email.split("@")[0],
        "is_demo": False,
        "password_hash": _hash_password(body.password),
        "created_at": int(time.time()),
    })
    _record_auth_event(user["id"], "signup")
    return _session(user, response)


@router.post("/signin")
def signin(body: SigninIn, response: Response):
    user = db.find_one("users", {"email": body.email.strip().lower()})
    if not user or not _verify_password(body.password, user.get("password_hash") or ""):
        raise HTTPException(401, "invalid email or password")
    _record_auth_event(user["id"], "signin")
    return _session(user, response)


@router.post("/demo")
def demo_signin(response: Response):
    """One-click demo session — the frontend's "Continue as demo user" button."""
    return _session(ensure_demo_user(), response)


@router.post("/signout")
def signout(response: Response):
    """Drop the session cookie. Bearer tokens stay valid until they expire."""
    clear_session_cookies(response)
    return {"signed_out": True}


@router.get("/me")
def me(user: dict = Depends(require_user)):
    return user


# ================================================================ mock SSO / OAuth

def _record_auth_event(user_id: str, event_type: str, provider: str = "password",
                       status: str = "success") -> None:
    """Append to the shared auth event log (owned by app.routes.access).

    Imported lazily: `app.routes.access` imports this module, so a top-level import here
    would be circular. Never raises — logging must not break a sign-in.
    """
    try:
        from app.routes.access import record_auth_event

        record_auth_event(user_id, event_type, status=status, provider=provider)
    except Exception:  # pragma: no cover - defensive
        pass


def resolve_sso_provider(provider: str) -> dict:
    """Look a provider up in `auth_providers`, falling back to a synthetic mock entry."""
    key = (provider or "").strip().lower() or "okta-sso"
    for candidate in (key, f"{key}-sso", f"{key}-oauth"):
        row = db.find_one("auth_providers", {"id": candidate})
        if row:
            return row
    for row in db.find("auth_providers", limit=100):
        if (row.get("name") or "").lower() == key:
            return row
    slug = key.replace("-sso", "").replace("-oauth", "")
    return {"id": f"{slug}-sso", "name": slug.replace("-", " ").title() + " SSO",
            "type": "sso", "enabled": True, "mock": True}


def mock_idp_assertion(provider: dict, *, email: str = "", code: str = "") -> dict:
    """The identity a mock IdP would assert. Deterministic — no network, ever."""
    slug = (provider.get("id") or "sso").replace("-sso", "").replace("-oauth", "")
    address = (email or "").strip().lower() or f"{slug}-user@example.com"
    subject = hashlib.sha256(f"{provider.get('id')}|{address}".encode()).hexdigest()[:24]
    return {
        "provider": provider.get("id", ""),
        "provider_name": provider.get("name", ""),
        "subject": subject,
        "email": address,
        "name": address.split("@")[0].replace(".", " ").title(),
        "issuer": f"{SSO_ISSUER_BASE}/{slug}",
        "code": code,
        "email_verified": True,
    }


def provision_identity(assertion: dict) -> dict:
    """Create the user for an assertion, or link the assertion onto the existing one."""
    email = assertion["email"]
    user = db.find_one("users", {"email": email})
    linked = {
        "auth_provider": assertion["provider"],
        "preferred_auth_provider": assertion["provider"],
        "sso_subject": assertion["subject"],
        "sso_issuer": assertion["issuer"],
        "last_signin_at": int(time.time()),
    }
    if user:
        db.update("users", {"id": user["id"]}, linked)
        return db.find_one("users", {"id": user["id"]}) or {**user, **linked}
    return db.insert("users", {
        "email": email,
        "name": assertion["name"],
        "is_demo": False,
        "is_admin": False,
        "is_placeholder": False,
        "password_hash": _hash_password(secrets.token_urlsafe(16)),
        "created_at": int(time.time()),
        **linked,
    })


@router.post("/sso/start")
def sso_start(body: SSOStartIn):
    """Begin a mock SSO handshake: mint a CSRF state and the IdP URL to redirect to."""
    provider = resolve_sso_provider(body.provider)
    state = secrets.token_urlsafe(24)
    now = int(time.time())
    row = db.insert(SSO_REQUESTS, {
        "state": state,
        "provider": provider["id"],
        "email": (body.email or "").strip().lower(),
        "redirect_uri": body.redirect_uri or "/auth/callback",
        "used": False,
        "created_at": now,
        "expires_at": now + SSO_STATE_TTL_SECONDS,
    })
    slug = provider["id"].replace("-sso", "").replace("-oauth", "")
    return {
        "request_id": row["id"],
        "state": state,
        "provider": provider["id"],
        "provider_name": provider.get("name", ""),
        "sso_url": (f"{SSO_ISSUER_BASE}/{slug}/authorize?client_id=cloudlaunch-studio"
                    f"&response_type=code&redirect_uri={row['redirect_uri']}"
                    f"&state={state}&scope=openid+email+profile"),
        "redirect_uri": row["redirect_uri"],
        "expires_in": SSO_STATE_TTL_SECONDS,
        "mock": True,
    }


@router.post("/sso/callback")
def sso_callback(body: SSOCallbackIn, response: Response):
    """Complete the handshake: validate the state, provision/link the user, sign them in."""
    row = None
    if body.state:
        row = db.find_one(SSO_REQUESTS, {"state": body.state})
    elif body.request_id:
        row = db.find_one(SSO_REQUESTS, {"id": body.request_id})
    if not row:
        raise HTTPException(400, "invalid sso state — restart the sign-in flow")
    if row.get("used"):
        raise HTTPException(400, "this sso state was already used — restart the sign-in flow")
    if int(row.get("expires_at") or 0) < int(time.time()):
        raise HTTPException(400, "sso state expired — restart the sign-in flow")

    provider = resolve_sso_provider(row.get("provider", ""))
    assertion = mock_idp_assertion(provider, email=body.email or row.get("email", ""),
                                   code=body.code)
    user = provision_identity(assertion)
    db.update(SSO_REQUESTS, {"id": row["id"]},
              {"used": True, "code": body.code, "user_id": user["id"],
               "completed_at": int(time.time())})
    _record_auth_event(user["id"], "signin", provider=provider["id"])
    return _session(user, response, provider=provider["id"],
                    provider_name=provider.get("name", ""))
