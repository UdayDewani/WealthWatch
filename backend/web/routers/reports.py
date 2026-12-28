"""Portfolio report generation and job history routes."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime

from fastapi import APIRouter, Depends

from auth.dependencies import require_client, require_wm
from web import state
from web.routers.portfolio import _build_portfolio

logger = logging.getLogger("routes.reports")

router = APIRouter()


@router.post("/api/client/me/request-report", status_code=202)
async def request_report(cl=Depends(require_client)):
    """
    Trigger an async AI portfolio report generation + Gmail delivery.
    Returns immediately with a job_id to poll status against.
    """
    client_id = int(cl["sub"])

    # Prevent spamming: block if a job is already pending/generating
    existing_jobs = await state.db.get_report_jobs(client_id, limit=1)
    if existing_jobs and existing_jobs[0]["status"] in ("pending", "generating"):
        return {
            "job_id": existing_jobs[0]["id"],
            "status": existing_jobs[0]["status"],
            "message": "A report is already being generated. Please wait.",
        }

    job_id = await state.db.create_report_job(client_id)
    asyncio.create_task(_generate_and_send_report(job_id, client_id))
    return {
        "job_id": job_id,
        "status": "pending",
        "message": "Your portfolio report is being generated and will be emailed to you shortly.",
    }


@router.get("/api/client/me/reports")
async def get_my_reports(cl=Depends(require_client)):
    """Return this client's report job history."""
    client_id = int(cl["sub"])
    return await state.db.get_report_jobs(client_id, limit=10)


@router.post("/api/clients/{client_id}/request-report", status_code=202)
async def wm_request_report(client_id: int, wm=Depends(require_wm)):
    """
    Wealth Manager triggers a portfolio report for one of their clients.
    Reuses the same background pipeline as the client self-service endpoint.
    """
    client_row = await state.verify_client_ownership(client_id, wm)

    # Prevent spamming: block if a job is already pending/generating
    existing_jobs = await state.db.get_report_jobs(client_id, limit=1)
    if existing_jobs and existing_jobs[0]["status"] in ("pending", "generating"):
        return {
            "job_id": existing_jobs[0]["id"],
            "status": existing_jobs[0]["status"],
            "message": "A report is already being generated. Please wait.",
        }

    job_id = await state.db.create_report_job(client_id)
    asyncio.create_task(_generate_and_send_report(job_id, client_id))
    return {
        "job_id": job_id,
        "status": "pending",
        "message": f"Report for {client_row.get('name', 'client')} is being generated and will be emailed shortly.",
    }


async def _generate_and_send_report(job_id: int, client_id: int) -> None:
    """
    Background coroutine — runs the full report pipeline:
    1. Fetch client profile + portfolio
    2. Fetch latest market analysis + news
    3. Run LangGraph report generation (Gemini)
    4. Send HTML email via Gmail SMTP
    5. Update job status in DB
    """
    from agents.report_graph import run_report
    from services.email_service import send_report_email

    try:
        # Mark as generating
        await state.db.update_report_job(job_id, "generating")

        # Fetch client profile directly (background task has no WM JWT context)
        client_row: dict = {}
        try:
            import aiosqlite as _aio
            async with _aio.connect("wealthwatch.db") as conn:
                conn.row_factory = _aio.Row
                async with conn.execute("SELECT * FROM clients WHERE id=?", (client_id,)) as cur:
                    row = await cur.fetchone()
                    if row:
                        client_row = dict(row)
        except Exception as exc:
            logger.error("Report job %d: could not fetch client: %s", job_id, exc)

        if not client_row:
            await state.db.update_report_job(job_id, "failed", error_msg="Client record not found")
            return

        client_data = {
            "name": client_row.get("name", "Valued Client"),
            "email": client_row.get("email", ""),
            "risk_profile": client_row.get("risk_profile", "moderate"),
            "joined_date": client_row.get("joined_date", ""),
        }

        # Build portfolio
        portfolio = await _build_portfolio(client_id)

        # Latest market analysis from DB
        history = await state.db.get_analysis_history(limit=1)
        market_analysis: dict = {}
        if history:
            try:
                import aiosqlite
                async with aiosqlite.connect("wealthwatch.db") as conn:
                    conn.row_factory = aiosqlite.Row
                    async with conn.execute(
                        "SELECT analysis FROM market_analysis ORDER BY id DESC LIMIT 1"
                    ) as cur:
                        row = await cur.fetchone()
                        if row:
                            market_analysis = json.loads(row["analysis"])
            except Exception:
                pass

        # Latest news — prefer Redis-cached broadcast data to avoid re-running
        # the expensive SearXNG + Firecrawl + Gemini pipeline (up to 28s).
        news: list = []
        if state.cache and state.cache.is_available:
            try:
                broadcast = await state.cache.get_broadcast()
                if broadcast:
                    news = broadcast.get("news", [])
            except Exception:
                pass
        if not news and state.news_fetcher:
            try:
                news = await state.news_fetcher.fetch_market_news()
            except Exception:
                pass

        # Run report pipeline
        html_body = await run_report(client_data, portfolio, market_analysis, news)

        # Send email
        to_email = client_data["email"]
        if not to_email:
            await state.db.update_report_job(job_id, "failed", error_msg="Client has no email address")
            return

        success = await send_report_email(to_email, client_data["name"], html_body)
        now = datetime.utcnow().isoformat()

        if success:
            await state.db.update_report_job(job_id, "sent", sent_at=now)
            logger.info("Report job %d: sent to %s", job_id, to_email)
        else:
            await state.db.update_report_job(job_id, "failed", error_msg="Email delivery failed — check Gmail credentials")
            logger.error("Report job %d: email delivery failed", job_id)

    except Exception as exc:
        logger.error("Report job %d crashed: %s", job_id, exc, exc_info=True)
        try:
            await state.db.update_report_job(job_id, "failed", error_msg=str(exc))
        except Exception:
            pass
