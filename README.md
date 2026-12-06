# TuyOS

Centro de operaciones para tiendas de dropshipping contraentrega en Colombia: recibe el pedido de Shopify, lo valida, pide la confirmación al cliente por WhatsApp, lo crea (o lo encuentra) en Dropi mediante el **MCP de Dropi** y sigue el envío hasta la entrega.

## TL;DR (English)

- **What it is:** TuyOS automates the cash-on-delivery flow of a Colombian dropshipping store: Shopify order, validation rules, WhatsApp confirmation, Dropi order, shipment tracking and customer notices, with an Angular PWA panel for the owner.
- **Try it in two commands** (no credentials needed; WhatsApp, Shopify and Dropi writes are simulated):
  `cp .env.demo.example .env` then `docker compose -f docker-compose.yml -f docker-compose.demo.yml up -d --build`. Open http://localhost:8081, password `demo`, menu "Demo".
- **Dropi MCP tools used:** `list_orders`, `get_order`, `create_order`, `quote_shipping`, `search_cities`, `list_departments`, `list_carriers`, `get_customer_fingerprint_profile` (see [section 3](#3-herramientas-del-mcp-de-dropi-que-usa-tuyos)). `list_statuses` was used offline to build the status classifier.
- **What is still missing from the MCP:** confirming an order, solving novelties, opening support cases, structured novelty data and descriptive errors. See [section 10](#10-herramientas-que-le-faltan-al-mcp-de-dropi).
- The code and identifiers are in English; the panel and the customer messages are in Spanish (Colombia).

---

## 1. Qué es TuyOS y qué problema resuelve

En el comercio contraentrega de Colombia el cliente paga al recibir, y por eso una parte de los pedidos se devuelve: dirección incompleta, comprador que no contesta, ciudades con flete muy alto. Cada devolución cuesta el flete de ida (y a veces el de vuelta).

El flujo habitual es: **Shopify → WhatsApp → Dropi**. La tienda recibe el pedido en Shopify, alguien le escribe al cliente por WhatsApp para confirmarlo y luego el pedido se crea en Dropi, que lo despacha con la transportadora. Hoy la app de Dropi para Shopify ya sube el pedido a Dropi en estado `PENDIENTE CONFIRMACION`, así que TuyOS **nunca crea un pedido sin buscar antes si ya existe**.

TuyOS automatiza ese camino y protege el margen:

- Valida el pedido con reglas (zona bloqueada, ciudad, datos completos) y revisa el riesgo con datos de Dropi (flete y huella del comprador) **antes** de escribirle al cliente.
- Pide la confirmación por WhatsApp (plantillas aprobadas de Meta) y atiende las respuestas con un asistente (Claude) que completa datos faltantes, cotiza y consulta el estado del envío.
- Crea el pedido en Dropi con el MCP, sin duplicados, y sigue el estado cada 15 minutos hasta la entrega o la devolución, avisando al cliente en los hitos (despachado, reparto, novedad, oficina).
- Deja una **traza de cada llamada a una herramienta MCP** en el historial del pedido, visible en el panel.
- Expone un servidor MCP propio para que agentes de IA consulten y operen TuyOS.

## 2. Arquitectura

```mermaid
flowchart LR
    SH["Shopify"] -->|"webhook firmado (HMAC)"| API["API FastAPI"]
    WA["WhatsApp Cloud API"] -->|"webhook firmado"| API
    API --> PG[("Postgres")]
    API -->|"encola trabajos"| RD[("Redis")]
    RD --> WK["Worker arq"]
    WK --> PG
    WK -->|"plantillas y mensajes"| WA
    WK -->|"streamable HTTP + OAuth"| DM["MCP de Dropi"]
    WK -->|"herramientas"| CL["Claude (asistente)"]
    CL -->|"buscar_ciudad, cotizar_envio, estado_envio"| DM
    AG["Agentes de IA (Claude)"] -->|"/agent/token/mcp"| API
    API -->|"/api"| WEB["Panel Angular PWA"]
    WEB -.->|"Web Push"| OWN["Dueño de la tienda"]
    API -.->|"Web Push"| OWN
```

Detalle de componentes, ciclo de estados y manejo de errores en [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## 3. Herramientas del MCP de Dropi que usa TuyOS

Servidor: `https://mcp.dropi.co/mcp` (streamable HTTP, OAuth). Las rutas son del directorio `backend/`.

| Herramienta | Dónde (archivo:función) | Para qué |
|---|---|---|
| `list_orders` | `app/services/dropi_mcp.py:McpDropi.find_orders` y `_carrier_from_list`; lo llama `app/worker.py:dispatch_confirmed` | Anti-duplicados: busca los pedidos recientes del cliente en Dropi antes de crear nada (Shopify puede haberlo subido ya). También recupera la transportadora de un pedido. |
| `get_order` | `dropi_mcp.py:McpDropi.get_orders`; `app/services/sweep.py:sync_shipments` (cada 15 min), `worker.py:_recheck_pending`, asistente `estado_envio` | Estado, guía y transportadora del pedido en Dropi; alimenta el ciclo de estados y los avisos. |
| `create_order` | `dropi_mcp.py:McpDropi.create_order`; `worker.py:dispatch_confirmed` | Crea el pedido contraentrega cuando el cliente confirmó y no existe en Dropi. |
| `quote_shipping` | `dropi_mcp.py:McpDropi.quote_shipping`; `app/services/risk.py:assess` (R4); asistente `cotizar_envio` | Flete por transportadora: decide la pérdida si se devuelve (R4) y qué transportadora usar. |
| `search_cities` | `dropi_mcp.py:McpDropi._resolve_city`; asistente `buscar_ciudad` | Resuelve la ciudad al id y código DANE de Dropi. |
| `list_departments` | `dropi_mcp.py:McpDropi._resolve_city`; asistente (`_pick_city`) | Desambigua la ciudad por departamento. |
| `list_carriers` | `dropi_mcp.py:McpDropi._carrier_ids` | Mapea el nombre de la transportadora a su id para cotizar y crear. |
| `get_customer_fingerprint_profile` | `dropi_mcp.py:McpDropi.fingerprint`; `risk.py:assess` (R3) | Probabilidad de devolución del comprador por su teléfono. |
| `list_statuses` | Fuera de línea: generó `backend/tests/fixtures/dropi_statuses.txt` (207 estados) | Base de la tabla `classify` de `app/services/dropi_status.py`. |
| `list_products`, `list_categories` | Solo el simulador del modo demo (`app/services/demo_dropi.py`) | En producción el mapeo de productos está en `DROPI_PRODUCT_MAP`. |

Todas las llamadas dejan un evento `tool_call` en el pedido (herramienta, argumentos sin datos largos, resumen en español, `ok`, milisegundos). La salida del MCP llega como texto TOON y se interpreta con `parse_toon`.

## 4. Pruébalo en 2 comandos

No necesitas cuenta de Shopify, WhatsApp ni Dropi: en modo demo WhatsApp, Shopify y las escrituras en Dropi son simuladas, y nada sale de tu máquina.

```bash
cp .env.demo.example .env
docker compose -f docker-compose.yml -f docker-compose.demo.yml up -d --build
```

- Panel: http://localhost:8081 (contraseña `demo`), menú **Demo**. API en 127.0.0.1:8001.
- Requiere Docker Compose **>= 2.24.4** (usa la etiqueta `!override`).
- Hazlo en un **clon aparte**. En una máquina con una instalación real, no pises el `.env` real: guarda éste como `.env.demo` y usa `docker compose --env-file .env.demo -f docker-compose.yml -f docker-compose.demo.yml up -d --build`.
- **Modo híbrido:** si pones `DROPI_MCP_TOKEN` (o conectas Dropi en Integraciones) TuyOS lee ciudades, transportadoras y fletes reales del MCP; los pedidos de la demo siguen simulados y `create_order` nunca llega a la cuenta real.
- `ANTHROPIC_API_KEY` es opcional: con ella el asistente (Claude) lee las respuestas libres del cliente.

### Guion de la demo (8 pasos)

El menú **Demo** lleva un paso a paso; cada botón ejecuta el código real de TuyOS contra el simulador:

1. **Llega un pedido de la tienda**: se valida, se revisa el riesgo (`quote_shipping`, `search_cities`, `get_customer_fingerprint_profile`) y se pide confirmación por WhatsApp.
2. **El cliente confirma por WhatsApp**: responde «Sí, confirmo» en el chat simulado.
3. **TuyOS lo crea en Dropi (MCP)**: `list_orders` (¿ya existe?) y luego `create_order`.
4. **Dropi genera la guía**: `GUIA GENERADA`, el pedido pasa a despachado y se avisa al cliente.
5. **En tránsito**: la transportadora recoge el paquete.
6. **Novedad en la entrega**: la transportadora reporta «Dirección no encontrada» y TuyOS avisa al cliente.
7. **El cliente responde**: dice que mañana está en casa; TuyOS sugiere reofrecer.
8. **Entregado**: Dropi marca el pedido como entregado.

Además hay escenarios para crear pedidos: **Cliente riesgoso (R3)** (la huella del comprador supera el límite y TuyOS lo retiene para revisión en vez de escribirle), datos faltantes (sin barrio) y pedido que Shopify ya subió a Dropi. Guion de grabación en [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md).

## 5. Instalación real

1. `cp .env.example .env` y llena los valores (nunca los pegues en chats ni los subas al repositorio).
2. `docker compose up -d --build` levanta Postgres, Redis, la API (aplica las migraciones al arrancar), el worker y el panel (http://localhost:8080).
3. Para recibir webhooks hace falta una URL https pública: `docker compose --profile tunnel up -d` abre un túnel ngrok con `NGROK_DOMAIN`.
4. **Conectar Dropi:** en el panel, **Integraciones → Dropi → Conectar** (login OAuth). Los tokens se guardan en la base de datos, no en el `.env`. El callback es `{PUBLIC_BASE_URL}/api/integrations/dropi/callback` (sin `PUBLIC_BASE_URL`, se usa `https://$NGROK_DOMAIN`).
5. Registra los webhooks: Shopify → `/webhooks/shopify`; WhatsApp → `/webhooks/whatsapp` (`python -m app.cli wa-register`).

Variables principales (la lista completa, con su explicación, está en [.env.example](.env.example); todo campo de `backend/app/config.py` se puede definir ahí):

| Variable | Para qué | Obligatoria |
|---|---|---|
| `POSTGRES_PASSWORD` | Contraseña de la base de datos (Compose) | Sí |
| `ADMIN_PASSWORD`, `SECRET_KEY` | Acceso al panel y firma de sesiones; sin ambas el panel queda bloqueado | Sí |
| `SHOPIFY_WEBHOOK_SECRET` | Verifica la firma HMAC de los webhooks de pedidos | Sí |
| `SHOPIFY_SHOP_DOMAIN`, `SHOPIFY_CLIENT_ID`, `SHOPIFY_CLIENT_SECRET` | Admin API de Shopify (subir pedidos, ediciones) | Sí |
| `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_WABA_ID`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN` | WhatsApp Cloud API: envío, firma y verificación del webhook | Sí |
| `PUBLIC_BASE_URL` o `NGROK_DOMAIN` (+ `NGROK_AUTHTOKEN`) | URL pública para webhooks y callback OAuth de Dropi | Sí |
| `DROPI_PRODUCT_MAP` | Palabra del título del producto en Shopify → id de producto en Dropi | Sí, con tus productos |
| `DROPI_SENDER_DANE`, `DROPI_ORIGIN_DANES` | Ciudad de origen (cod_dane) para cotizar el flete | Recomendada |
| `DROPI_MCP_URL`, `DROPI_MCP_TOKEN` | URL del MCP y token estático opcional si no usas OAuth | No |
| `ANTHROPIC_API_KEY`, `ASSISTANT_MODEL` | Asistente de chat con Claude; vacío = apagado | No |
| `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` | Notificaciones Web Push (`python -m app.cli vapid-keys`) | No |
| `AGENT_TOKEN` | Activa el servidor MCP de TuyOS para agentes en `/agent/<token>/mcp` | No |
| `BLOCKED_ZONES`, `REQUIRE_NEIGHBORHOOD`, `MAX_RETURN_LOSS`, `RETURN_LOSS_FACTOR`, `MAX_RETURN_PROBABILITY` | Umbrales de las reglas R1, R5, R4 y R3 | No (hay valores por defecto) |
| `TEST_ORDER_TAGS` | Etiquetas de pedidos de prueba (R12) | No |
| `SYNC_AUTO_NOTICES` | Avisos automáticos al cliente desde la sincronización de 15 min | No |
| `DROPI_INTEGRATION_KEY`, `DROPI_WHITE_BRAND_ID`, `DROPI_PROXY`, `EGRESS_HOST`, `EGRESS_KEY` | Cliente heredado de la API de Integraciones (sandbox) | No |

## 6. Reglas de negocio

Se evalúan antes de escribirle al cliente. Una regla que bloquea manda el pedido a revisión humana (estado `exception`); TuyOS no cancela nada por su cuenta.

| Regla | Qué hace | Dónde |
|---|---|---|
| **R1** | Zonas bloqueadas por flete alto (`BLOCKED_ZONES`, por defecto Amazonas, San Andrés y Providencia). | `app/services/validation.py` |
| **R2** | Ciudad válida; si no, se le pide al cliente. | `validation.py` |
| **R5** | Datos completos: apellido, teléfono, dirección y barrio en zona urbana (`REQUIRE_NEIGHBORHOOD`). Lo que falta se pide por WhatsApp. | `validation.py` |
| **R3** | Bloquea si la probabilidad de devolución del comprador (huella de Dropi) llega a `MAX_RETURN_PROBABILITY`. Sin historial no bloquea. | `app/services/risk.py` |
| **R4** | Bloquea si la pérdida en caso de devolución (flete más barato × `RETURN_LOSS_FACTOR`) supera `MAX_RETURN_LOSS`, o si ninguna transportadora cubre el destino. | `risk.py` |
| **R12** | Los pedidos con etiquetas de prueba (`TEST_ORDER_TAGS`) nunca llegan a Dropi. | `app/services/orders.py` |

Un **error del MCP al cotizar no es "sin cobertura"**: R4 no bloquea y deja una advertencia (`risk_warning`) en el historial del pedido; R3 sigue activa. Solo "ninguna transportadora cubre el destino" bloquea.

Las reglas R6 a R11 son reglas operativas del documento de requisitos y no se automatizan en este repositorio.

## 7. Estructura de carpetas

```
.
├── backend/                  API FastAPI + worker arq (Python 3.12)
│   ├── app/
│   │   ├── api/              rutas: pedidos, conversaciones, integraciones, webhooks, demo
│   │   ├── services/         reglas, riesgo, cliente Dropi (MCP), asistente, avisos, demo
│   │   ├── agent_mcp.py      servidor MCP de TuyOS para agentes
│   │   ├── worker.py         trabajos y crons (arq)
│   │   ├── models.py         modelos SQLAlchemy y estados del pedido
│   │   └── cli.py            comandos (vapid-keys, wa-register, sync-dropi, demo-seed...)
│   ├── alembic/              migraciones
│   └── tests/                pruebas (sin red ni secretos)
├── frontend/                 panel Angular (PWA)
├── docs/                     ARCHITECTURE.md y DEMO_SCRIPT.md
├── docker-compose.yml        Postgres, Redis, API, worker, panel (+ perfiles tunnel y egress)
├── docker-compose.demo.yml   capa del modo demo
├── .env.example              configuración real
└── .env.demo.example         configuración de la demo (sin secretos)
```

## 8. Pruebas y lint

```bash
cd backend && python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]" && pytest -q && ruff check app tests
cd frontend && npm ci && npx ng build
```

Las pruebas del backend corren sin red ni secretos (base SQLite en memoria y un conector MCP falso).

## 9. Errores de Dropi y caída de la sesión

- **Errores visibles:** cuando Dropi rechaza una llamada, el detalle completo (mensaje, código y datos, sin teléfonos ni tokens) queda en el historial del pedido y en el panel («Ver error de Dropi»), en lugar de un genérico «core rejected the request».
- **Reintentos acotados:** solo los fallos transitorios (red, tiempo agotado, 5xx) se reintentan, máximo 3 intentos con espera creciente, y antes de cada intento se vuelve a buscar el pedido en Dropi por si el anterior sí se creó. Un rechazo de Dropi **no** se reintenta: el pedido pasa a revisión.
- **Sesión caída:** si Dropi rechaza la sesión (OAuth vencido), TuyOS no la trata como «sin pedidos»: muestra un banner rojo «Reconectar» en el panel y envía una notificación push (como máximo una cada 6 h), y los pedidos confirmados esperan sin gastar intentos.

## 10. Herramientas que le faltan al MCP de Dropi

Lo que TuyOS haría hoy con el MCP si existiera, y cómo lo resuelve mientras tanto:

| Herramienta propuesta | Firma sugerida | Por qué | Cómo lo resuelve TuyOS hoy |
|---|---|---|---|
| `confirm_order` | `confirm_order(order_id)`: `PENDIENTE CONFIRMACION` → `PENDIENTE` | Shopify sube el pedido sin confirmar; confirmarlo es el último paso manual del flujo. | El pedido queda en el estado «Confirmar en Dropi» y el dueño lo confirma en Dropi. |
| `solve_novelty` | `solve_novelty(order_id, solution: "SI" \| "NO", notes)` | Cuando el cliente acepta reofrecer, resolver la novedad requiere entrar a Dropi. | `novelty_action` prepara la acción exacta (reofrecer, devolver...) y el dueño la ejecuta en Dropi. |
| `create_case` / `list_cases` | `create_case(order_id, type, text)` | Los casos CAS (soporte de Dropi) no se pueden abrir ni consultar. | Botón «Copiar texto para CAS» con el texto ya redactado. |
| `get_order` con novedad e historial | Añadir `novelty{type, text, date, carrier_note}` e `history[]` | Hoy la novedad llega solo como estado; falta el motivo y la línea de tiempo. | Se infiere del estado `NOVEDAD` y se guarda el detalle que dicta el dueño o un agente. |
| `create_order` con errores descriptivos | Errores `{code, field, message}` en lugar de «core rejected the request» | Un rechazo genérico no dice qué campo corregir (ciudad, producto, dirección). | TuyOS muestra el detalle disponible y normaliza ciudad y departamento con `search_cities` antes de crear. |
| `get_wallet_balance` | `get_wallet_balance()` | Avisar cuando el saldo no alcanza para los fletes. | `McpDropi.wallet_balance` devuelve `None`: el aviso de saldo no está disponible con el MCP. |
| Webhooks o suscripción a cambios de estado | `subscribe_status_changes(url)` | Evitar sondear Dropi. | Sondeo cada 15 minutos (`get_order` por pedido abierto). |

## 11. Licencia y créditos

Licencia [MIT](LICENSE), Copyright (c) 2026 Germán Díaz. Construido para el hackatón de Dropi sobre el MCP de Dropi, WhatsApp Cloud API, Shopify y Claude (Anthropic).
