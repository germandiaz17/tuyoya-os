# Plan: TuyOS SaaS (rama `saas`)

Goal: turn TuyOS from a single-store tool (TuyoYa) into a multi-store product that any
cash-on-delivery dropshipper on Dropi can pay for and have running the same day, with **zero
technical friction**: no API keys, no MCP URLs, no tokens, no .env. The customer pays (or is one of
the first beta stores), clicks a few "Conectar" buttons, answers 3 questions and TuyOS is operating.
Code in English, user-facing text in Spanish (Colombia, concise). TuyoYa becomes tenant #1 and must
keep working at every step.

## 0. Principle: the customer never sees a credential

| Connection | Today (TuyoYa) | SaaS (what the customer does) | What TuyOS does behind |
| --- | --- | --- | --- |
| AI (Claude) | `ANTHROPIC_API_KEY` in .env | Nothing | One platform key; cost included in the plan; per-tenant usage metering and monthly cap |
| Shopify | Custom app, webhook secret, admin token in .env | Clicks **Conectar Shopify** → approves in Shopify | Public Shopify app (OAuth install); registers webhooks and reads orders itself |
| Dropi | MCP OAuth button (already built: `services/mcp_oauth.py`) | Clicks **Conectar Dropi** → logs in on Dropi | Same OAuth, stored per tenant; auto-renew; alert if it expires |
| WhatsApp | Own Meta app, WABA, phone id, token, templates created by CLI | Clicks **Conectar WhatsApp** → Meta popup (Embedded Signup): picks or creates the business number, adds a payment method in Meta | TuyOS as Meta **Tech Provider**: receives WABA + phone id, subscribes webhooks, creates and submits the templates automatically, shows their approval state |
| Meta Ads | Token pasted in .env | Clicks **Conectar Meta Ads** → Facebook login, picks the ad account | Facebook Login for Business (`ads_read`); maps campaigns to products automatically by name, the customer only fixes the doubtful ones |
| Push (phone) | VAPID keys in .env | Taps "Instalar app" and "Permitir notificaciones" | Platform VAPID keys |
| AI agents (Claude, Duet) | Agent token in the URL | Clicks **Conectar con Claude** (copy one link) | Per-tenant agent token or OAuth on the agent MCP |
| Business rules | 40+ env vars | 3 questions in the wizard (see §3) | Smart defaults from TuyoYa; products, costs and prices pulled from Dropi/Shopify |

External approvals to start NOW (they take weeks and block the zero-friction WhatsApp/Shopify/Meta flows):
1. Meta Business verification of the TuyOS company + app review as **WhatsApp Tech Provider**
   (`whatsapp_business_management`, `whatsapp_business_messaging`) and `ads_read` advanced access.
2. Shopify Partner account + public app (start as unlisted install link; App Store listing later).
3. Legal entity (SAS) and data-processing policy (Ley 1581) — needed by Meta verification and billing.

Fallback while the approvals are pending (beta): **concierge onboarding** — the customer joins a
20-minute call and we connect each piece for them from the admin console (§6). The product flow is
built so the same screens work for both.

## 1. Architecture

Shared database, shared app, **tenant_id on every business row**, enforced twice:
- **App layer:** every query goes through a tenant-scoped session (`TenantSession`) that adds
  `tenant_id` filters; repositories never take raw sessions.
- **Database layer:** Postgres Row-Level Security policies on every tenant table, keyed on
  `SET LOCAL app.tenant_id`; the app DB role has no BYPASSRLS. A bug in the app cannot leak data
  across stores.

Components (same codebase, split by role):
- `api` (FastAPI): panel API, auth, onboarding, billing webhooks, provider webhooks.
- `worker` (arq/Redis): every job carries `tenant_id`; per-tenant fairness (round-robin queues) and
  per-tenant rate limits for WhatsApp, Dropi and Claude.
- `web` (Angular PWA): same panel + onboarding wizard + account/billing pages.
- `admin` console (internal): list tenants, health of each connection, impersonate (audited),
  usage and invoices.
- Postgres (managed or VPS with daily off-site backups + PITR), Redis.

Webhook routing:
- Shopify: one public app; route by `X-Shopify-Shop-Domain` → tenant.
- WhatsApp: one Meta app; route by `phone_number_id` → tenant.
- Dropi: per-tenant webhook path `/webhooks/dropi/{tenant_key}` (if used) + MCP polling per tenant.

## 2. Data model changes

- New: `tenants` (id, slug, name, status: trial/active/past_due/cancelled, plan, trial_ends_at,
  timezone, created_at), `users` (email, password hash argon2, name), `memberships`
  (user, tenant, role: owner/operator/viewer), `invites`, `tenant_connections` (tenant, kind:
  shopify/dropi/whatsapp/meta, status, external ids, encrypted credentials, last_ok_at, last_error),
  `tenant_config` (typed business settings, replaces env business vars), `usage_daily` (tenant,
  orders_managed, messages, ai_tokens), `subscriptions` + `invoices`, `audit_log`.
