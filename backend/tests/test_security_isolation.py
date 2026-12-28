"""
Security & multi-tenant isolation tests for WealthWatch backend.

Uses an isolated temporary SQLite database per test and mocks all external
services (Redis, Upstox, yfinance, Gemini/LangGraph, news fetcher, email/report
background task). No live network or local services are required.

Run from d:\\Projects\\WealthWatch\\backend:
    python -m pytest tests/test_security_isolation.py -v
"""
from __future__ import annotations

import os
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import aiosqlite
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from jose import jwt
from starlette.websockets import WebSocketDisconnect

# Allow importing backend modules from this directory
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

# Ensure a strong ephemeral JWT_SECRET is set before importing config/auth
# (does not modify .env; overrides only when env var is missing/placeholder).
_KNOWN_PLACEHOLDERS = {
    "wealthwatch-super-secret-change-in-prod",
    "wealthwatch-dev-secret-change-in-prod",
}
if not os.environ.get("JWT_SECRET") or os.environ["JWT_SECRET"].strip().lower() in _KNOWN_PLACEHOLDERS:
    os.environ["JWT_SECRET"] = secrets.token_urlsafe(32)

from auth.jwt_handler import create_token, hash_password  # noqa: E402
from config import JWT_ALGORITHM, JWT_SECRET  # noqa: E402
from data.database import WealthDatabase  # noqa: E402
from web import routes  # noqa: E402
from web.routers import portfolio as portfolio_router  # noqa: E402
from web.routers import reports as reports_router  # noqa: E402
from web.ws_manager import ConnectionManager  # noqa: E402


# ── Helpers ────────────────────────────────────────────────────────────────

