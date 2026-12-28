"""
Aggregates all feature routers for WealthWatch 2.0 and exposes runtime
singleton setters used by main.py and tests.
"""
from __future__ import annotations

from fastapi import APIRouter

from web import state
from web.routers import auth, clients, goals, market, news, portfolio, reports, ws

router = APIRouter()

router.include_router(auth.router)
router.include_router(clients.router)
router.include_router(portfolio.router)
router.include_router(reports.router)
router.include_router(goals.router)
router.include_router(market.router)
router.include_router(news.router)
router.include_router(ws.router)


# ── Injected singleton setters (called by main.py and tests) ──────────────

def set_db(db):           state.db = db
def set_cache(c):         state.cache = c
def set_upstox(u):        state.upstox = u
def set_ws_manager(m):    state.ws_manager = m
def set_news_fetcher(n):  state.news_fetcher = n
def set_langgraph(fn):    state.langgraph = fn
def set_broadcast_fn(fn): state.broadcast_fn = fn


_oauth_states = state.oauth_states


def __getattr__(name: str):
    _state_map = {
        "_db": "db",
        "_cache": "cache",
        "_upstox": "upstox",
        "_ws_manager": "ws_manager",
        "_news_fetcher": "news_fetcher",
        "_langgraph": "langgraph",
        "_broadcast_fn": "broadcast_fn",
    }
    if name in _state_map:
        return getattr(state, _state_map[name])
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
