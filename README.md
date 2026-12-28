# WealthWatch

**An AI-powered financial market intelligence and wealth management platform for independent wealth managers.**

WealthWatch gives advisors a real-time command centre — live Indian market data via Upstox, LangGraph-driven AI analysis, client portfolio and goal tracking, and automated HTML email reports — all in a single self-hosted application.

---

## Features

### For Wealth Managers
- **Live Market Data** — Nifty 50, Sensex, NSE equities, and ETFs via the Upstox v2 API (authenticated OAuth2 with single-use CSRF `state`)
- **AI Market Analysis** — LangGraph + Gemini pipeline runs every 60 seconds **while at least one WebSocket client is connected** and broadcasts updates in real time
- **Stock Intelligence** — Analyze a stock across authorized client portfolios with deterministic relevance scoring and grounded explanations (`backend/agents/wealth_manager_graph.py`)
- **Client Portfolio Management** — Manage clients, deposits, open/close investments, and view realized & unrealized P&L (with `GET /api/clients` powered by a single aggregate SQL query)
- **Goal Tracking** — Create, update, and delete financial goals per client
- **Automated Email Reports** — Trigger a per-client LangGraph report pipeline delivered via Gmail SMTP
- **News Intelligence** — SearXNG + Firecrawl + Gemini pipeline with 15-minute shared Redis caching and distributed locking

### For Clients
- **Self-Service Portal** — Log in to view portfolio holdings, P&L, goals, and report history
- **On-Demand Reports** — Request a portfolio report delivered to email

### Security & Infrastructure
- **Strict `JWT_SECRET` Validation** — Server refuses to start if `JWT_SECRET` is missing, shorter than 32 characters, low-entropy, or matches known placeholder values
- **Multi-Tenant Ownership Guards** — Reusable `verify_client_ownership` helper returns `404` unless the client belongs to the authenticated wealth manager; deposit, investment, and goal queries are scoped by `client_id`
- **Authenticated API & WebSocket** — Market, news, OAuth initiation (`/auth`), and WebSocket (`/ws`) endpoints require valid JWTs; `/callback` validates a single-use, 10-minute `state` token
- **Shared Redis Caching** — News and AI summaries cached for 15 minutes with atomic Lua lock/release and OAuth state storage (with in-memory fallback when Redis is offline)
- **SQLite WAL** — Async SQLite database via `aiosqlite`

---

## Architecture

```
┌───────────────────────────────────────────────────────────┐
│                    Next.js 16 Frontend                    │
│    (Tailwind v4 · shadcn/ui · TypeScript · Port 3000)     │
└──────────────────────────┬────────────────────────────────┘
                           │  HTTP /api/*, /auth, /callback (rewrites proxy)
                           │  WebSocket ws://localhost:4040/ws?token=<jwt>
                           ▼
┌───────────────────────────────────────────────────────────┐
│                 FastAPI Backend (Port 4040)               │
│                                                           │
│  ┌──────────────┐  ┌───────────────────┐  ┌────────────┐  │
│  │  JWT Auth    │  │ Feature Routers   │  │ WebSocket  │  │
│  │  WM + Client │  │ backend/web/      │  │ Manager    │  │
│  │              │  │ routers/*.py      │  │            │  │
│  └──────────────┘  └─────────┬─────────┘  └─────┬──────┘  │
│                              │                  │         │
│  ┌───────────────────────────┼──────────────────┼───────┐ │
│  │               Data & AI Services             │       │ │
│  │  SQLite (aiosqlite) · Redis Cache · Upstox Client    │ │
│  │  NewsFetcher (SearXNG + Firecrawl) · Gemini          │ │
│  │  LangGraph: market_graph · report_graph · wm_graph   │ │
│  └──────────────────────────────────────────────────────┘ │
└───────────────────────────────────────────────────────────┘
```

### Feature Routers (`backend/web/routers/`)

`backend/web/routes.py` aggregates the following routers and exposes runtime singleton setters backed by `backend/web/state.py`:

