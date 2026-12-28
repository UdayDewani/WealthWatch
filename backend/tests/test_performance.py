"""
Tests for WebSocket-gated market analysis loop and aggregate SQL client listing.

Uses a temporary SQLite database and mocks all external services.

Run from d:\\Projects\\WealthWatch\\backend:
    python -m pytest tests/test_performance.py -v
"""
from __future__ import annotations

import asyncio
import os
import secrets
import sys
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

_KNOWN_PLACEHOLDERS = {
    "wealthwatch-super-secret-change-in-prod",
    "wealthwatch-dev-secret-change-in-prod",
}
if not os.environ.get("JWT_SECRET") or os.environ["JWT_SECRET"].strip().lower() in _KNOWN_PLACEHOLDERS:
    os.environ["JWT_SECRET"] = secrets.token_urlsafe(32)

import main  # noqa: E402
from auth.jwt_handler import create_token, hash_password  # noqa: E402
from data.database import WealthDatabase  # noqa: E402
from web import routes  # noqa: E402


# ── Helpers ────────────────────────────────────────────────────────────────

class _StopLoop(BaseException):
    """Sentinel exception to exit ingestor_loop deterministically in tests."""


async def _run_ingestor_iterations(monkeypatch, iterations: int, on_before_iter=None):
    """Run ingestor_loop for exactly `iterations` loop bodies without sleeping."""
    sleep_calls = 0

    async def fake_sleep(_seconds):
        nonlocal sleep_calls
        sleep_calls += 1
        # sleep_calls == 1 is the initial `await asyncio.sleep(1)` before the loop
        if sleep_calls > iterations:
            raise _StopLoop()
        if on_before_iter:
            on_before_iter(sleep_calls - 1)

    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
    with pytest.raises(_StopLoop):
        await main.ingestor_loop()


def _patch_ingestor_deps(monkeypatch):
    """Replace all external/IO collaborators in main.py with AsyncMocks."""
    mock_news = MagicMock()
    mock_news.fetch_market_news = AsyncMock(return_value=[{"title": "Test"}])

    mock_upstox = MagicMock()
    mock_upstox.access_token = "fake-token"
    mock_upstox.get_live_index_data = AsyncMock(
        return_value={"indices": {"nifty": {"price": 24000}}, "stocks": {}}
    )

    mock_analysis = AsyncMock(return_value={"summary": "Market steady", "sentiment": "neutral"})

    mock_cache = MagicMock()
    mock_cache.is_available = True
    mock_cache.set_broadcast = AsyncMock(return_value=True)
    mock_cache.set_snapshot = AsyncMock(return_value=True)

    mock_db = MagicMock()
    mock_db.save_market_snapshot = AsyncMock(return_value=None)
    mock_db.save_market_analysis = AsyncMock(return_value=None)

    mock_manager = MagicMock()
    mock_manager.active = []
    mock_manager.broadcast = AsyncMock(return_value=None)

    monkeypatch.setattr(main, "_news_fetcher", mock_news)
    monkeypatch.setattr(main, "_upstox", mock_upstox)
    monkeypatch.setattr(main, "run_market_analysis", mock_analysis)
    monkeypatch.setattr(main, "redis_cache", mock_cache)
    monkeypatch.setattr(main, "db", mock_db)
    monkeypatch.setattr(main, "manager", mock_manager)

    return {
        "news": mock_news,
        "upstox": mock_upstox,
        "analysis": mock_analysis,
        "cache": mock_cache,
        "db": mock_db,
        "manager": mock_manager,
    }


# ── Ingestor WebSocket Gating Tests ────────────────────────────────────────

@pytest.mark.asyncio
async def test_ingestor_skips_all_work_when_no_ws_clients_connected(monkeypatch):
    deps = _patch_ingestor_deps(monkeypatch)
    deps["manager"].active = []

    await _run_ingestor_iterations(monkeypatch, iterations=3)

    deps["news"].fetch_market_news.assert_not_awaited()
    deps["upstox"].get_live_index_data.assert_not_awaited()
    deps["analysis"].assert_not_awaited()
    deps["cache"].set_broadcast.assert_not_awaited()
    deps["cache"].set_snapshot.assert_not_awaited()
    deps["db"].save_market_snapshot.assert_not_awaited()
    deps["db"].save_market_analysis.assert_not_awaited()
    deps["manager"].broadcast.assert_not_awaited()