- Add `tenant_id` (FK, indexed, NOT NULL) to: orders, order_events, messages, webhook_receipts,
  settings, push_subscriptions, products, tasks, task_comments, stock_snapshots, ad_spend_daily,
  carrier_outcomes. Unique constraints become per tenant (e.g. `(tenant_id, shopify_id)`).
- Secrets: credentials encrypted at rest (envelope encryption, key from env/KMS), never returned by
  the API, never logged.
- Migration: one alembic migration creates `tenants`, inserts TuyoYa as tenant 1, backfills
  `tenant_id`, moves TuyoYa's env business values into `tenant_config`, then adds NOT NULL + RLS.

## 3. Onboarding (target: paid → operating in under 15 minutes)

Wizard, one screen per step, progress bar, every step skippable and resumable:
1. **Cuenta:** email + password (or Google). Trial starts here.
2. **Conectar Shopify** (button) → orders start arriving.
3. **Conectar Dropi** (button) → products, costs and stock pulled automatically.
4. **Conectar WhatsApp** (button, Embedded Signup) → templates submitted automatically; until they
   are approved TuyOS shows "en aprobación" and queues confirmations.
5. **3 preguntas:** ¿A qué zonas no despachas? (preselected remote departments) · ¿Desde cuánto
   flete revisamos el pedido? (default $25.000) · ¿A qué hora no escribimos a clientes? (default never).
6. **Opcional:** Conectar Meta Ads · Instalar app en el celular · Conectar con Claude.
7. **Listo:** a test "pedido de ejemplo" walk-through in demo mode showing what will happen.

Connection health page: one green/red card per connection with a "Reconectar" button; the panel
banner and push alert when one breaks.

## 4. Billing and trial

- Trial: **14 days free, no card**, full product, limit 300 managed orders. Day 10 and 13 reminders
  (email + panel banner) with the value delivered so far ("TuyOS confirmó 214 pedidos y rescató 9
  novedades").
- Plans (to validate): Emprendedor $149.000 (300 orders/mo), Pro $349.000 (1.000), Operación
  $799.000 (3.000, then $250/order). Beta founders: first 10 stores 50% off for life.
- After trial without payment: read-only panel, automations paused (never delete data for 30 days).
- Payment provider for recurring COP charges: **to decide** (Wompi, Mercado Pago, others); must
  support cards + PSE and recurring subscriptions via API.
- Metering: an order counts as "managed" once TuyOS sends its first confirmation.

## 5. Platform

- Hosting: cloud VPS (start: one 4–8 GB VPS with docker compose, Caddy TLS, domain
  `app.tuyos.co`-style) + managed or replicated Postgres with daily off-site backups; move to managed
  containers when > 50 tenants.
- Observability: structured logs with `tenant_id`, Sentry-style error tracking, uptime checks,
  per-tenant connection health job.
- Security: RLS, encrypted secrets, rate limits on auth, CSRF on cookies, audited impersonation,
  2FA for owners (later).
- Data protection (Ley 1581): privacy policy, data-processing contract with each store, customer
  data deletion on cancel (+30 days), no cross-tenant sharing of buyer data.

## 6. Phases (build with agents; each phase ends with tests green and TuyoYa still working)

| Phase | Scope | Target |
| --- | --- | --- |
| F0 | Branch `saas`, this plan, external approvals started (Meta, Shopify Partner, SAS) | Dec 13–14 |
| F1 | Tenancy core: tenants, tenant_id + migration/backfill, TenantSession, RLS, worker jobs with tenant, cross-tenant leak tests | Dec 14–21 |
| F2 | Users, memberships, roles, login/register, invites; tenant_config replacing env business vars | Dec 21–28 |
| F3 | Connections per tenant: Dropi OAuth per tenant, Shopify OAuth app, WhatsApp Embedded Signup (+ manual concierge path), Meta Login; connection health page | Dec 28–Jan 7 |
| F4 | Onboarding wizard + 3 questions + demo walk-through; admin console | Jan 4–10 |
| F5 | Trial, plans, metering, payment provider, dunning | Jan 8–14 |
| F6 | Cloud deploy, backups, monitoring, domain; landing page with the hackathon video | Jan 10–16 |
| Beta | 5–10 stores from the owner's provider/dropshipper groups, concierge onboarding, weekly feedback | from Jan 12 |

## 7. Tests that must exist

- Cross-tenant isolation: every API endpoint and every worker job, run as tenant A, never reads or
  writes tenant B rows (parametrized over all tenant tables); RLS test with a raw SQL query.
- Webhook routing per tenant (Shopify shop domain, WhatsApp phone id).
- Onboarding wizard end to end with fake providers.
- Trial expiry pauses automations; payment reactivates them.
- Migration: TuyoYa data backfilled to tenant 1 with zero row loss.

## Open questions
1. Company name/domain for the product (TuyOS vs a new brand) and legal entity.
2. Payment provider for recurring COP subscriptions.
3. Does Dropi allow third-party SaaS use of its MCP per customer account at scale? (ask Dropi; also
   the partnership angle).
