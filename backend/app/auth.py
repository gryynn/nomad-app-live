"""
PocketID OIDC + local JWT authentication for NOMAD API.

Flow:
1. /api/auth/login → redirect to PocketID authorize
2. PocketID → /api/auth/callback?code=xxx
3. Backend exchanges code for tokens, validates ID token via JWKS
4. Backend mints a local HS256 JWT (24h expiry)
5. Redirects to frontend with ?oidc_token=xxx
6. Frontend stores token, sends as Bearer on all API calls
"""

import time
import secrets
from datetime import datetime, timezone, timedelta

import jwt
from jwt import PyJWK
import httpx
from fastapi import Header, HTTPException
from app.config import (
    OIDC_ISSUER_URL,
    OIDC_CLIENT_ID,
    OIDC_CLIENT_SECRET,
    OIDC_REDIRECT_URI,
    APP_JWT_SECRET,
    SUPABASE_JWT_SECRET,
    SUPABASE_URL,
    SUPABASE_SERVICE_KEY,
)

# ─── OIDC Discovery + JWKS cache ─────────────────────
_oidc_config = None
_jwks_keys = None


async def get_oidc_config() -> dict:
    """Fetch and cache OIDC discovery document."""
    global _oidc_config
    if _oidc_config:
        return _oidc_config
    url = f"{OIDC_ISSUER_URL}/.well-known/openid-configuration"
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        _oidc_config = resp.json()
    return _oidc_config


async def get_jwks_keys() -> list:
    """Fetch JWKS keys via httpx (bypasses urllib 403 from Cloudflare)."""
    global _jwks_keys
    if _jwks_keys:
        return _jwks_keys
    jwks_uri = f"{OIDC_ISSUER_URL}/.well-known/jwks.json"
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(jwks_uri)
        resp.raise_for_status()
        data = resp.json()
    _jwks_keys = data.get("keys", [])
    return _jwks_keys


async def validate_id_token(id_token: str) -> dict:
    """Validate a PocketID ID token using JWKS (RS256), fetched via httpx."""
    keys = await get_jwks_keys()

    # Find the matching key by kid
    header = jwt.get_unverified_header(id_token)
    kid = header.get("kid")
    key_data = None
    for k in keys:
        if k.get("kid") == kid:
            key_data = k
            break
    if not key_data:
        raise ValueError(f"No matching JWKS key for kid={kid}")

    signing_key = PyJWK(key_data)
    payload = jwt.decode(
        id_token,
        signing_key.key,
        algorithms=["RS256"],
        audience=OIDC_CLIENT_ID,
        issuer=OIDC_ISSUER_URL,
    )
    return payload


# ─── CSRF state store (in-memory, TTL 5min) ──────────
_pending_states = {}


def create_auth_state(client: str = "web") -> str:
    """Generate and store a CSRF state parameter, remembering which client
    (``web`` PWA or ``mobile`` APK) started the login."""
    state = secrets.token_urlsafe(32)
    _pending_states[state] = (time.time(), client)
    # Cleanup expired states (> 5 min)
    cutoff = time.time() - 300
    for k in list(_pending_states):
        if _pending_states[k][0] < cutoff:
            del _pending_states[k]
    return state


def verify_auth_state(state: str) -> str | None:
    """Verify and consume a CSRF state parameter. Returns the client that
    started the login (``web``/``mobile``), or None if invalid/expired."""
    entry = _pending_states.pop(state, None)
    if entry is None:
        return None
    ts, client = entry
    return client if (time.time() - ts) < 300 else None


# ─── PocketID → Supabase Auth identity ───────────────

async def resolve_canonical_user_id(sub: str, email: str) -> str:
    """Map a PocketID identity to the Supabase Auth UUID that owns the data.

    1. static map (legacy), 2. Supabase Auth user with the same email
    (admin API, service key), 3. fall back to the PocketID ``sub``.
    Matching by email lets any household member log in with PocketID and
    land on their own data, without a hand-maintained table."""
    if sub in _POCKETID_TO_SUPABASE:
        return _POCKETID_TO_SUPABASE[sub]
    if email and SUPABASE_URL and SUPABASE_SERVICE_KEY:
        try:
            headers = {
                "apikey": SUPABASE_SERVICE_KEY,
                "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
            }
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    f"{SUPABASE_URL}/auth/v1/admin/users",
                    params={"page": 1, "per_page": 1000},
                    headers=headers,
                )
            if resp.status_code == 200:
                for u in resp.json().get("users", []):
                    if (u.get("email") or "").lower() == email.lower():
                        return u["id"]
            else:
                print(f"[AUTH] Supabase user lookup failed: {resp.status_code}")
        except Exception as e:  # network: fall back below
            print(f"[AUTH] Supabase user lookup error: {e}")
    return sub


