# 💫 PurposeMatch

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![CI](https://github.com/Ibnuawf/purposematch/actions/workflows/ci.yml/badge.svg)

An anonymous, purpose-based human matching platform on Telegram. Not a random chat bot —
PurposeMatch connects people who **want the same thing at the same moment**: a coding partner,
English practice, a study buddy, startup brainstorming, interview practice and 25+ more categories.

## What's inside

| Surface | What it does |
|---|---|
| **Telegram Bot** | Onboarding, matching, anonymous chat relay (text + voice), AI fallback companion, ratings, reports, referrals, premium purchases (Telegram Stars) |
| **Mini App** (`/webapp`) | Profile & preferences, history, favourites, analytics, notification settings, premium, appeals — theme-aware (light/dark) |
| **Admin Dashboard** (`/admin`) | Users, reports with transcript evidence + AI verdicts, appeals, categories CRUD, feature toggles, live runtime settings (matching weights, queue timers, safety thresholds, AI prompts), notification templates, premium plans, audit log, analytics |
| **API** (`/api/docs`) | OpenAPI-documented FastAPI backend powering both frontends |

### Key design points

- **Anonymity first.** Partners only ever see a chosen display name. Telegram identity is
  exchanged only through explicit *mutual* reveal.
- **Privacy-first safety.** Live messages are never persisted — only a short-lived Redis buffer
  exists. When a user files a report, that buffer becomes evidence, and only then does the AI
  (LLM via OpenRouter) review the transcript and recommend an action. Nothing is scanned proactively.
- **Weighted matching engine.** Languages, language-exchange fit, country/city, timezone, age,
  interests, skills, goals, experience, availability, reputation — all weights live in the DB
  and are editable from the admin panel. The score threshold decays with queue wait time, and
  premium users get queue priority.
- **AI fallback that never blocks a human match.** If nobody compatible is free, the user can
  chat with an AI companion while the search continues. When a human match appears they get
  *switch / stay / later* — never forced.
- **Everything toggleable.** 15 feature flags and ~30 runtime settings apply within seconds,
  without deploys.

## Quick start (local development)

```bash
# 1. Prerequisites: Python 3.11+, PostgreSQL, Redis (or use docker for those two)
docker run -d -p 5432:5432 -e POSTGRES_PASSWORD=purposematch -e POSTGRES_USER=purposematch -e POSTGRES_DB=purposematch postgres:16-alpine
docker run -d -p 6379:6379 redis:7-alpine

# 2. Configure
cp .env.example .env
#    set BOT_TOKEN (from @BotFather), OPENROUTER_API_KEYS, DATABASE_URL/REDIS_URL to localhost

# 3. Install & run
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m app.main                                # or: uvicorn app.main:app --port 8080
```

The app auto-creates the schema and seeds categories/badges/settings on first boot
(Alembic owns migrations from then on: `alembic upgrade head`).

- Bot: message your bot on Telegram (`/start`)
- Mini App: `http://localhost:8080/webapp/` (register the URL with @BotFather → Bot Settings → Menu Button for in-Telegram use)
- Admin: `http://localhost:8080/admin/` (credentials from `.env`)
- API docs: `http://localhost:8080/api/docs`

## Production deployment

```bash
cp .env.example .env        # fill in production values, BOT_MODE=webhook
mkdir -p nginx/certs        # put fullchain.pem + privkey.pem here (certbot)
docker compose up -d --build
```

See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for TLS, backups (`scripts/backup.sh` /
`scripts/restore.sh`), webhook setup, and zero-downtime updates.

## Tests

```bash
pip install pytest pytest-asyncio aiosqlite
pytest -q          # 38 tests: matching engine, moderation pipeline, referrals, auth
```

## Tech highlights

- **Explainable weighted matching** — `app/services/matching.py` is a pure-function scoring
  engine that returns both a 0–100 score and human-readable reasons; weights are DB-backed and
  admin-tunable, with a wait-time-decaying threshold and thin-pool fast path.
- **Async Python stack** — aiogram 3 (bot), FastAPI (API), SQLAlchemy 2 async + asyncpg,
  Redis for queues/buffers, all supervised background workers.
- **Schema migrations** with Alembic; auto-seeded settings, categories and badges.
- **Dockerized deployment** — multi-service `docker-compose.yml` (app, PostgreSQL, Redis, nginx
  TLS termination), plus backup/restore scripts.
- **Pytest suite** covering the matching engine, moderation pipeline, referrals, keyboards and
  auth, with CI (ruff + pytest) on every push.

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — components, data flows, Redis keys, schema
- [docs/ADMIN_GUIDE.md](docs/ADMIN_GUIDE.md) — operating the platform day-to-day
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) — production runbook & troubleshooting
- `/api/docs` — live OpenAPI reference

## Repository layout

```
app/
  bot/          aiogram handlers, keyboards, middleware
  api/          FastAPI routes (miniapp, admin, system) + schemas
  services/     domain logic: matching, queue, chat, pairing, moderation,
                gamification, premium, notifications, analytics, ai/*
  workers/      matchmaker loop + scheduler
  core/         redis cache, security (initData HMAC, JWT), rate limit,
                runtime settings/feature flags
  db/           SQLAlchemy models, session, seed
webapp/         Telegram Mini App (vanilla JS SPA)
admin/          Admin dashboard (vanilla JS SPA)
migrations/     Alembic
tests/          pytest suite
nginx/ scripts/ docker-compose.yml Dockerfile
```

## License

MIT — see [LICENSE](LICENSE).
