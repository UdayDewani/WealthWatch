"""Health check, live market data, AI market analysis, and WM stock analysis routes."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException

from auth.dependencies import require_any, require_wm
from web import state

logger = logging.getLogger("routes.market")

router = APIRouter()


@router.get("/api/health")
async def health():
    return {"status": "ok", "redis": state.cache.is_available if state.cache else False}


@router.get("/api/market/overview")
async def market_overview(user=Depends(require_any)):
    """Returns latest market data from Redis → Upstox fallback."""
    if state.cache and state.cache.is_available:
        data = await state.cache.get_broadcast()
        if data:
            return data
    if state.upstox:
        try:
            raw = await state.upstox.get_live_index_data()
            if raw:
                return {**raw, "auth_required": False}
        except Exception:
            pass
    return {
        "auth_required": not bool(state.upstox and getattr(state.upstox, "access_token", None)),
        "indices": {}, "stocks": {}, "timestamp": datetime.utcnow().isoformat(),
    }


@router.get("/api/markets/assets")
async def multi_asset_data(user=Depends(require_any)):
    """Return live Markets-page data from Upstox only; never Yahoo Finance."""
    if not state.upstox:
        raise HTTPException(
            status_code=503,
            detail="Upstox is not configured. Add the Upstox API credentials and restart the backend.",
        )

    if not getattr(state.upstox, "access_token", None):
        return {
            "auth_required": True,
            "source": "upstox",
            "indices": {},
            "stocks": {},
            "etfs": {},
        }

    data = await state.upstox.get_live_market_assets()
    if not any(data.values()):
        raise HTTPException(
            status_code=502,
            detail="Upstox did not return any quotes. Reconnect Upstox and try again.",
        )

    return {
        "auth_required": False,
        "source": "upstox",
        "updated_at": datetime.utcnow().isoformat(),
        **data,
    }


@router.get("/api/markets/stocks/{symbol}/news")
async def stock_news(symbol: str, wm=Depends(require_wm)):
    """
    Return an Upstox-only news feed and an AI summary for one NSE stock.
    Upstox articles are fetched live (they are personalised per watchlist).
    The AI summary is shared via Redis (SUMMARY_TTL=15 min) — it describes
    general market conditions and NEVER contains client-specific data.
    """
    from data.redis_cache import LOCK_POLL_SECONDS, LOCK_RETRIES, SUMMARY_TTL
    if not state.upstox:
        raise HTTPException(503, "Upstox is not configured")
    try:
        result = await state.upstox.get_stock_news(symbol.upper())
    except ValueError as exc:
        raise HTTPException(404, "This stock is not available in the Markets watchlist") from exc
    except PermissionError as exc:
        raise HTTPException(401, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc

    sym = symbol.upper()
    lock_resource = f"summary:NSE:{sym}"

    # ── Check summary cache first ─────────────────────────────────────────
    if state.cache and state.cache.is_available:
        cached_sum = await state.cache.get_summary(sym)
        if cached_sum:
            result["summary"] = cached_sum["summary"]
            result["summary_cached_at"] = cached_sum.get("generated_at")
            return result

    # ── Acquire lock to prevent parallel LLM calls ────────────────────────
    lock_token = ""
    if state.cache and state.cache.is_available:
        acquired, lock_token = await state.cache.acquire_lock(lock_resource)
        if not acquired:
            logger.info("Summary %s: lock contention — waiting", sym)
            for _ in range(LOCK_RETRIES):
                await asyncio.sleep(LOCK_POLL_SECONDS)
                cached_sum = await state.cache.get_summary(sym)
                if cached_sum:
                    result["summary"] = cached_sum["summary"]
                    return result
            logger.warning("Summary %s: lock wait timed out — generating independently", sym)

    # ── Double-check after acquiring lock ─────────────────────────────────
    if lock_token and state.cache and state.cache.is_available:
        cached_sum = await state.cache.get_summary(sym)
        if cached_sum:
            await state.cache.release_lock(lock_resource, lock_token)
            result["summary"] = cached_sum["summary"]
            return result

    # ── Generate summary ──────────────────────────────────────────────────
    try:
        from agents.market_graph import summarize_stock_news
        summary_text = await summarize_stock_news(sym, result.get("articles", []))
        result["summary"] = summary_text

        # Cache the generated summary (general market conditions only)
        if summary_text and state.cache and state.cache.is_available:
            from data.news_fetcher import _sentiment as _detect_sentiment
            sentiment = _detect_sentiment(summary_text)
            await state.cache.set_summary(sym, summary_text, sentiment=sentiment, ttl=SUMMARY_TTL)
    finally:
        if lock_token and state.cache and state.cache.is_available:
            await state.cache.release_lock(lock_resource, lock_token)

    return result


@router.post("/api/market/trigger-analysis")
async def trigger_analysis(wm=Depends(require_wm)):
    """
    Manually trigger a LangGraph AI analysis run.
    Fetches latest news + market data, runs Gemini analysis,
    persists to SQLite, and returns the result immediately.
    """
    if not state.langgraph:
        raise HTTPException(503, "AI analysis engine not available")

    # Fetch latest market data (from Redis or Upstox)
    market_data: dict = {}
    if state.cache and state.cache.is_available:
        cached = await state.cache.get_broadcast()
        if cached:
            market_data = cached
    if not market_data and state.upstox:
        try:
            market_data = await state.upstox.get_live_index_data() or {}
        except Exception:
            pass
    if not market_data:
        market_data = {"indices": {}, "stocks": {}, "timestamp": datetime.utcnow().isoformat()}

    # Fetch news
    news: list = []
    if state.news_fetcher:
        try:
            news = await state.news_fetcher.fetch_market_news()
        except Exception:
            pass

    # Run LangGraph
    analysis = await state.langgraph(market_data, news)
    now = datetime.utcnow().isoformat()

    # Persist to DB
    try:
        await state.db.save_market_analysis(analysis, now)
    except Exception as e:
        logger.error("Failed to save triggered analysis: %s", e)

    return {"analysis": analysis, "timestamp": now}


@router.get("/api/market/analysis/history")
async def analysis_history(wm=Depends(require_wm)):
    """Return the last 20 market analysis records from SQLite."""
    try:
        return await state.db.get_analysis_history(limit=20)
    except Exception as e:
        logger.error("Failed to fetch analysis history: %s", e)
        raise HTTPException(500, "Could not fetch history")


@router.get("/api/wm/stock-analysis/{symbol}")
async def wm_stock_analysis(symbol: str, exchange: str = "NSE", wm=Depends(require_wm)):
    """
    Wealth Manager Dashboard: Analyze a stock across all authorized client portfolios.

    Security:
    - wm_id is extracted from the verified JWT (require_wm dependency), never from the request.
    - Client data is retrieved using wm_id-scoped DB queries (IDOR-safe).
    - Returns only client data belonging to this authenticated WM.
    - Shared Redis cache is used for general market intelligence only;
      client-specific assessments are never cached in the shared store.
    """
    wm_id = int(wm["sub"])

    sym = symbol.strip().upper().replace(".NS", "").replace(".BO", "")
    if not sym or not re.match(r"^[A-Z0-9&._-]{1,30}$", sym):
        raise HTTPException(status_code=422, detail=f"Invalid stock symbol: '{symbol}'")

    exchange_clean = exchange.strip().upper()
    if exchange_clean not in ("NSE", "BSE", "CRYPTO", "GLOBAL"):
        exchange_clean = "NSE"

    logger.info(
        "WM stock analysis request: wm_id=%d symbol=%s exchange=%s",
        wm_id, sym, exchange_clean,
    )

    try:
        from agents.wealth_manager_graph import run_wm_stock_analysis
        result = await run_wm_stock_analysis(
            symbol=sym,
            wm_id=wm_id,
            db=state.db,
            cache=state.cache,
            news_fetcher=state.news_fetcher,
            exchange=exchange_clean,
        )
    except Exception as exc:
        logger.error("WM stock analysis endpoint failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Analysis workflow failed")

    if isinstance(result, dict) and "error" in result and not result.get("client_analysis"):
        detail = result["error"]
        if "Invalid stock symbol" in detail:
            raise HTTPException(status_code=422, detail=detail)
        raise HTTPException(status_code=500, detail=detail)

    logger.info(
        "WM stock analysis completed: wm_id=%d symbol=%s clients=%d high=%d moderate=%d",
        wm_id, sym,
        result.get("client_analysis", {}).get("total_clients", 0),
        result.get("client_analysis", {}).get("high_relevance", 0),
        result.get("client_analysis", {}).get("moderate_relevance", 0),
    )

    return result
