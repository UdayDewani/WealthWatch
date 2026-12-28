"""Shared injected runtime singletons and cross-router helpers for web routes."""
from __future__ import annotations

from typing import Any, Optional

from fastapi import HTTPException

from data.database import WealthDatabase
from data.redis_cache import RedisCache

# Injected by main.py during lifespan startup (or by tests via web.routes.set_*)
db:           Optional[WealthDatabase] = None
cache:        Optional[RedisCache]     = None
upstox:       Any = None
ws_manager:   Any = None
news_fetcher: Any = None
langgraph:    Any = None   # run_market_analysis coroutine
broadcast_fn: Any = None   # broadcast_once coroutine

# In-memory fallback for single-use Upstox OAuth CSRF state tokens when Redis is offline
oauth_states: dict[str, tuple[float, dict]] = {}


async def verify_client_ownership(client_id: int, wm: dict) -> dict:
    """Return the client record if it belongs to the logged-in WM, else raise 404."""
    wm_id = int(wm["sub"])
    client = await db.get_client_by_id(client_id, wm_id)
    if not client:
        raise HTTPException(status_code=404, detail="Client not found")
    return client
