# Deployment Runbook

## Prerequisites
- A VM with Docker + Docker Compose, ports 80/443 open
- A domain pointing at the VM (Telegram webhooks and Mini Apps require HTTPS)
- Bot token from @BotFather, OpenRouter API key(s)

## First deployment

```bash
git clone <repo> purposematch && cd purposematch
cp .env.example .env
```

Edit `.env`:

| Variable | Production value |
|---|---|
| `BOT_TOKEN` | from @BotFather |
| `PUBLIC_BASE_URL` | `https://your-domain.example.com` |
| `BOT_MODE` | `webhook` |
| `WEBHOOK_SECRET` | long random string |
| `JWT_SECRET` | ≥32 random bytes (`openssl rand -hex 32`) |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | strong, unique |
| `OPENROUTER_API_KEYS` | your key |
| `POSTGRES_PASSWORD` | strong (compose reads it too) |
| `ENV` | `production` |

TLS certificates:

```bash
sudo certbot certonly --standalone -d your-domain.example.com
mkdir -p nginx/certs
cp /etc/letsencrypt/live/your-domain.example.com/{fullchain.pem,privkey.pem} nginx/certs/
```

Launch:

```bash
docker compose up -d --build
docker compose logs -f app     # watch until "webhook set to …"
```

The app creates the schema and seed data on first boot and registers the Telegram
webhook automatically. Then, in @BotFather:

- **Bot Settings → Menu Button** → `https://your-domain.example.com/webapp/`
- `/setcommands` → paste:
  ```
  start - Start / main menu
  match - Find a partner
  end - End the conversation
  report - Report your partner
  block - Block your partner
  translate - Translate last message
  reveal - Offer mutual identity reveal
  invite - Invite friends
  premium - Premium plans
  cancel - Leave the queue
  help - All commands
  ```

## Smoke test
1. `curl https://your-domain/healthz` → `{"status":"ok"}`; `/readyz` → db+redis ok.
2. `/start` the bot from two Telegram accounts, complete onboarding on both.
3. `/match` → same category on both → they should connect within a few seconds.
4. From a third account, `/match` alone → after ~45 s the AI companion offer appears.
5. Open the Mini App and the admin dashboard.

## Operations

**Updates (brief-downtime, single node):**
```bash
git pull
docker compose build app
alembic_container_note: migrations run automatically at boot for additive changes;
docker compose up -d app          # ~5–10 s restart; nginx keeps serving 502→retry
```
For strict zero-downtime, run two app containers behind nginx `upstream` and roll them
one at a time; the stateless API + Redis-held chat state make this safe.

**Migrations (when you change models):**
```bash
docker compose exec app alembic revision --autogenerate -m "change"
docker compose exec app alembic upgrade head
```

**Backups:** `scripts/backup.sh` (add to cron, e.g. `0 3 * * *`), restore with
`scripts/restore.sh backups/<file>.sql.gz`. Redis holds only ephemeral state (queues,
buffers) — losing it drops active queues/chats but no durable data.

**Logs & monitoring:** JSON logs on stdout (`docker compose logs`), `/healthz` for
liveness, `/readyz` for dependency checks (503 when degraded — point uptime monitoring
here), `/metrics` for queue depths. Containers restart automatically
(`restart: unless-stopped` + Docker healthchecks).

## Troubleshooting

| Symptom | Check |
|---|---|
| Bot silent | `docker compose logs app` for webhook errors; `curl https://api.telegram.org/bot<TOKEN>/getWebhookInfo` — `last_error_message` tells you (cert? secret mismatch?) |
| Mini App blank | Must be opened via the bot's menu button (initData required); check browser console; `PUBLIC_BASE_URL` must match the served domain exactly |
| No matches ever | `/readyz` redis ok? Admin → Overview → live queues shows entries? Lower `matching.min_score` |
| AI features dead | `OPENROUTER_API_KEYS` set? App logs show `openrouter error`? Features degrade gracefully — matching still works |
| 429s on API | nginx `limit_req` or app rate limiter — legitimate spikes: raise `rate=20r/s` in nginx.conf |
| DB connections exhausted | Lower compose replicas or raise `pool_size` in `app/db/session.py` |

## Security checklist (before going live)
- [ ] Rotated `ADMIN_PASSWORD`, `JWT_SECRET`, `WEBHOOK_SECRET`, `POSTGRES_PASSWORD`
- [ ] `.env` not in git; server disk encrypted or access-controlled
- [ ] TLS auto-renewal (`certbot renew` cron + cert copy hook)
- [ ] Backups cron enabled and a restore rehearsed once
- [ ] `/admin/` optionally IP-allowlisted in nginx
