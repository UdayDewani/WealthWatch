"""Market and stock news routes backed by SearXNG + Firecrawl + Gemini + Redis cache."""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends

from auth.dependencies import require_any
from web import state

logger = logging.getLogger("routes.news")

router = APIRouter()


@router.get("/api/news")
async def get_market_news(user=Depends(require_any)):
    """
    Return latest Indian market news via SearXNG + Firecrawl + LLM.
    Results are cached in Redis for 15 minutes (NEWS_TTL).
    Concurrent requests share one fetch via distributed lock.
    """
    from data.redis_cache import LOCK_POLL_SECONDS, LOCK_RETRIES, NEWS_TTL
    MARKET_KEY = "MARKET"

    # ── 1. Cache check ────────────────────────────────────────────────────
    if state.cache and state.cache.is_available:
        cached = await state.cache.get_news(MARKET_KEY)
        if cached:
            return {
                "articles": cached.get("articles", []),
                "source": "cache",
                "available": True,
                "cached_at": cached.get("cached_at"),
            }

    if not state.news_fetcher:
        return {"articles": [], "source": "searxng", "available": False}

    # ── 2. Acquire distributed lock (stampede protection) ─────────────────
    lock_token = ""
    if state.cache and state.cache.is_available:
        acquired, lock_token = await state.cache.acquire_lock(f"news:{MARKET_KEY}")
        if not acquired:
            logger.info("Market news: lock contention — waiting for concurrent fetch")
            for _ in range(LOCK_RETRIES):
                await asyncio.sleep(LOCK_POLL_SECONDS)
                cached = await state.cache.get_news(MARKET_KEY)
                if cached:
                    return {
                        "articles": cached.get("articles", []),
                        "source": "cache",
                        "available": True,
                        "cached_at": cached.get("cached_at"),
                    }
            logger.warning("Market news: lock wait timed out — fetching independently")

    # ── 3. Double-check after acquiring lock ──────────────────────────────
    if lock_token and state.cache and state.cache.is_available:
        cached = await state.cache.get_news(MARKET_KEY)
        if cached:
            await state.cache.release_lock(f"news:{MARKET_KEY}", lock_token)
            return {
                "articles": cached.get("articles", []),
                "source": "cache",
                "available": True,
                "cached_at": cached.get("cached_at"),
            }

    # ── 4. Fetch from provider ────────────────────────────────────────────
    articles: list = []
    try:
        articles = await state.news_fetcher.fetch_market_news()
    except Exception as e:
        logger.error("Market news error: %s", e)
    finally:
        if lock_token and state.cache and state.cache.is_available:
            await state.cache.release_lock(f"news:{MARKET_KEY}", lock_token)

    # ── 5. Cache only non-empty, successful results ───────────────────────
    if articles and state.cache and state.cache.is_available:
        summary = articles[0].get("summary", "") if articles else ""
        await state.cache.set_news(articles, MARKET_KEY, exchange="MARKET", summary=summary, ttl=NEWS_TTL)

    return {"articles": articles, "source": "searxng", "available": bool(articles)}


@router.get("/api/news/{symbol}")
async def get_stock_news(symbol: str, user=Depends(require_any)):
    """
    Return stock news for a symbol via SearXNG + Firecrawl + Gemini summary.
    Results are shared across all authenticated users via Redis (NEWS_TTL=15 min).
    Concurrent requests for the same symbol share one fetch via distributed lock.
    Never caches empty results or provider errors.
    """
    from data.redis_cache import LOCK_POLL_SECONDS, LOCK_RETRIES, NEWS_TTL, SUMMARY_TTL
    sym = symbol.upper()
    lock_resource = f"news:NSE:{sym}"

    # ── 1. Cache check ────────────────────────────────────────────────────
    if state.cache and state.cache.is_available:
        cached = await state.cache.get_news(sym)
        if cached:
            return {
                "articles": cached.get("articles", []),
                "symbol": sym,
                "summary": cached.get("summary", ""),
                "available": True,
                "cached_at": cached.get("cached_at"),
                "source": "cache",
            }

    if not state.news_fetcher:
        return {"articles": [], "symbol": sym, "summary": "", "available": False}

    # ── 2. Acquire distributed lock (stampede protection) ─────────────────
    lock_token = ""
    if state.cache and state.cache.is_available:
        acquired, lock_token = await state.cache.acquire_lock(lock_resource)
        if not acquired:
            logger.info("Stock news %s: lock contention — waiting for concurrent fetch", sym)
            for _ in range(LOCK_RETRIES):
                await asyncio.sleep(LOCK_POLL_SECONDS)
                cached = await state.cache.get_news(sym)
                if cached:
                    return {
                        "articles": cached.get("articles", []),
                        "symbol": sym,
                        "summary": cached.get("summary", ""),
                        "available": True,
                        "cached_at": cached.get("cached_at"),
                        "source": "cache",
                    }
            logger.warning("Stock news %s: lock wait timed out — fetching independently", sym)

    # ── 3. Double-check after acquiring lock ──────────────────────────────
    if lock_token and state.cache and state.cache.is_available:
        cached = await state.cache.get_news(sym)
        if cached:
            await state.cache.release_lock(lock_resource, lock_token)
            return {
                "articles": cached.get("articles", []),
                "symbol": sym,
                "summary": cached.get("summary", ""),
                "available": True,
                "cached_at": cached.get("cached_at"),
                "source": "cache",
            }

    # ── 4. Fetch from provider ────────────────────────────────────────────
    articles: list = []
    try:
        articles = await state.news_fetcher.fetch_stock_news(sym)
    except Exception as exc:
        logger.error("Stock news error for %s: %s", sym, exc)
    finally:
        if lock_token and state.cache and state.cache.is_available:
            await state.cache.release_lock(lock_resource, lock_token)

    # ── 5. Extract summary (attached to articles[0] by the pipeline) ──────
    summary = ""
    if articles:
        summary = articles[0].pop("summary", "")

    # ── 6. Cache only non-empty, validated results ────────────────────────
    if articles and state.cache and state.cache.is_available:
        await state.cache.set_news(articles, sym, exchange="NSE", summary=summary, ttl=NEWS_TTL)
        if summary:
            from data.news_fetcher import _sentiment as _detect_sentiment
            sentiment = _detect_sentiment(summary)
            await state.cache.set_summary(sym, summary, sentiment=sentiment, ttl=SUMMARY_TTL)

    return {
        "articles": articles,
        "symbol": sym,
        "summary": summary,
        "available": bool(articles),
        "source": "searxng",
    }
