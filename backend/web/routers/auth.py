"""Authentication, WM profile, and Upstox OAuth routes."""
from __future__ import annotations

import asyncio
import secrets
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from auth.dependencies import require_wm
from auth.jwt_handler import create_token, hash_password, verify_password
from web import state as app_state

router = APIRouter()

_OAUTH_STATE_TTL = 600  # 10 minutes


class WMRegister(BaseModel):
    name: str
    email: str
    password: str


class LoginRequest(BaseModel):
    email: str
    password: str


# ── Auth & WM profile ─────────────────────────────────────────────────────

@router.post("/api/auth/register")
async def register_wm(body: WMRegister):
    """Register a new wealth manager account."""
    existing = await app_state.db.get_wm_by_email(body.email)
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")
    wm_id = await app_state.db.create_wm(
        name=body.name,
        email=body.email,
        password_hash=hash_password(body.password),
    )
    token = create_token({"sub": str(wm_id), "role": "wm", "email": body.email})
    return {"token": token, "role": "wm", "name": body.name, "email": body.email}


@router.post("/api/auth/wm-login")
async def wm_login(body: LoginRequest):
    """Wealth manager login."""
    wm = await app_state.db.get_wm_by_email(body.email)
    if not wm or not verify_password(body.password, wm["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    token = create_token({"sub": str(wm["id"]), "role": "wm", "email": wm["email"]})
    return {"token": token, "role": "wm", "name": wm["name"], "email": wm["email"]}


@router.post("/api/auth/client-login")
async def client_login(body: LoginRequest):
    """Client portal login."""
    client = await app_state.db.get_client_by_email(body.email)
    if not client or not verify_password(body.password, client["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    token = create_token({"sub": str(client["id"]), "role": "client", "wm_id": client["wm_id"]})
    return {"token": token, "role": "client", "name": client["name"], "email": client["email"]}


@router.get("/api/wm/me")
async def wm_me(wm=Depends(require_wm)):
    wm_data = await app_state.db.get_wm_by_id(int(wm["sub"]))
    if not wm_data:
        raise HTTPException(404, "WM not found")
    return wm_data


# ── Upstox OAuth ──────────────────────────────────────────────────────────

def _prune_oauth_states() -> None:
    now = time.monotonic()
    expired = [k for k, (exp, _) in app_state.oauth_states.items() if exp <= now]
    for k in expired:
        app_state.oauth_states.pop(k, None)


async def _store_oauth_state(oauth_state: str, wm_id: int) -> None:
    payload = {"wm_id": wm_id, "created_at": time.time()}
    if app_state.cache and app_state.cache.is_available:
        stored = await app_state.cache.set_oauth_state(oauth_state, payload, ttl=_OAUTH_STATE_TTL)
        if stored:
            return
    _prune_oauth_states()
    app_state.oauth_states[oauth_state] = (time.monotonic() + _OAUTH_STATE_TTL, payload)


async def _consume_oauth_state(oauth_state: str) -> Optional[dict]:
    if not oauth_state:
        return None
    if app_state.cache and app_state.cache.is_available:
        data = await app_state.cache.consume_oauth_state(oauth_state)
        if data:
            return data
    _prune_oauth_states()
    entry = app_state.oauth_states.pop(oauth_state, None)
    if not entry:
        return None
    expires_at, data = entry
    if time.monotonic() >= expires_at:
        return None
    return data


@router.get("/auth")
async def upstox_auth(
    request: Request,
    format: Optional[str] = None,
    wm=Depends(require_wm),
):
    if not app_state.upstox:
        raise HTTPException(503, "Upstox client not configured")
    if not getattr(app_state.upstox, "is_configured", True):
        raise HTTPException(
            status_code=400,
            detail=(
                "Upstox API credentials are set to default placeholders in backend/.env. "
                "To resolve error UDAPI100068: "
                "1) Set your valid UPSTOX_API_KEY (Client ID) and UPSTOX_SECRET_KEY in backend/.env. "
                f"2) In the Upstox Developer Console (https://developer.upstox.com), configure your App's Redirect URL to exactly match: {app_state.upstox._redirect}"
            ),
        )
    oauth_state = secrets.token_urlsafe(32)
    await _store_oauth_state(oauth_state, int(wm["sub"]))
    auth_url = app_state.upstox.build_auth_url(oauth_state)
    if format == "json" or "application/json" in request.headers.get("accept", ""):
        return {"auth_url": auth_url}
    return RedirectResponse(auth_url)


@router.get("/callback")
async def upstox_callback(code: Optional[str] = None, state: Optional[str] = None):
    if not app_state.upstox:
        raise HTTPException(500, "Upstox not configured")
    if not state or not await _consume_oauth_state(state):
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")
    if not code:
        raise HTTPException(status_code=400, detail="Missing OAuth authorization code")
    await app_state.upstox.exchange_code(code)
    # Immediately trigger a market data broadcast so the Dashboard
    # gets live data right away instead of waiting for the next 60s tick
    if app_state.broadcast_fn:
        asyncio.create_task(app_state.broadcast_fn())
    return RedirectResponse("http://localhost:3000/manager/dashboard")