# ─── Local JWT (issued by this backend) ──────────────

def create_access_token(user_id: str, email: str, expires_hours: int = 24) -> str:
    """Mint a local HS256 JWT after successful OIDC authentication."""
    payload = {
        "sub": user_id,
        "email": email,
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(hours=expires_hours),
    }
    return jwt.encode(payload, APP_JWT_SECRET, algorithm="HS256")


def _decode_supabase_jwt(token: str) -> dict | None:
    """Try to decode as a Supabase access_token (HS256 signed with the project's
    JWT secret). Returns the payload dict on success, None on any failure.
    Used as a fallback in `get_current_user` so the mobile app can authenticate
    via Supabase Auth without minting a local JWT first.

    We don't check `aud` or `iss` via pyjwt because they vary by deployment
    (self-hosted Supabase has a different issuer than cloud, audience differs
    between `authenticated` and `anon`). Instead we explicitly require
    `role == "authenticated"` so anon/service tokens cannot access protected
    routes."""
    if not SUPABASE_JWT_SECRET:
        return None
    try:
        payload = jwt.decode(
            token,
            SUPABASE_JWT_SECRET,
            algorithms=["HS256"],
            options={"verify_aud": False, "verify_iss": False},
        )
    except (jwt.InvalidTokenError, jwt.DecodeError):
        return None
    if payload.get("role") != "authenticated":
        return None
    return payload


# ─── Audio access tokens (signed URLs for /api/audio/{id}) ────────

def create_audio_token(session_id: str, expires_minutes: int = 15) -> str:
    """Mint a short-lived JWT that grants read access to one specific session's audio.

    Used to embed in audio_url so external services (Groq/Deepgram) and HTML5 <audio>
    players can fetch the file without an Authorization header — but only briefly,
    and only for the exact session_id signed.
    """
    payload = {
        "scope": "audio:read",
        "sid": session_id,
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(minutes=expires_minutes),
    }
    return jwt.encode(payload, APP_JWT_SECRET, algorithm="HS256")


def verify_audio_token(token: str, session_id: str) -> bool:
    """True iff `token` is a valid audio token for `session_id`. Constant-time-ish."""
    if not token or not APP_JWT_SECRET:
        return False
    try:
        payload = jwt.decode(token, APP_JWT_SECRET, algorithms=["HS256"])
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return False
    return payload.get("scope") == "audio:read" and payload.get("sid") == session_id


async def get_current_user(authorization: str = Header(None)) -> dict:
    """Validate the Bearer token. Accepts either:
    - a local APP_JWT_SECRET-signed token (PocketID OIDC web flow), or
    - a Supabase access_token (mobile / future Supabase-Auth web flow).
    Raises 401 if neither matches."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid authorization header")

    token = authorization[7:]  # strip "Bearer "

    if not APP_JWT_SECRET:
        raise HTTPException(status_code=500, detail="Auth not configured (missing APP_JWT_SECRET)")

    # 1. Try the local (PocketID-issued) JWT first
    payload = None
    try:
        payload = jwt.decode(token, APP_JWT_SECRET, algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        # 2. Fall back to Supabase access_token
        payload = _decode_supabase_jwt(token)
        if payload is None:
            raise HTTPException(status_code=401, detail="Invalid token")

    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Token missing user ID")

    # Map legacy PocketID `sub` values to their canonical Supabase Auth UUID
    # so the same person sees the same data whether they log in via OIDC web
    # or via Supabase Auth (mobile). Add entries here as users migrate.
    user_id = _POCKETID_TO_SUPABASE.get(user_id, user_id)

    # Supabase tokens carry email at top level; PocketID-minted ones do too.
    email = payload.get("email") or payload.get("user_metadata", {}).get("email", "")

    return {"id": user_id, "email": email}


# PocketID `sub` → Supabase Auth UUID. Keep this list short — when many users
# migrate, move to a DB-backed table.
_POCKETID_TO_SUPABASE = {
    # martin.greengraham@gmail.com
    "1750a138-e618-46b8-ac40-1aa2b62d9e81": "f7d87f74-5ba1-4d10-adbc-06cbdd06722e",
}


async def get_optional_user(authorization: str = Header(None)) -> dict | None:
    """Same as get_current_user but returns None instead of 401."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    try:
        return await get_current_user(authorization)
    except HTTPException:
        return None
