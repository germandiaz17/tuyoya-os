# Mapa del código

Guía para leer TuyOS sin recorrer todo. Rutas del repositorio: `backend/` (FastAPI, arq, SQLAlchemy) y `frontend/` (Angular). El árbol de abajo se genera con `python scripts/gen_codemap.py --write` y se comprueba con `--check`; no se edita a mano.

## Por dónde empezar

Orden de lectura sugerido, del dato al flujo completo:

1. `backend/app/models.py`: tablas, los estados del pedido (`OrderStatus`) y el historial de eventos.
2. `backend/app/services/orders.py`: único camino para cambiar el estado y añadir eventos.
3. `backend/app/api/webhooks_shopify.py`: por dónde entra un pedido nuevo (firma HMAC, idempotencia).
4. `backend/app/worker.py`: los trabajos en segundo plano y sus horarios.
5. `backend/app/services/validation.py`: reglas puras sobre los datos del pedido.
6. `backend/app/services/risk.py`: reglas que consultan a Dropi antes de pedir la confirmación.
7. `backend/app/services/dropi_mcp.py`: el cliente del MCP de Dropi (consultar antes de crear).
8. `backend/app/services/dropi_status.py`: clasificador de los textos de estado de Dropi.
9. `backend/app/services/shipments.py`: dónde un estado de Dropi se vuelve estado del pedido.
10. `frontend/src/app/pages/orders.ts`: cómo el panel muestra el pedido y su línea de tiempo.
11. `backend/app/services/stock.py`: el termómetro de stock (`take_snapshot` lee a Dropi, `assess` calcula días, nivel y acción, `notify_changes` avisa); lo dispara `stock_snapshot` en `backend/app/worker.py` y lo muestran `backend/app/api/stock.py` y `frontend/src/app/pages/stock.ts`.
12. `backend/app/services/meta_ads.py` y `backend/app/services/metrics.py`: el gasto de Meta (`sync`, cada hora) y las métricas reales (`compute`: ventas de Shopify, resultado de Dropi, gasto por campaña y producto); los muestran `backend/app/api/metrics.py` y `frontend/src/app/pages/metrics.ts`.
13. `scripts/egress-loop.sh`, `scripts/egress.Dockerfile` y el servicio `egress` de `docker-compose.yml`: la salida con IP fija hacia Dropi (túnel SSH que se reconecta solo).

El agente tiene `ver_stock` y `ver_metricas` en `backend/app/agent_mcp.py`; las tablas nuevas son `StockSnapshot` y `AdSpendDaily` en `backend/app/models.py`.

Para el contrato HTTP completo: `docs/openapi.json` (<!-- metric:http_operations -->53<!-- /metric --> operaciones, generado con `scripts/export_openapi.py`) y, con la demo encendida, `/docs`. Para el diseño: `docs/ARCHITECTURE.md`.

## Árbol de archivos

<!-- codemap:start -->

### `backend/app`

| File | Lines | What it is |
| --- | ---: | --- |
| `backend/app/__init__.py` | 0 | (empty package marker) |
| `backend/app/agent_mcp.py` | 700 | TuyOS MCP server: how the TuyoYa AI agents (Claude) work on TuyOS. |
| `backend/app/auth.py` | 54 | Panel authentication: one admin password -> short-lived signed bearer token. |
| `backend/app/cli.py` | 486 | Operator commands. |
| `backend/app/config.py` | 277 | Runtime settings: one `Settings` class read from environment variables and `.env`. |
| `backend/app/db.py` | 28 | Database engine and session factory (SQLAlchemy async). |
| `backend/app/main.py` | 110 | TuyOS FastAPI app: wires the routers, the agents' MCP endpoint and the demo seed. |
| `backend/app/models.py` | 389 | Core data model: orders, events, messages, settings, the board, stock and ad spend. |
| `backend/app/queue.py` | 52 | Job queue (arq on Redis). |
| `backend/app/worker.py` | 1293 | Background worker (arq). |

### `backend/app/api`

