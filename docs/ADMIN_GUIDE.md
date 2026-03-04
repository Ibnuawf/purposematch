# Admin & Moderator Guide

Open `https://your-domain/admin/` and sign in with the credentials from `.env`
(`ADMIN_USERNAME` / `ADMIN_PASSWORD`). Rotate them after setup. Sessions last
`JWT_TTL_HOURS` (default 24 h). Every action you take is written to the audit log.

## 📊 Overview
DAU/WAU/MAU, 7-day conversation volume, human-match vs AI-fallback rate, average chat
length, pending reports, blocks, premium subscriptions, referral growth, live queue sizes,
category popularity, top countries. Use the human-match % as your north star: if AI
fallback climbs, your queues are too thin at those hours — consider notification nudges
or category consolidation.

## 👥 Users
Search by Telegram ID, internal ID, or username. The detail view shows profile summary,
stats, reports against them, premium status, and sanction history.

Actions: **Warn** (3 active warnings auto-suspend) · **Mute** · **Suspend** (days
configurable) · **Ban** (permanent until lifted) · **Lift** any active sanction ·
**Grant premium** days · **Soft-delete** (reversible via Restore).

## 🚩 Reports
Pending reports show the reporter → reported pair, reason, and the AI verdict if one ran.
Open a report to read the transcript evidence — messages from the reported user are
highlighted. Remember: transcripts exist *only because* a report was filed.

- **Run AI review** re-runs the AI (via OpenRouter) on the evidence (verdict: violation?,
  category, confidence, recommended action).
- **Uphold** (optionally attaching a sanction) — costs the reported user reputation.
- **Reject** — after 3 rejected reports, the *reporter* starts losing reputation
  (false-report protection).

Auto-suspension triggers only on ≥ `safety.auto_suspend_report_count` **distinct**
reporters, so brigading with duplicate accounts is the only way to abuse it — watch the
audit log for clusters.

## ⚖️ Appeals
Users appeal from the Mini App. **Accept** lifts the sanction and reactivates the account;
**Deny** closes it. Appeals are one-per-sanction.

## 🎯 Categories
Create (slug + name + icon), rename, reorder (sort order), enable/disable, archive — all
live. Disabled categories vanish from the bot immediately; people already chatting are
unaffected.

## 🎚️ Feature toggles
Platform-wide switches with ~30 s propagation: voice messages, translation, AI fallback,
ratings, history, premium, referrals, favourites, compatibility score, analytics,
notifications, icebreakers, conversation timer, export, custom categories.

## ⚙️ Settings (the control room)
Grouped, JSON-valued, live:

- **queue.** — AI-fallback delay, hard max wait, matchmaker tick, idle/max conversation
  timeouts, daily match limits (free/premium).
- **matching.** — the weight of every scoring component, base threshold, decay speed.
  Raising `min_score` improves match quality but lengthens waits.
- **safety.** — reports/day cap, auto-suspend threshold, warning limit, suspension length,
  blocked words list, relay flood limit, false-report penalty.
- **reputation.** — deltas for completed chats, 5★/1★ ratings, upheld reports, blocks.
- **ai.** — the companion system prompt (template var `{category}`), moderation
  auto-action confidence threshold, companion turn cap.
- **referral.** — premium days per reward, chats the invitee must complete.

## ✉️ Notification templates
Every outbound notification (match found, queue updates, AI offers, daily reminder,
weekly summary, badges, referral rewards, premium expiry, warnings, suspensions) is an
editable template with its own on/off switch. Placeholders like `{name}`, `{score}`,
`{days}` are filled at send time. Users can additionally opt out of non-essential kinds
in the Mini App; safety and match notifications always deliver.

## 💎 Premium
Create/edit plans (name, days, price in Telegram Stars, features, enabled). Purchases run
through the bot via Stars invoices; you can also grant days manually from a user page.
Referral rewards draw from `referral.reward_premium_days`.

## 📜 Audit log
Chronological record of every admin mutation: sanctions, report resolutions, category
edits, flag flips, setting changes, premium grants, deletions. If something changed,
it's here.

## Moderator quick-reference

| Situation | Action |
|---|---|
| Spam/scam confirmed in evidence | Uphold + suspension (or ban for scams) |
| Harassment, first offence | Uphold + warning |
| Evidence doesn't support the claim | Reject (reporter accumulates false-report strikes) |
| User reported by many distinct accounts | Already auto-suspended — review ASAP, lift if clean |
| Sincere appeal, first offence | Accept |
| Word cropping up in scams | Add to `safety.blocked_words` |
