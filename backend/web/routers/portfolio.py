"""Portfolio aggregation and client profile endpoints."""
from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from auth.dependencies import require_client, require_wm
from web import state

router = APIRouter()


async def _get_live_price(symbol: str) -> Optional[float]:
    """Fetch latest price via yfinance fast_info (best-effort, returns None on failure)."""
    try:
        import yfinance as yf

        def _fetch():
            t = yf.Ticker(symbol)
            fi = t.fast_info
            return getattr(fi, "last_price", None) or getattr(fi, "regular_market_price", None)

        price = await asyncio.to_thread(_fetch)
        return round(float(price), 4) if price else None
    except Exception:
        return None


async def _build_portfolio(client_id: int) -> dict:
    """Shared portfolio builder used by both WM and client portal endpoints."""
    deposits = await state.db.get_deposits(client_id)
    investments = await state.db.get_investments(client_id)

    total_deposited = sum(d["amount"] for d in deposits)
    open_inv = [i for i in investments if i["status"] == "open"]
    closed_inv = [i for i in investments if i["status"] == "closed"]

    total_invested_cost = sum(i["quantity"] * i["buy_price"] for i in open_inv)
    available_cash = total_deposited - total_invested_cost

    # Fetch all live prices in parallel
    prices = await asyncio.gather(
        *[_get_live_price(inv["symbol"]) for inv in open_inv]
    )

    enriched_open = []
    for inv, current_price in zip(open_inv, prices):
        cost = inv["quantity"] * inv["buy_price"]
        current_value = inv["quantity"] * current_price if current_price else cost
        pnl = current_value - cost
        pnl_pct = (pnl / cost * 100) if cost else 0
        enriched_open.append({
            **inv,
            "current_price": current_price,
            "current_value": round(current_value, 2),
            "pnl": round(pnl, 2),
            "pnl_pct": round(pnl_pct, 2),
        })

    total_current_value = sum(i["current_value"] for i in enriched_open)
    total_pnl = total_current_value - total_invested_cost

    # Realized P&L from closed positions
    realized_pnl = sum(
        (i["sell_price"] - i["buy_price"]) * i["quantity"]
        for i in closed_inv
        if i.get("sell_price") is not None
    )

    return {
        "total_deposited": round(total_deposited, 2),
        "total_invested": round(total_invested_cost, 2),
        "available_cash": round(available_cash, 2),
        "current_value": round(total_current_value, 2),
        "unrealized_pnl": round(total_pnl, 2),
        "realized_pnl": round(realized_pnl, 2),
        "open_investments": enriched_open,
        "closed_investments": closed_inv,
        "deposits": deposits,
    }


@router.get("/api/clients/{client_id}/portfolio")
async def client_portfolio(client_id: int, wm=Depends(require_wm)):
    """
    Returns a full portfolio summary for a client:
    - total_deposited, total_invested (at cost), available_cash
    - open investments with live P&L (via yfinance fast_info)
    - closed investments summary with realized P&L
    """
    await state.verify_client_ownership(client_id, wm)
    return await _build_portfolio(client_id)


@router.get("/api/client/me")
async def client_me(cl=Depends(require_client)):
    # Client JWT payload: {sub: str(client_id), role: "client", wm_id: int}
    # There is no "email" in the payload — look up by primary key instead.
    client_id = int(cl["sub"])
    client = await state.db.get_client_by_id_only(client_id)
    if not client:
        raise HTTPException(status_code=404, detail="Client not found")
    client.pop("password_hash", None)
    return client


@router.get("/api/client/me/portfolio")
async def client_own_portfolio(cl=Depends(require_client)):
    client_id = int(cl["sub"])
    return await _build_portfolio(client_id)