| File | Lines | What it is |
| --- | ---: | --- |
| `backend/app/api/__init__.py` | 0 | (empty package marker) |
| `backend/app/api/auth.py` | 46 | Panel login: POST /api/auth/login trades the admin password for a bearer token. |
| `backend/app/api/board.py` | 178 | Board API for the panel (the owner). |
| `backend/app/api/carriers.py` | 148 | Carriers API: ranking by real outcomes, a suggestion for a hypothetical order, manual sync. |
| `backend/app/api/conversations.py` | 332 | Chat inbox: one conversation per customer phone, built from the messages table. |
| `backend/app/api/demo.py` | 583 | Demo mode control API (/api/demo/*). |
| `backend/app/api/integrations.py` | 273 | Integrations panel: what is connected, and the Dropi MCP OAuth login (connect / callback / disconnect / test). |
| `backend/app/api/metrics.py` | 92 | Metrics API: real numbers per product, campaign assignment and a manual Meta sync. |
| `backend/app/api/orders.py` | 501 | Orders API for the panel: list, summary, detail, data fixes, manual actions and notices. |
| `backend/app/api/params.py` | 16 | Shared path/query parameter types for the panel API. |
| `backend/app/api/push.py` | 89 | Web Push API: VAPID public key, browser subscription and a test notification. |
| `backend/app/api/stock.py` | 45 | Stock thermometer API: days of supplier stock left per product, and a manual refresh. |
| `backend/app/api/sweeps.py` | 39 | Shipment sweep API: last result and a manual run. |
| `backend/app/api/system.py` | 37 | System checks for the panel (Shopify connection). |
| `backend/app/api/webhooks_dropi.py` | 51 | Dropi status-change webhook. |
| `backend/app/api/webhooks_shopify.py` | 183 | Shopify order webhook (orders/create, orders/updated). |
| `backend/app/api/webhooks_whatsapp.py` | 98 | WhatsApp webhook: Meta's verification handshake and inbound messages and statuses. |

### `backend/app/services`

| File | Lines | What it is |
| --- | ---: | --- |
| `backend/app/services/__init__.py` | 0 | (empty package marker) |
| `backend/app/services/alerts.py` | 118 | Integration alerts: a visible warning (and one push) when an integration stops working. |
| `backend/app/services/assistant.py` | 685 | Chat assistant (Claude): a tool-using agent that reads customer replies and answers them. |
| `backend/app/services/board.py` | 202 | Shared work board (TuyoYa AI): tasks, comments and products. |
| `backend/app/services/carriers.py` | 785 | Carrier study: score every carrier on real outcomes and use it to choose the carrier of an order. |
| `backend/app/services/conversations.py` | 275 | Customer conversations: order summary helpers and handling of inbound replies. |
| `backend/app/services/demo.py` | 430 | Demo mode orchestration: fictitious store orders, a simulated customer and a simulated Dropi, all driven through the... |
| `backend/app/services/demo_dropi.py` | 912 | Demo mode: a Dropi simulator that sits under the MCP session layer. |
| `backend/app/services/demo_scenarios.py` | 350 | Demo mode: scenarios for the newer features. |
| `backend/app/services/demo_seed.py` | 523 | Demo mode seed: ten orders in ten different states, reached by running the REAL flow (upsert_from_shopify, review, ri... |
| `backend/app/services/demo_whatsapp.py` | 65 | Demo mode: WhatsApp without Meta. |
| `backend/app/services/dispatch.py` | 42 | Build the Dropi order request for a confirmed order. |
| `backend/app/services/dropi.py` | 258 | Dropi access for the rest of TuyOS: the `DropiClient` contract and client selection. |
| `backend/app/services/dropi_errors.py` | 72 | Typed Dropi errors, shared by every Dropi client (MCP and legacy HTTP). |
| `backend/app/services/dropi_http.py` | 277 | Legacy Dropi Integrations API client (sandbox, https://test-api.dropi.co/integrations). |
| `backend/app/services/dropi_mcp.py` | 1092 | Dropi's official MCP server (https://mcp.dropi.co/mcp): the client TuyOS uses in production. |
| `backend/app/services/dropi_status.py` | 121 | One classifier for Dropi's status texts (Dropi has ~200 of them). |
| `backend/app/services/health.py` | 277 | Integration health: one cheap check per integration, and an arq cron that alerts on failures. |
| `backend/app/services/mcp_oauth.py` | 553 | OAuth 2.1 (PKCE S256) client for a remote MCP server: discovery, dynamic client registration, authorization-code exch... |
| `backend/app/services/meta_ads.py` | 278 | Meta Marketing API client and sync: ad spend and delivery per campaign and day. |
| `backend/app/services/metrics.py` | 655 | Metrics: real numbers per product and in total, from Shopify, Dropi and Meta. |
| `backend/app/services/notices.py` | 91 | Send a customer notice template (novedad, dirección, guía, reparto...) for one order. |
| `backend/app/services/novelty.py` | 154 | Delivery incidents (novedades): what the customer answered and the exact next action. |
| `backend/app/services/order_actions.py` | 168 | Order actions shared by the panel API and the agent MCP tools (retry in Dropi, resend). |
| `backend/app/services/orders.py` | 156 | Order persistence helpers: event log, status changes, Shopify upsert and manual edits. |
| `backend/app/services/pending.py` | 270 | What needs the owner's attention, in one cheap pass (for the proactive agent Duet). |
| `backend/app/services/push.py` | 139 | Phone notifications (Web Push). |
| `backend/app/services/reply_fallback.py` | 140 | Deterministic reading of a customer's reply when the AI assistant is down (pure, no I/O). |
| `backend/app/services/requeue.py` | 48 | Safety net for orders that were stored but never queued. |
| `backend/app/services/review.py` | 63 | Run the validation rules on an order and move it to validated / needs_info / exception. |
| `backend/app/services/risk.py` | 566 | Rules that need Dropi data, checked before asking the customer to confirm. |
| `backend/app/services/schedule.py` | 20 | Optional quiet hours for automatic customer messages (Bogotá time). |
| `backend/app/services/shipments.py` | 199 | Shipment tracking: the single place where a Dropi status becomes an order state. |
| `backend/app/services/shopify.py` | 90 | Shopify webhook helpers: signature check and payload parsing. |
| `backend/app/services/shopify_admin.py` | 88 | Shopify Admin API client (GraphQL). |
| `backend/app/services/stock.py` | 386 | Stock thermometer: how many days of operation the supplier's Dropi stock still covers. |
| `backend/app/services/sweep.py` | 380 | Shipment sync and sweep. |
| `backend/app/services/templates.py` | 237 | WhatsApp message templates: one catalog that serves every product. |
| `backend/app/services/traffic.py` | 76 | Traffic light of an order: green, yellow or red. |
| `backend/app/services/validation.py` | 225 | Order validation rules (pure functions, no I/O). |
| `backend/app/services/whatsapp.py` | 156 | WhatsApp Cloud API: sending, webhook signature check and payload parsing. |

### `frontend/src/app`

| File | Lines | What it is |
| --- | ---: | --- |
| `frontend/src/app/api.ts` | 299 | HTTP layer of the panel: one typed method per backend route, the bearer-token interceptor and the TypeScript shapes o... |
| `frontend/src/app/app.config.ts` | 15 | Angular application config: router, HTTP client and the auth interceptor from api.ts. |
| `frontend/src/app/app.routes.ts` | 27 | Routes of the panel. |
| `frontend/src/app/app.ts` | 129 | App shell: side nav on desktop, tab bar on phones, router outlet and two banners. |
| `frontend/src/app/icon.ts` | 49 | Inline SVG icon set (`<app-icon name="...">`); no icon font or external requests. |
| `frontend/src/app/logo.ts` | 19 | TuyOS logo as an inline SVG component. |
| `frontend/src/app/notifications.ts` | 51 | Web Push in the browser: registers /sw.js, asks permission, subscribes with the backend's VAPID key (GET /api/push/ke... |
| `frontend/src/app/onboarding.ts` | 98 | "Primeros pasos" checklist on the Hoy page: one row per integration (Dropi, WhatsApp, Shopify, Claude) from GET /api/... |
| `frontend/src/app/palette.ts` | 248 | Command palette (Ctrl/Cmd+K or "/"): search orders, chats and pages from one box. |
| `frontend/src/app/theme.ts` | 39 | Light/dark theme service. |
| `frontend/src/app/tool-trace.ts` | 124 | Timeline of the Dropi MCP / TuyOS tool calls of an order: renders its `tool_call` events and, with `full`, also the `... |
| `frontend/src/app/traffic.ts` | 94 | Profitability traffic light ("semáforo"): shared indicator and filter used by every order list. |
| `frontend/src/app/ui.ts` | 227 | Presentation helpers shared by the pages: status labels and tones, groups for the Hoy page, money/phone/date formatti... |

### `frontend/src/app/pages`

| File | Lines | What it is |
| --- | ---: | --- |
| `frontend/src/app/pages/board.ts` | 390 | Task board ("Tablero"): the work of the agents in columns (to approve, to do, doing, done). |
| `frontend/src/app/pages/carriers.ts` | 250 | Transportadoras page: which carrier delivers best for this store. |
| `frontend/src/app/pages/demo.ts` | 486 | Demo panel (route /demo, only linked in DEMO_MODE): the guided 8-step script of the order lifecycle, each step callin... |
| `frontend/src/app/pages/inbox.ts` | 532 | Chat inbox ("Chats"): conversations from /api/conversations, one thread per phone, refreshed every 8 s. |
| `frontend/src/app/pages/integrations.ts` | 246 | Integrations page: status of Dropi, WhatsApp, Shopify and Claude from /api/integrations. |
| `frontend/src/app/pages/login.ts` | 44 | Login page: posts the admin password to /api/auth/login and stores the bearer token. |
| `frontend/src/app/pages/metrics.ts` | 534 | Métricas page: the command center. |
| `frontend/src/app/pages/orders.ts` | 690 | Orders page ("Pedidos"): filterable list, order detail with its event timeline and the owner's actions (confirm, canc... |
| `frontend/src/app/pages/stock.ts` | 197 | Stock page ("termómetro"): per product, how many days of operation are left with the supplier's stock in Dropi, a lev... |
| `frontend/src/app/pages/summary.ts` | 411 | "Hoy" page: order counts by group, the attention queue (what needs a human decision) and the result of the last shipm... |

### `frontend/public`

| File | Lines | What it is |
| --- | ---: | --- |
| `frontend/public/sw.js` | 30 | Service worker: only Web Push. |

<!-- codemap:end -->