@pytest.mark.asyncio
async def test_ingestor_runs_when_ws_client_connected(monkeypatch):
    deps = _patch_ingestor_deps(monkeypatch)
    deps["manager"].active = [object()]

    await _run_ingestor_iterations(monkeypatch, iterations=1)

    deps["news"].fetch_market_news.assert_awaited_once()
    deps["upstox"].get_live_index_data.assert_awaited_once()
    deps["analysis"].assert_awaited_once()
    deps["cache"].set_broadcast.assert_awaited_once()
    deps["cache"].set_snapshot.assert_awaited_once()
    deps["db"].save_market_snapshot.assert_awaited_once()
    deps["db"].save_market_analysis.assert_awaited_once()
    deps["manager"].broadcast.assert_awaited_once()


@pytest.mark.asyncio
async def test_ingestor_toggles_with_ws_connection_lifecycle(monkeypatch):
    deps = _patch_ingestor_deps(monkeypatch)

    def toggle(idx: int):
        # iter 0: no clients, iter 1: 1 client, iter 2: no clients
        deps["manager"].active = [object()] if idx == 1 else []

    await _run_ingestor_iterations(monkeypatch, iterations=3, on_before_iter=toggle)

    assert deps["news"].fetch_market_news.await_count == 1
    assert deps["upstox"].get_live_index_data.await_count == 1
    assert deps["analysis"].await_count == 1
    assert deps["manager"].broadcast.await_count == 1


# ── Aggregate SQL list_clients Tests ───────────────────────────────────────

@pytest_asyncio.fixture
async def seeded_db(tmp_path):
    db_path = tmp_path / "test_aggregate.db"
    db = WealthDatabase()
    db._db = await aiosqlite.connect(str(db_path))
    db._db.row_factory = aiosqlite.Row
    await db._db.execute("PRAGMA foreign_keys=ON")
    await db._create_tables()
    await db._db.commit()

    prev_db = routes._db
    routes.set_db(db)

    pw = hash_password("Pass123!")
    wm_a = await db.create_wm("WM A", "wma@test.com", pw)
    wm_b = await db.create_wm("WM B", "wmb@test.com", pw)

    # Create out of alphabetical order to verify ORDER BY c.name
    carol = await db.create_client(wm_a, {
        "name": "Carol", "email": "carol@test.com", "password_hash": pw,
        "phone": "333", "pan": "PAN3", "risk_profile": "conservative",
        "joined_date": "2026-01-03", "notes": "note c",
    })
    alice = await db.create_client(wm_a, {
        "name": "Alice", "email": "alice@test.com", "password_hash": pw,
        "phone": "111", "pan": "PAN1", "risk_profile": "aggressive",
        "joined_date": "2026-01-01", "notes": "note a",
    })
    bob = await db.create_client(wm_a, {
        "name": "Bob", "email": "bob@test.com", "password_hash": pw,
        "phone": "222", "pan": "PAN2", "risk_profile": "moderate",
        "joined_date": "2026-01-02", "notes": "note b",
    })
    zoe = await db.create_client(wm_b, {
        "name": "Zoe", "email": "zoe@test.com", "password_hash": pw,
    })

    # Alice: 3 deposits & 2 open investments + 1 closed (tests no join multiplication)
    await db.create_deposit(alice, 1000.0, "d1", "2026-01-01")
    await db.create_deposit(alice, 2500.0, "d2", "2026-01-02")
    await db.create_deposit(alice, 500.0, "d3", "2026-01-03")
    await db.create_investment(alice, {
        "asset_type": "stock", "asset_name": "A1", "symbol": "A1.NS",
        "quantity": 2, "buy_price": 100.0, "buy_date": "2026-01-01",
    })
    await db.create_investment(alice, {
        "asset_type": "stock", "asset_name": "A2", "symbol": "A2.NS",
        "quantity": 3, "buy_price": 200.0, "buy_date": "2026-01-02",
    })
    closed_alice = await db.create_investment(alice, {
        "asset_type": "stock", "asset_name": "A3", "symbol": "A3.NS",
        "quantity": 5, "buy_price": 500.0, "buy_date": "2026-01-03",
    })
    await db.close_investment(closed_alice, alice, 600.0, "2026-01-10")

    # Carol: 1 deposit, 1 closed investment only
    await db.create_deposit(carol, 700.0, "cd1", "2026-01-05")
    closed_carol = await db.create_investment(carol, {
        "asset_type": "etf", "asset_name": "C1", "symbol": "C1.NS",
        "quantity": 4, "buy_price": 150.0, "buy_date": "2026-01-05",
    })
    await db.close_investment(closed_carol, carol, 160.0, "2026-01-12")

    # Zoe (WM B): should never leak into WM A's response
    await db.create_deposit(zoe, 99999.0, "zd1", "2026-01-01")
    await db.create_investment(zoe, {
        "asset_type": "stock", "asset_name": "Z1", "symbol": "Z1.NS",
        "quantity": 10, "buy_price": 1000.0, "buy_date": "2026-01-01",
    })

    yield {
        "db": db,
        "wm_a": wm_a,
        "wm_b": wm_b,
        "alice": alice,
        "bob": bob,
        "carol": carol,
        "zoe": zoe,
        "token_a": create_token({"sub": str(wm_a), "role": "wm", "email": "wma@test.com"}),
    }

    await db.close()
    routes.set_db(prev_db)