def _auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _make_expired_token(payload: dict) -> str:
    data = payload.copy()
    data["exp"] = datetime.now(timezone.utc) - timedelta(hours=1)
    return jwt.encode(data, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _make_wrong_secret_token(payload: dict) -> str:
    data = payload.copy()
    data["exp"] = datetime.now(timezone.utc) + timedelta(hours=1)
    return jwt.encode(data, "wrong-secret-" + secrets.token_urlsafe(24), algorithm=JWT_ALGORITHM)


# ── Fixtures ───────────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def env(tmp_path):
    """
    Create a fresh temporary SQLite DB with two wealth managers (A & B),
    one client per manager, and seeded deposit/investment/goal/report rows.
    Mocks all external services and restores route singletons on teardown.
    """
    db_path = tmp_path / "test_wealthwatch.db"
    db = WealthDatabase()
    db._db = await aiosqlite.connect(str(db_path))
    db._db.row_factory = aiosqlite.Row
    await db._db.execute("PRAGMA journal_mode=WAL")
    await db._db.execute("PRAGMA foreign_keys=ON")
    await db._create_tables()
    await db._db.commit()

    # Save previous module singletons to avoid cross-test pollution
    prev = {
        "db": routes._db,
        "cache": routes._cache,
        "upstox": routes._upstox,
        "ws_manager": routes._ws_manager,
        "news_fetcher": routes._news_fetcher,
        "langgraph": routes._langgraph,
        "broadcast_fn": routes._broadcast_fn,
    }
    routes._oauth_states.clear()

    # Mock all external services
    mock_cache = MagicMock()
    mock_cache.is_available = False

    mock_upstox = MagicMock()
    mock_upstox.is_configured = True
    mock_upstox.access_token = None
    mock_upstox._redirect = "http://localhost:4040/callback"
    mock_upstox.build_auth_url = lambda state: (
        f"https://api.upstox.com/v2/login/authorization/dialog?state={state}"
    )
    mock_upstox.exchange_code = AsyncMock(return_value=None)
    mock_upstox.get_live_index_data = AsyncMock(return_value={"indices": {}, "stocks": {}})
    mock_upstox.get_live_market_assets = AsyncMock(
        return_value={"indices": {}, "stocks": {}, "etfs": {}}
    )
    mock_upstox.get_stock_news = AsyncMock(
        return_value={"symbol": "RELIANCE.NS", "source": "upstox", "articles": []}
    )

    mock_news = MagicMock()
    mock_news.fetch_market_news = AsyncMock(return_value=[])
    mock_news.fetch_stock_news = AsyncMock(return_value=[])

    mock_langgraph = AsyncMock(return_value={"sentiment": "neutral", "summary": "mock"})
    mock_broadcast = AsyncMock(return_value=None)
    ws_manager = ConnectionManager()

    routes.set_db(db)
    routes.set_cache(mock_cache)
    routes.set_upstox(mock_upstox)
    routes.set_ws_manager(ws_manager)
    routes.set_news_fetcher(mock_news)
    routes.set_langgraph(mock_langgraph)
    routes.set_broadcast_fn(mock_broadcast)

    # Seed two wealth managers and their respective clients & records
    pw_hash = hash_password("TestPass123!")
    wm_a = await db.create_wm("Manager A", "manager.a@example.com", pw_hash)
    wm_b = await db.create_wm("Manager B", "manager.b@example.com", pw_hash)

    client_a = await db.create_client(
        wm_a,
        {"name": "Client A", "email": "client.a@example.com", "password_hash": pw_hash},
    )
    client_b = await db.create_client(
        wm_b,
        {"name": "Client B", "email": "client.b@example.com", "password_hash": pw_hash},
    )

    dep_a = await db.create_deposit(client_a, 10000.0, "A deposit", "2026-01-01")
    dep_b = await db.create_deposit(client_b, 25000.0, "B deposit", "2026-01-01")

    inv_a = await db.create_investment(
        client_a,
        {
            "asset_type": "stock",
            "asset_name": "Infosys",
            "symbol": "INFY.NS",
            "quantity": 5,
            "buy_price": 1500.0,
            "buy_date": "2026-01-02",
        },
    )
    inv_b = await db.create_investment(
        client_b,
        {
            "asset_type": "stock",
            "asset_name": "Reliance",
            "symbol": "RELIANCE.NS",
            "quantity": 10,
            "buy_price": 2500.0,
            "buy_date": "2026-01-02",
        },
    )

    goal_a = await db.create_goal(client_a, {"title": "Goal A", "target": 50000.0, "current": 1000.0})
    goal_b = await db.create_goal(client_b, {"title": "Goal B", "target": 90000.0, "current": 2000.0})

    token_a = create_token({"sub": str(wm_a), "role": "wm", "email": "manager.a@example.com"})
    token_b = create_token({"sub": str(wm_b), "role": "wm", "email": "manager.b@example.com"})
    client_token_a = create_token({"sub": str(client_a), "role": "client", "wm_id": wm_a})
    client_token_b = create_token({"sub": str(client_b), "role": "client", "wm_id": wm_b})

    app = FastAPI()
    app.include_router(routes.router)

    mock_report = AsyncMock(return_value=None)
    with patch.object(portfolio_router, "_get_live_price", new=AsyncMock(return_value=1600.0)), \
         patch.object(reports_router, "_generate_and_send_report", new=mock_report):
        yield {
            "app": app,
            "db": db,
            "ws_manager": ws_manager,
            "mock_upstox": mock_upstox,
            "mock_news": mock_news,
            "mock_langgraph": mock_langgraph,
            "mock_broadcast": mock_broadcast,
            "mock_report": mock_report,
            "wm_a": wm_a,
            "wm_b": wm_b,
            "client_a": client_a,
            "client_b": client_b,
            "dep_a": dep_a,
            "dep_b": dep_b,
            "inv_a": inv_a,
            "inv_b": inv_b,
            "goal_a": goal_a,
            "goal_b": goal_b,
            "token_a": token_a,
            "token_b": token_b,
            "client_token_a": client_token_a,
            "client_token_b": client_token_b,
        }

    # Cleanup
    routes._oauth_states.clear()
    await db.close()
    routes.set_db(prev["db"])
    routes.set_cache(prev["cache"])
    routes.set_upstox(prev["upstox"])
    routes.set_ws_manager(prev["ws_manager"])
    routes.set_news_fetcher(prev["news_fetcher"])
    routes.set_langgraph(prev["langgraph"])
    routes.set_broadcast_fn(prev["broadcast_fn"])


# ── Cross-WM Isolation Tests ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_manager_a_list_excludes_manager_b_clients(env):
    async with AsyncClient(transport=ASGITransport(app=env["app"]), base_url="http://test") as ac:
        resp = await ac.get("/api/clients", headers=_auth_header(env["token_a"]))
    assert resp.status_code == 200
    ids = [c["id"] for c in resp.json()]
    assert ids == [env["client_a"]]
    assert env["client_b"] not in ids


@pytest.mark.asyncio
async def test_manager_a_cannot_read_create_update_or_delete_manager_b_resources(env):
    cb = env["client_b"]
    db_id = env["dep_b"]
    ib = env["inv_b"]
    gb = env["goal_b"]
    headers_a = _auth_header(env["token_a"])

    attempts = [
        # Client CRUD
        ("PUT", f"/api/clients/{cb}", {"json": {"name": "Tampered"}}),
        ("DELETE", f"/api/clients/{cb}", {}),
        # Deposits (read, create with body client_id, delete)
        ("GET", f"/api/clients/{cb}/deposits", {}),
        ("POST", "/api/deposits", {"json": {"client_id": cb, "amount": 999.0, "note": "Injected"}}),
        ("DELETE", f"/api/deposits/{db_id}?client_id={cb}", {}),
        # Investments (read, create with body client_id, close, delete)
        ("GET", f"/api/clients/{cb}/investments", {}),
        (
            "POST",
            "/api/investments",
            {
                "json": {
                    "client_id": cb,
                    "asset_type": "stock",
                    "asset_name": "EvilCorp",
                    "symbol": "EVIL.NS",
                    "quantity": 1,
                    "buy_price": 100.0,
                }
            },
        ),
        ("POST", f"/api/investments/{ib}/close?client_id={cb}", {"json": {"sell_price": 1.0}}),
        ("DELETE", f"/api/investments/{ib}?client_id={cb}", {}),
        # Portfolio & report
        ("GET", f"/api/clients/{cb}/portfolio", {}),
        ("POST", f"/api/clients/{cb}/request-report", {}),
        # Goals (read, create, update, delete)
        ("GET", f"/api/clients/{cb}/goals", {}),
        ("POST", f"/api/clients/{cb}/goals", {"json": {"title": "Injected", "target": 1000.0}}),
        ("PATCH", f"/api/clients/{cb}/goals/{gb}?current=99999", {}),
        ("DELETE", f"/api/clients/{cb}/goals/{gb}", {}),
    ]

    async with AsyncClient(transport=ASGITransport(app=env["app"]), base_url="http://test") as ac:
        for method, url, kwargs in attempts:
            resp = await ac.request(method, url, headers=headers_a, **kwargs)
            assert resp.status_code == 404, (
                f"Expected 404 for Manager A calling {method} {url}, got {resp.status_code}: {resp.text}"
            )

    # Confirm nothing belonging to Manager B's client was created, modified, or deleted
    db: WealthDatabase = env["db"]
    client_b_row = await db.get_client_by_id(cb, env["wm_b"])
    assert client_b_row is not None and client_b_row["name"] == "Client B"

    deps = await db.get_deposits(cb)
    assert len(deps) == 1 and deps[0]["id"] == db_id and deps[0]["amount"] == 25000.0

    invs = await db.get_investments(cb)
    assert len(invs) == 1 and invs[0]["id"] == ib and invs[0]["status"] == "open"

    goals = await db.get_goals(cb)
    assert len(goals) == 1 and goals[0]["id"] == gb and goals[0]["current"] == 2000.0

    reports = await db.get_report_jobs(cb)
    assert reports == []
    assert env["mock_report"].call_count == 0


@pytest.mark.asyncio
async def test_manager_a_cannot_mutate_manager_b_records_using_own_client_id(env):
    """
    Passing Manager A's own valid client_id paired with Manager B's deposit_id,
    inv_id, or goal_id must leave all of Manager B's rows untouched because
    DB queries are also scoped by client_id.
    """
    ca = env["client_a"]
    cb = env["client_b"]
    headers_a = _auth_header(env["token_a"])

    async with AsyncClient(transport=ASGITransport(app=env["app"]), base_url="http://test") as ac:
        await ac.delete(f"/api/deposits/{env['dep_b']}?client_id={ca}", headers=headers_a)
        await ac.post(
            f"/api/investments/{env['inv_b']}/close?client_id={ca}",
            headers=headers_a,
            json={"sell_price": 500.0},
        )
        await ac.delete(f"/api/investments/{env['inv_b']}?client_id={ca}", headers=headers_a)
        await ac.patch(
            f"/api/clients/{ca}/goals/{env['goal_b']}?current=77777",
            headers=headers_a,
        )
        await ac.delete(f"/api/clients/{ca}/goals/{env['goal_b']}", headers=headers_a)

    db: WealthDatabase = env["db"]
    deps = await db.get_deposits(cb)
    assert len(deps) == 1 and deps[0]["id"] == env["dep_b"]

    invs = await db.get_investments(cb)
    assert len(invs) == 1 and invs[0]["status"] == "open" and invs[0]["sell_price"] is None

    goals = await db.get_goals(cb)
    assert len(goals) == 1 and goals[0]["id"] == env["goal_b"] and goals[0]["current"] == 2000.0


@pytest.mark.asyncio
async def test_client_a_cannot_delete_client_b_goal(env):
    """Client self-service goal deletion must be scoped by JWT client_id."""
    async with AsyncClient(transport=ASGITransport(app=env["app"]), base_url="http://test") as ac:
        await ac.delete(
            f"/api/client/me/goals/{env['goal_b']}",
            headers=_auth_header(env["client_token_a"]),
        )
    goals_b = await env["db"].get_goals(env["client_b"])
    assert len(goals_b) == 1 and goals_b[0]["id"] == env["goal_b"]


@pytest.mark.asyncio
async def test_manager_a_can_crud_own_client(env):
    """Positive sanity check: ownership guard still allows legitimate owner access."""
    ca = env["client_a"]
    headers_a = _auth_header(env["token_a"])

    async with AsyncClient(transport=ASGITransport(app=env["app"]), base_url="http://test") as ac:
        assert (await ac.put(f"/api/clients/{ca}", headers=headers_a, json={"name": "Client A2"})).status_code == 200
        assert (await ac.get(f"/api/clients/{ca}/deposits", headers=headers_a)).status_code == 200
        assert (await ac.post("/api/deposits", headers=headers_a, json={"client_id": ca, "amount": 500.0})).status_code == 201
        assert (await ac.get(f"/api/clients/{ca}/investments", headers=headers_a)).status_code == 200
        r_inv = await ac.post(
            "/api/investments",
            headers=headers_a,
            json={
                "client_id": ca,
                "asset_type": "stock",
                "asset_name": "TCS",
                "symbol": "TCS.NS",
                "quantity": 2,
                "buy_price": 3500.0,
            },
        )
        assert r_inv.status_code == 201
        new_inv_id = r_inv.json()["id"]
        assert (await ac.post(f"/api/investments/{new_inv_id}/close?client_id={ca}", headers=headers_a, json={"sell_price": 3600.0})).status_code == 200
        assert (await ac.get(f"/api/clients/{ca}/portfolio", headers=headers_a)).status_code == 200
        assert (await ac.post(f"/api/clients/{ca}/request-report", headers=headers_a)).status_code == 202
        assert (await ac.get(f"/api/clients/{ca}/goals", headers=headers_a)).status_code == 200
        r_goal = await ac.post(f"/api/clients/{ca}/goals", headers=headers_a, json={"title": "A New", "target": 10000.0})
        assert r_goal.status_code == 201
        new_goal_id = r_goal.json()["id"]
        assert (await ac.patch(f"/api/clients/{ca}/goals/{new_goal_id}?current=500", headers=headers_a)).status_code == 200
        assert (await ac.delete(f"/api/clients/{ca}/goals/{new_goal_id}", headers=headers_a)).status_code == 200
        assert (await ac.delete(f"/api/investments/{new_inv_id}?client_id={ca}", headers=headers_a)).status_code == 200
        assert (await ac.delete(f"/api/deposits/{env['dep_a']}?client_id={ca}", headers=headers_a)).status_code == 200
        assert (await ac.delete(f"/api/clients/{ca}", headers=headers_a)).status_code == 200

    assert await env["db"].get_client_by_id(ca, env["wm_a"]) is None
    assert await env["db"].get_client_by_id(env["client_b"], env["wm_b"]) is not None


# ── Missing, Invalid, and Expired Token Tests ──────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("token_case", ["missing", "malformed", "wrong_secret", "expired"])
async def test_protected_http_routes_reject_bad_tokens(env, token_case):
    payload = {"sub": str(env["wm_a"]), "role": "wm", "email": "manager.a@example.com"}
    if token_case == "missing":
        headers: dict[str, str] = {}
    elif token_case == "malformed":
        headers = _auth_header("not-a-valid-jwt")
    elif token_case == "wrong_secret":
        headers = _auth_header(_make_wrong_secret_token(payload))
    else:
        headers = _auth_header(_make_expired_token(payload))

    ca = env["client_a"]
    protected_requests = [
        ("GET", "/api/wm/me", {}),
        ("GET", "/api/clients", {}),
        ("PUT", f"/api/clients/{ca}", {"json": {"name": "X"}}),
        ("DELETE", f"/api/clients/{ca}", {}),
        ("GET", f"/api/clients/{ca}/deposits", {}),
        ("POST", "/api/deposits", {"json": {"client_id": ca, "amount": 100.0}}),
        ("DELETE", f"/api/deposits/{env['dep_a']}?client_id={ca}", {}),
        ("GET", f"/api/clients/{ca}/investments", {}),
        (
            "POST",
            "/api/investments",
            {
                "json": {
                    "client_id": ca,
                    "asset_type": "stock",
                    "asset_name": "X",
                    "symbol": "X",
                    "quantity": 1,
                    "buy_price": 10.0,
                }
            },
        ),
        ("POST", f"/api/investments/{env['inv_a']}/close?client_id={ca}", {"json": {"sell_price": 12.0}}),
        ("DELETE", f"/api/investments/{env['inv_a']}?client_id={ca}", {}),
        ("GET", f"/api/clients/{ca}/portfolio", {}),
        ("POST", f"/api/clients/{ca}/request-report", {}),
        ("GET", f"/api/clients/{ca}/goals", {}),
        ("POST", f"/api/clients/{ca}/goals", {"json": {"title": "G", "target": 100.0}}),
        ("PATCH", f"/api/clients/{ca}/goals/{env['goal_a']}?current=50", {}),
        ("DELETE", f"/api/clients/{ca}/goals/{env['goal_a']}", {}),
        ("GET", "/api/client/me", {}),
        ("GET", "/api/client/me/portfolio", {}),
        ("GET", "/api/client/me/goals", {}),
        ("DELETE", f"/api/client/me/goals/{env['goal_a']}", {}),
        ("GET", "/api/market/overview", {}),
        ("GET", "/api/markets/assets", {}),
        ("GET", "/api/news", {}),
        ("GET", "/api/news/RELIANCE", {}),
        ("GET", "/auth", {}),
    ]

    async with AsyncClient(transport=ASGITransport(app=env["app"]), base_url="http://test") as ac:
        for method, url, kwargs in protected_requests:
            resp = await ac.request(method, url, headers=headers, **kwargs)
            assert resp.status_code == 401, (
                f"[{token_case}] Expected 401 for {method} {url}, got {resp.status_code}: {resp.text}"
            )


def test_websocket_rejects_missing_invalid_expired_tokens_and_accepts_valid(env):
    ws_manager: ConnectionManager = env["ws_manager"]
    expired = _make_expired_token({"sub": str(env["wm_a"]), "role": "wm", "email": "manager.a@example.com"})
    wrong_sig = _make_wrong_secret_token({"sub": str(env["wm_a"]), "role": "wm", "email": "manager.a@example.com"})

    with TestClient(env["app"]) as tc:
        for label, url in [
            ("missing", "/ws"),
            ("malformed", "/ws?token=not-a-jwt"),
            ("wrong_secret", f"/ws?token={wrong_sig}"),
            ("expired", f"/ws?token={expired}"),
        ]:
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with tc.websocket_connect(url):
                    pytest.fail(f"WebSocket should reject {label} token")
            assert exc_info.value.code == 1008, (
                f"Expected close code 1008 for {label} token, got {exc_info.value.code}"
            )
            assert len(ws_manager.active) == 0, f"Socket leaked for {label} token"

        with tc.websocket_connect(f"/ws?token={env['token_a']}"):
            assert len(ws_manager.active) == 1
        # Wait briefly for the server-side disconnect handler to finish cleaning up
        deadline = time.monotonic() + 2.0
        while ws_manager.active and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(ws_manager.active) == 0


# ── Upstox OAuth State & Public Health Tests ───────────────────────────────

@pytest.mark.asyncio
async def test_upstox_oauth_requires_wm_and_enforces_single_use_state(env):
    headers_wm = _auth_header(env["token_a"])
    headers_client = _auth_header(env["client_token_a"])

    async with AsyncClient(transport=ASGITransport(app=env["app"]), base_url="http://test") as ac:
        # Clients cannot initiate Upstox OAuth
        assert (await ac.get("/auth", headers=headers_client)).status_code == 403

        # WM receives unique CSPRNG state in JSON mode
        r1 = await ac.get("/auth?format=json", headers=headers_wm)
        r2 = await ac.get("/auth", headers={**headers_wm, "Accept": "application/json"})
        assert r1.status_code == 200 and r2.status_code == 200
        s1 = parse_qs(urlparse(r1.json()["auth_url"]).query)["state"][0]
        s2 = parse_qs(urlparse(r2.json()["auth_url"]).query)["state"][0]
        assert s1 != s2 and len(s1) >= 32

        # Missing, invalid, and missing-code callbacks are rejected
        assert (await ac.get("/callback?code=abc")).status_code == 400
        assert (await ac.get("/callback?code=abc&state=bogus")).status_code == 400
        assert (await ac.get(f"/callback?state={s2}")).status_code == 400
        assert env["mock_upstox"].exchange_code.call_count == 0

        # Valid single-use state succeeds once
        ok = await ac.get(f"/callback?code=abc&state={s1}", follow_redirects=False)
        assert ok.status_code in (302, 307)
        assert env["mock_upstox"].exchange_code.call_count == 1

        # Replay of consumed state fails
        replay = await ac.get(f"/callback?code=abc&state={s1}", follow_redirects=False)
        assert replay.status_code == 400
        assert env["mock_upstox"].exchange_code.call_count == 1


@pytest.mark.asyncio
async def test_health_endpoint_stays_public(env):
    async with AsyncClient(transport=ASGITransport(app=env["app"]), base_url="http://test") as ac:
        resp = await ac.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
