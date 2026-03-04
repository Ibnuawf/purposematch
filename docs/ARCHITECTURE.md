# Architecture

## Overview

One Python process (horizontally scalable behind nginx) hosts four cooperating parts:

```
                        ┌────────────────────────────────────────────┐
 Telegram ── webhook ──▶│ FastAPI                                    │
                        │  /tg/webhook  → aiogram Dispatcher         │
 Mini App ── HTTPS ────▶│  /api/v1/*    → Mini App API (JWT user)    │
 Admin SPA ─ HTTPS ────▶│  /api/admin/* → Admin API (JWT admin)      │
                        │  /webapp /admin → static SPAs              │
                        ├────────────────────────────────────────────┤
                        │ background tasks (same event loop):        │
                        │  • matchmaker  (pairing / AI offers)       │
                        │  • scheduler   (timeouts, reminders)       │
                        └───────┬───────────────────┬────────────────┘
                                │                   │
                     PostgreSQL or SQLite     Redis or fakeredis
                       (durable domain)   (queues, relay state,
                                           buffers, cache, limits)
                                │
                       OpenRouter API (model set by AI_MODEL,
                        automatic rotation across a key pool)
                     AI companion · report review · icebreakers
```

Deployment profiles:

- **Docker/VPS** — PostgreSQL + real Redis (`docker-compose.yml`).
- **Single-process shared hosting** (e.g. Alwaysdata) — SQLite
  (`DATABASE_URL=sqlite+aiosqlite:///…`) + in-memory fakeredis
  (`REDIS_URL=memory://`). Same code, no external services.

## Data ownership

**Database** — durable domain state: users, profiles, categories, conversations
(metadata only), ratings, favourites, reports + evidence, sanctions, appeals, blocks,
reputation events, badges, referrals, premium plans/subscriptions, feature flags,
runtime settings, notification templates, audit log.

**Redis** — hot ephemeral state:

| Key pattern | Purpose |
|---|---|
| `q:cat:{slug}` / `q:user:{id}` | matching queue entries (full candidate JSON) |
| `chat:active:{user_id}` | active conversation state for the relay hot path |
| `chat:buffer:{conv_id}` | capped 200-message buffer, 24 h TTL — becomes report evidence |
| `chat:last:{conv_id}` | last-activity timestamp (idle timeout) |
| `ai:history:{conv_id}` | AI companion rolling history |
| `pend:pairs`, `pend:user:{id}` | reserved switch-to-human offers |
| `cfg:settings`, `cfg:flags` | 30 s cache over admin-editable config |
| `rl:*`, `daily:matches:*` | rate limits and daily match counters |

## Matching flow

1. User picks a category → a **candidate document** (profile + blocks + premium status)
   is snapshotted into the Redis queue.
2. The **matchmaker** ticks every `queue.match_check_interval` seconds:
   - hard filters: mutual blocks, gender preference;
   - weighted score (`matching.weights`) across languages, language-exchange fit,
     geo, timezone, age, interests, skills, goals, experience, availability, reputation
     proximity;
   - the acceptance threshold starts at `matching.min_score` and decays by
     `matching.score_decay_per_30s` — long waits relax standards;
   - premium entries are ordered first.
3. Both free → conversation starts instantly with score + reasons + AI icebreakers.
4. One side is mid-AI-chat → both are reserved into a **pending offer**; the AI-side user
   gets *switch / stay / later*; unanswered offers dissolve after 120 s and re-queue everyone.
5. Waiting past `queue.ai_fallback_seconds` triggers the **AI companion offer**; past
   `queue.max_wait_seconds` the search auto-cancels.

## Anonymous relay

The bot re-sends content between partners, so neither ever learns the other's Telegram
identity. Per message: blocked-word filter → flood limiter → Redis evidence buffer →
counters → delivery. Voice notes relay via `file_id`. Mutual `/reveal` is the only path
that exchanges usernames.

## Safety pipeline

```
report filed ──▶ Redis buffer persisted as evidence ──▶ AI reviews transcript
     │                                                        │
     ├─ ≥5 distinct pending reporters → auto-suspend          ├─ structured verdict stored
     │  (mass-report protection is reporter-distinct)         │  on the report
     └─ reporter over daily cap → rejected                    └─ high-confidence "warning"
                                                                 auto-applies; anything
                                                                 heavier waits for a human
```

Warnings escalate to suspension at `safety.warning_limit`. Suspensions expire via the
scheduler. Appeals are filed in the Mini App and reviewed in the dashboard; acceptance
lifts the sanction. Repeatedly rejected reports cost the reporter reputation
(false-report detection).

## AI integration (OpenRouter)

Three layers, so that no user-facing flow ever waits on a model and free quota is not
wasted re-discovering what is already known to be down:

| Layer | File | Responsibility |
|---|---|---|
| Health | `app/services/ai/health.py` | Which models/keys are cooling, circuit breaker, demand-gated recovery probe |
| Transport | `app/services/ai/client.py` | One bounded HTTP call chain |
| Quota | `app/services/ai/gateway.py` | Result cache, single-flight, negative cache |

**Bounded latency.** Every logical call carries a wall-clock `budget`
(interactive 12s · warm/background 20s · moderation 45s). The per-request read timeout
scales with `max_tokens` and is clamped to the remaining budget, and at most
`MAX_ATTEMPTS = 3` HTTP requests are made regardless of how many models × keys exist.

**Quota efficiency.** A model that returns an upstream 429 is skipped for 5 minutes
(404 → 24h); a key that returns 401/402 is skipped for an hour. After three total
failures the circuit breaker opens and calls return instantly with *zero* HTTP.
Recovery probes are limited to one per 5 minutes and only fire if real demand was
turned away — an idle bot in a degraded state makes no API calls at all.

**Caching** (namespace `ai:v1`, bump to mass-invalidate): icebreakers per
category+interest bucket 6h · translations by text hash 24h · topic ideas 30min ·
profile tips by profile-content hash 24h · AI-companion openers as a 5-variant pool
12h · moderation verdicts per report 1h. Single-flight means N concurrent identical
prompts cost **one** API call. Companion replies are never cached.

**Nothing user-facing blocks on AI.** The match announcement uses
`icebreakers_cached()` — one Redis read, else per-category static lines — and warms the
cache in the background for the next pair. Handlers `commit()` before any AI await so a
slow model cannot pin a database connection.

Every feature has a static fallback, so a `None` result is a normal, cheap outcome.

## Configuration model

`AppSetting` and `FeatureFlag` rows are the single source of truth, fronted by a 30-second
Redis cache. Admin writes invalidate the cache, so queue timers, matching weights, safety
thresholds, AI prompts, and feature switches all apply platform-wide within seconds —
no deploys, no restarts.

## Security

- **Users:** Telegram WebApp `initData` HMAC validation (per official spec, 1 h max age)
  → short-lived JWT (`kind=user`).
- **Admin:** env-bootstrapped credentials (constant-time compare) → JWT (`kind=admin`);
  login rate-limited; every mutation audit-logged.
- Webhook guarded by Telegram's `secret_token` header; SQL via ORM bound params only;
  Pydantic validation on all inputs; secure headers + CSP middleware; CORS restricted;
  TLS + per-IP rate limit at the proxy; secrets only via environment.

## Scaling notes

The matchmaker and scheduler are single-flight by design (run one app replica, or split
API replicas from one worker replica by env flag if needed later). Queue operations are
O(n²) per category per tick — fine into the thousands of concurrent waiters per category;
past that, shard queues by region or move scoring into a Redis-side worker pool.