| Router | Responsibilities |
|---|---|
| `auth.py` | `POST /api/auth/register`, `POST /api/auth/wm-login`, `POST /api/auth/client-login`, `GET /api/wm/me`, `GET /auth`, `GET /callback` |
| `clients.py` | `GET/POST /api/clients`, `PUT/DELETE /api/clients/{client_id}`, deposits, investments |
| `portfolio.py` | `GET /api/clients/{client_id}/portfolio`, `GET /api/client/me`, `GET /api/client/me/portfolio` |
| `reports.py` | `POST /api/client/me/request-report`, `GET /api/client/me/reports`, `POST /api/clients/{client_id}/request-report` |
| `goals.py` | WM and client portal financial goal endpoints |
| `market.py` | `GET /api/health`, `/api/market/overview`, `/api/markets/assets`, `/api/markets/stocks/{symbol}/news`, `POST /api/market/trigger-analysis`, `/api/market/analysis/history`, `/api/wm/stock-analysis/{symbol}` |
| `news.py` | `GET /api/news`, `GET /api/news/{symbol}` |
| `ws.py` | `WS /ws` (JWT query-param auth, close code `1008` on rejection) |

---

## Quick Start

### Prerequisites
- Python 3.13 (3.11+ supported)
- Node.js 22+ / npm
- Redis (optional — caching disabled when offline; OAuth state falls back to memory)
- A [Gemini API key](https://ai.google.dev/) (optional — AI features fall back gracefully without it)

### Local Development

#### 1. Backend
```bash
cd backend
cp .env.example .env
# Generate a strong JWT_SECRET and add it to .env:
python -c "import secrets; print(secrets.token_urlsafe(32))"

pip install -r requirements.txt
python main.py
# → http://localhost:4040
```

#### 2. Frontend
```bash
cd frontend
npm ci
npm run dev
# → http://localhost:3000
```

### Docker Compose

Make sure `backend/.env` exists with a strong `JWT_SECRET` first:

```bash
docker compose up --build
# Frontend → http://localhost:3000
# Backend  → http://localhost:4040
# Redis    → localhost:6379
```

`frontend` proxies `/api/*`, `/auth`, and `/callback` to `http://backend:4040` via `BACKEND_URL`.

---

## Configuration

Copy `backend/.env.example` to `backend/.env`:

```env
# Server
PORT=4040

# Required — server fails at startup if missing, <32 chars, low-entropy, or a placeholder
JWT_SECRET=
JWT_EXPIRE_HOURS=24

# AI Models (optional)
GEMINI_API_KEY=your_gemini_api_key_here
GEMINI_MODEL=gemini-3.8-flash
OPENAI_API_KEY=your_openai_api_key_here

# Upstox API v2 (optional)
UPSTOX_API_KEY=your_upstox_api_key_here
UPSTOX_SECRET_KEY=your_upstox_secret_key_here
UPSTOX_REDIRECT_URI=http://localhost:4040/callback

# Email Reports (Gmail SMTP, optional)
GMAIL_SENDER=your_email@gmail.com
GMAIL_APP_PASSWORD=your_app_password

# Redis Cache (optional — server starts without it)
REDIS_URL=redis://localhost:6379

# News Pipeline (optional — SearXNG + Firecrawl)
SEARXNG_BASE=https://your-searxng-instance/search
FIRECRAWL_BASE=https://your-firecrawl-instance
FIRECRAWL_API_KEY=your_firecrawl_api_key_here

# Intervals
SNAPSHOT_INTERVAL_HOURS=1
ANALYSIS_INTERVAL=60
```

---

## Authentication & Public Routes

| Role | Login endpoint | Token payload |
|---|---|---|
| Wealth Manager | `POST /api/auth/wm-login` | `{sub, role: "wm", email}` |
| Client | `POST /api/auth/client-login` | `{sub, role: "client", wm_id}` |

- Passwords hashed with `bcrypt` directly (Python 3.13 compatible).
- Token expiry defaults to 24 hours (`JWT_EXPIRE_HOURS`).
- **Authenticated routes**:
  - WM-only (`require_wm`): `/api/wm/*`, `/api/clients*`, `/api/deposits*`, `/api/investments*`, `/api/markets/stocks/{symbol}/news`, `/api/market/trigger-analysis`, `/api/market/analysis/history`, `/auth`.
  - Client-only (`require_client`): `/api/client/me*`.
  - Any valid JWT (`require_any`): `/api/market/overview`, `/api/markets/assets`, `/api/news`, `/api/news/{symbol}`, and `WS /ws?token=<jwt>`.
- **Intentionally public routes**:
  - `GET /api/health` — non-sensitive liveness/readiness probe (`{"status": "ok", "redis": bool}`).
  - `POST /api/auth/register`, `POST /api/auth/wm-login`, `POST /api/auth/client-login` — auth bootstrap endpoints.
  - `GET /callback` — external Upstox OAuth redirect (cannot send JWT headers); protected by a single-use, 10-minute CSRF `state` token created by `GET /auth`.

---

## Tests & CI

```bash
cd backend
JWT_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')" python -m pytest tests/ -v
```

Test suites:
- `tests/test_cache.py` — Redis caching, stampede prevention, client isolation (integration test auto-skips if Redis is offline)
- `tests/test_routes.py` — JWT handler, portfolio math, role enforcement, `/api/health`, `/api/client/me`
- `tests/test_security_isolation.py` — Two-WM isolation across a temp SQLite DB, missing/invalid/expired tokens, WebSocket auth, Upstox OAuth `state` protection
- `tests/test_performance.py` — WebSocket-gated ingestor loop and single-query aggregate SQL for `GET /api/clients`
- `tests/test_wm_analysis.py` — Stock intelligence LangGraph workflow and multi-WM isolation

GitHub Actions (`.github/workflows/ci.yml`) runs the backend pytest suite and frontend TypeScript check (`npx tsc --noEmit`) on every push and pull request.

---

## Tech Stack

### Backend
- **FastAPI 0.115** + **uvicorn**
- **LangGraph** + **LangChain** + **Gemini** (`gemini-3.8-flash` default, configurable via `GEMINI_MODEL`; `gemini-3.5-flash-lite` is available as a lower-cost option)
- **SQLite** (`aiosqlite`, WAL mode)
- **Redis** (`redis[asyncio]`)
- **Upstox v2 API** + **yfinance** (portfolio live price lookup)
- **SearXNG** + **Firecrawl** (news pipeline)
- **python-jose** (JWT) + **bcrypt**
- **httpx** + **Gmail SMTP** (via `smtplib` / `asyncio.to_thread` in `services/email_service.py`)

### Frontend
- **Next.js 16** (App Router) + **React 19** + **TypeScript 5**
- **Tailwind CSS v4** + **shadcn/ui** + **lucide-react** + **recharts**
- Native **WebSocket** for live market updates

---

## Project Structure

```
WealthWatch/
├── .github/workflows/
│   └── ci.yml                       # Backend pytest + frontend type-check CI
├── docker-compose.yml               # Redis + backend + frontend stack
├── backend/
│   ├── Dockerfile
│   ├── main.py                      # FastAPI app, WebSocket-gated ingestor loop, lifespan
│   ├── config.py                    # Env config + strict JWT_SECRET validation
│   ├── requirements.txt
│   ├── .env.example
│   ├── auth/
│   │   ├── jwt_handler.py           # Token creation/decoding, bcrypt hashing
│   │   └── dependencies.py          # require_wm / require_client / require_any
│   ├── agents/
│   │   ├── market_graph.py          # LangGraph market analysis pipeline
│   │   ├── report_graph.py          # LangGraph client report pipeline
│   │   └── wealth_manager_graph.py  # LangGraph WM stock analysis pipeline
│   ├── data/
│   │   ├── database.py              # aiosqlite wrapper + aggregate SQL client query
│   │   ├── redis_cache.py           # Shared cache, distributed locks, OAuth state
│   │   ├── news_fetcher.py          # SearXNG + Firecrawl + Gemini news
│   │   └── upstox_client.py         # Upstox v2 OAuth + live data
│   ├── services/
│   │   └── email_service.py         # Gmail SMTP email delivery
│   ├── web/
│   │   ├── state.py                 # Shared singletons + verify_client_ownership
│   │   ├── routes.py                # Aggregator router + singleton setters
│   │   ├── ws_manager.py            # WebSocket connection manager
│   │   └── routers/                 # auth, clients, portfolio, reports, goals, market, news, ws
│   └── tests/
│       ├── conftest.py
│       ├── test_cache.py
│       ├── test_performance.py
│       ├── test_routes.py
│       ├── test_security_isolation.py
│       └── test_wm_analysis.py
└── frontend/                        # Next.js 16 app
    ├── Dockerfile
    ├── next.config.mjs              # Proxy rewrites using BACKEND_URL
    ├── app/                         # Manager & client routes
    ├── components/                  # UI components
    └── lib/                         # API helpers, session, types
```