@pytest.mark.asyncio
async def test_list_clients_uses_single_aggregate_query_and_preserves_response(seeded_db):
    db: WealthDatabase = seeded_db["db"]
    app = FastAPI()
    app.include_router(routes.router)

    # Track SQL queries executed during the request
    executed_sql: list[str] = []
    real_execute = db._db.execute

    def spy_execute(sql, parameters=()):
        executed_sql.append(sql)
        return real_execute(sql, parameters)

    db._db.execute = spy_execute
    db.get_deposits = AsyncMock(side_effect=AssertionError("get_deposits must not be called"))
    db.get_investments = AsyncMock(side_effect=AssertionError("get_investments must not be called"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.get(
            "/api/clients",
            headers={"Authorization": f"Bearer {seeded_db['token_a']}"},
        )

    assert resp.status_code == 200
    assert len(executed_sql) == 1, f"Expected 1 aggregate SQL query, got {len(executed_sql)}"
    db.get_deposits.assert_not_awaited()
    db.get_investments.assert_not_awaited()

    assert resp.json() == [
        {
            "id": seeded_db["alice"],
            "name": "Alice",
            "email": "alice@test.com",
            "phone": "111",
            "pan": "PAN1",
            "risk_profile": "aggressive",
            "joined_date": "2026-01-01",
            "notes": "note a",
            "total_deposited": 4000.0,
            "total_invested": 800.0,
        },
        {
            "id": seeded_db["bob"],
            "name": "Bob",
            "email": "bob@test.com",
            "phone": "222",
            "pan": "PAN2",
            "risk_profile": "moderate",
            "joined_date": "2026-01-02",
            "notes": "note b",
            "total_deposited": 0,
            "total_invested": 0,
        },
        {
            "id": seeded_db["carol"],
            "name": "Carol",
            "email": "carol@test.com",
            "phone": "333",
            "pan": "PAN3",
            "risk_profile": "conservative",
            "joined_date": "2026-01-03",
            "notes": "note c",
            "total_deposited": 700.0,
            "total_invested": 0,
        },
    ]


@pytest.mark.asyncio
async def test_get_clients_with_totals_matches_empty_wm(tmp_path):
    db_path = tmp_path / "test_empty.db"
    db = WealthDatabase()
    db._db = await aiosqlite.connect(str(db_path))
    db._db.row_factory = aiosqlite.Row
    await db._create_tables()
    await db._db.commit()
    try:
        wm_id = await db.create_wm("Empty WM", "empty@test.com", hash_password("Pass123!"))
        assert await db.get_clients_with_totals(wm_id) == []
    finally:
        await db.close()
