# TuyOS

![License MIT](https://img.shields.io/badge/license-MIT-blue)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![FastAPI](https://img.shields.io/badge/backend-FastAPI-009688)
![Angular](https://img.shields.io/badge/frontend-Angular-dd0031)
![Tests](https://img.shields.io/badge/tests-1091%20passing-brightgreen)

Centro de operaciones para tiendas de dropshipping contraentrega en Colombia: recibe el pedido de Shopify, lo valida, pide la confirmación al cliente por WhatsApp, lo crea (o lo encuentra) en Dropi mediante el **MCP de Dropi** y sigue el envío hasta la entrega.

Repositorio: https://github.com/germandiaz17/tuyoya-os

## TL;DR (English)

- **What it is:** TuyOS automates the cash-on-delivery flow of a Colombian dropshipping store: Shopify order, validation rules, WhatsApp confirmation, Dropi order, shipment tracking and customer notices, with an Angular PWA panel for the owner.
- **Try it in two commands** (no credentials needed; WhatsApp, Shopify and Dropi writes are simulated):
  `cp .env.demo.example .env` then `docker compose -f docker-compose.yml -f docker-compose.demo.yml up -d --build`. Open http://localhost:8081, password `demo`, menu "Demo".
- **Dropi MCP tools:** <!-- metric:dropi_tools_production -->9<!-- /metric --> tools in the production flow (`list_orders`, `get_order`, `create_order`, `quote_shipping`, `search_cities`, `list_departments`, `list_carriers`, `get_customer_fingerprint_profile`, `list_products`); `list_statuses` offline; `list_categories` only in the simulator. `list_products` with `get_stock` feeds the stock thermometer and the catalog cost lookup. See [section 3](#3-herramientas-del-mcp-de-dropi-que-usa-tuyos).
- **Stock thermometer:** every 3 h it reads the supplier's stock through `list_products` and shows days of coverage per product (and per variation), the run-out date, a level (Sano, Atento, Riesgo, Crítico, Agotado) and a push alert when it gets worse. Stock in dropshipping belongs to the supplier and is shared with every seller, so "% of initial stock" would mislead. See [section 6](#6-reglas-de-negocio).
- **Métricas (command center):** joins Shopify sales, Dropi outcomes (delivered, returned, in transit) and Meta Marketing API spend (hourly, read-only `ads_read` token) into real profit, effective CPA and a scale / keep / review verdict per product, next to Meta's own numbers. See [section 6](#6-reglas-de-negocio).
- **Robust egress:** the SOCKS proxy that gives Dropi calls a fixed IP (through a VPS) reconnects forever with backoff, after a real incident where it crash-looped after a reboot without network. See [section 9](#9-errores-de-dropi-y-caída-de-la-sesión).
- **Tests:** <!-- metric:tests_collected -->1091<!-- /metric --> backend cases (<!-- metric:classifier_cases -->188<!-- /metric --> of them walk every real Dropi status text), no network or secrets needed. <!-- metric:frontend_spec_files -->0<!-- /metric --> frontend tests. The PWA is installable with Web Push but has no offline cache.
- **What is still missing from the MCP:** confirming an order, solving novelties, opening support cases, structured novelty data, descriptive errors, a wallet/movements tool (real freight charged per order) and a stock-history tool. See [section 10](#10-herramientas-que-le-faltan-al-mcp-de-dropi).
- The code and identifiers are in English; the panel and the customer messages are in Spanish (Colombia).

**Para evaluar el proyecto:** empieza por [EVALUATION.md](EVALUATION.md). Cada afirmación tiene su evidencia en el código, un test y un comando para comprobarla (`make verify` revisa que los documentos no digan nada que el repositorio no pueda probar).

---

## Resumen ejecutivo

- **Qué es:** un centro de operaciones para tiendas de dropshipping contraentrega en Colombia. Recibe el pedido de Shopify, lo valida, pide la confirmación por WhatsApp, lo crea (o encuentra) en Dropi y sigue el envío hasta la entrega.
- **Uso del MCP de Dropi:** <!-- metric:dropi_tools_production -->9<!-- /metric --> herramientas en el flujo de producción, con OAuth 2.1 (PKCE) y una traza `tool_call` en el historial del pedido para el despacho, la lectura de estados y el asistente.
- **Semáforo de rentabilidad:** cada pedido se evalúa (perfil del comprador, flete de la transportadora elegida, costo del producto) y queda verde (pasa solo), amarillo (necesita al asistente o una persona) o rojo (no conviene despachar). Se ve en cada pedido y se filtra en todas las tablas; todos los pedidos reciben mensaje igual.
- **Protege el margen:** revisa el riesgo de devolución (R3, R4 y R6, con datos de Dropi) para decidir si se despacha, sin dejar de escribirle al cliente, y busca el pedido en Dropi antes de crearlo, porque la app de Shopify puede haberlo subido ya.
- **Termómetro de stock:** cuántos días de operación quedan con el stock del proveedor en Dropi, por producto y por variación, con fecha de agotamiento y aviso al celular cuando empeora, para pausar la campaña a tiempo.
- **Métricas:** ventas (Shopify), resultado (Dropi) y gasto (Meta) en un solo lugar: ganancia real y proyectada, CPA efectivo y un veredicto por producto (escalar, mantener, revisar).
- **Verificable:** <!-- metric:tests_collected -->1091<!-- /metric --> casos de prueba del backend sin red ni secretos, una demo completa en dos comandos y documentos cuyas rutas, símbolos y números se comprueban con un script.
- **Límites declarados:** sin tests de frontend, PWA sin caché offline, confirmar en Dropi y resolver novedades siguen siendo pasos manuales (el MCP no tiene esas herramientas), y el flete de las métricas es la cotización, no el cobro de la wallet de Dropi (el MCP no tiene herramienta de wallet). Detalle en [EVALUATION.md](EVALUATION.md#7-limitaciones).

## Por qué es técnicamente difícil

- **La salida del MCP es TOON, no JSON.** Las herramientas devuelven texto `clave: valor` con tablas `nombre[N]{col,col}:`; hay un parser propio que prefiere `structuredContent` cuando existe y que lee tablas, objetos anidados y listas de objetos (`- clave: valor`, como las de `list_products` con variaciones): `backend/app/services/dropi_mcp.py:parse_toon` (`tests/test_dropi_mcp.py::test_parse_edge_cases`, `tests/test_stock.py::test_take_snapshot_reads_the_mcp_list_products_with_get_stock`). Con las listas de objetos también funciona la consulta del costo de producto en el catálogo.
- **Dropi tiene <!-- metric:classifier_cases -->188<!-- /metric --> textos de estado y TuyOS <!-- metric:order_statuses -->16<!-- /metric -->.** Un solo clasificador los traduce y un solo punto de entrada aplica el cambio: `backend/app/services/dropi_status.py:classify`, `backend/app/services/shipments.py:apply_shipment` (`tests/test_dropi_status.py::test_every_dropi_status_is_classified_or_informational`).
- **La app de Shopify sube el pedido a Dropi sola.** Crear a ciegas duplicaría, así que se busca antes y se vincula: `backend/app/worker.py:dispatch_confirmed` (`tests/test_dispatch_mcp.py::test_links_pending_dropi_order_instead_of_creating`).
- **Un error del servidor no es un fallo de red.** Un error JSON-RPC no se reintenta; un timeout sí, con espera creciente: `backend/app/services/dropi_mcp.py:DropiMcpError` y su campo `kind` (`tests/test_mcp_errors.py::test_jsonrpc_error_is_rejected_with_detail_and_not_retried`).
- **OAuth 2.1 con PKCE y registro dinámico de cliente** contra el MCP de Dropi, con tokens guardados en la base y refresco automático: `backend/app/services/mcp_oauth.py:McpOAuth` (`tests/test_integrations.py::test_discovery_registration_and_authorize_url`).
- **Dos procesos (API y worker) comparten estado a través de la base y la cola.** Los trabajos se encolan con `job_id` (`backend/app/queue.py:ArqQueue`) y el estado del simulador de Dropi vive en la tabla `settings` (`tests/test_demo_dropi.py::test_db_store_persists_between_instances`).
- **El stock del proveedor es compartido.** Un porcentaje del stock inicial engaña: lo que importa es cuántos días aguanta a la velocidad real del mercado, que se mide por la caída del stock ignorando las reposiciones: `backend/app/services/stock.py:drawdown_per_day`, `backend/app/services/stock.py:assess` (`tests/test_stock.py::test_drawdown_ignores_restocks`, `tests/test_stock.py::test_market_speed_and_days_left`).
- **La ganancia real mezcla tres fuentes con relojes distintos.** Los pedidos se agrupan por su fecha de creación (Bogotá) y el gasto por su fecha en Meta; un pedido con varios productos se divide por línea para no mezclarlos: `backend/app/services/metrics.py:compute`, `backend/app/services/metrics.py:split_order` (`tests/test_metrics.py::test_cohort_by_bogota_date_at_the_day_boundary`, `tests/test_metrics.py::test_split_mixed_order_by_line_never_mixes_products`).
- **La salida con IP fija no puede caerse en silencio.** El proxy hacia Dropi (túnel SSH a un VPS) se reconecta solo con espera creciente y tiene healthcheck: `scripts/egress-loop.sh`, `docker-compose.yml` (sin test automatizado; nació de un incidente real, ver [sección 9](#9-errores-de-dropi-y-caída-de-la-sesión)).
- **El simulador está en la capa de sesión MCP**, no en las reglas: el código de producción corre igual en la demo: `backend/app/services/demo_dropi.py:DemoMcpSession` (`tests/test_demo_dropi.py::test_every_tool_answers_in_toon_that_parses`).

---

## 1. Qué es TuyOS y qué problema resuelve

En el comercio contraentrega de Colombia el cliente paga al recibir, y por eso una parte de los pedidos se devuelve: dirección incompleta, comprador que no contesta, ciudades con flete muy alto. Cada devolución cuesta el flete de ida (y a veces el de vuelta).

El flujo habitual es: **Shopify → WhatsApp → Dropi**. La tienda recibe el pedido en Shopify, alguien le escribe al cliente por WhatsApp para confirmarlo y luego el pedido se crea en Dropi, que lo despacha con la transportadora. Hoy la app de Dropi para Shopify ya sube el pedido a Dropi en estado `PENDIENTE CONFIRMACION`, así que TuyOS **nunca crea un pedido sin buscar antes si ya existe**.

TuyOS automatiza ese camino y protege el margen:

- Valida el pedido con reglas (zona bloqueada, ciudad, datos completos) y revisa el riesgo con datos de Dropi (flete y huella del comprador) **antes** de escribirle al cliente.
- Pide la confirmación por WhatsApp (plantillas aprobadas de Meta) y atiende las respuestas con un asistente (Claude) que completa datos faltantes, cotiza y consulta el estado del envío.
- Crea el pedido en Dropi con el MCP, sin duplicados, y sigue el estado cada 15 minutos hasta la entrega o la devolución, avisando al cliente en los hitos (despachado, reparto, novedad, oficina).
- Deja en el historial del pedido una **traza de las llamadas al MCP** del despacho, de la lectura de estados y del asistente (`tool_call`), visible en el panel.
- **No deja nada quieto:** si un cliente no responde una novedad o no recoge en oficina, reenvía la plantilla a las 24 h y avisa al dueño a las 48 h; si Dropi rechaza un pedido sin motivo, reintenta solo y deja el botón **Reintentar en Dropi**.
- **Se vigila a sí mismo:** el estado de Dropi, WhatsApp, Claude, Shopify, Meta Ads y el respaldo diario de la base se ve en verde, amarillo o rojo, con alerta al celular cuando algo cae (por ejemplo, la API de Claude sin crédito o el gasto de Meta sin sincronizar).
- **Mide el stock del proveedor (página Stock):** en dropshipping el stock es del proveedor y lo comparten todos los vendedores, así que un porcentaje del stock inicial no dice nada. Cada 3 horas TuyOS lee el stock en Dropi (`list_products` con `get_stock`), lo guarda y calcula los **días de cobertura**: (stock − unidades de tus pedidos que aún no están en Dropi) ÷ la mayor entre lo que baja el stock del proveedor por día (sin contar reposiciones) y lo que vendes tú por día. Cada producto, y cada variación de los productos con tallas o colores, queda en Sano, Atento, Riesgo, Crítico o Agotado, con la fecha estimada de agotamiento (hora de Bogotá) y la acción sugerida; si empeora a riesgo o peor, o si se recupera, llega un aviso al teléfono para pausar la campaña de Meta a tiempo. También hay una tarjeta en **Hoy**.
- **Muestra el negocio real (página Métricas):** cruza las ventas de Shopify, el resultado de Dropi (entregados, devoluciones, en camino) y el gasto de Meta (API de Marketing, cada hora, token de solo lectura) para decir, por producto y en total, cuánto se ganó de verdad, cuánto cuesta cada pedido entregado y si conviene escalar, mantener o revisar la campaña. Junto a eso están las métricas propias de Meta (CPM, CTR, CPC, frecuencia, CPA y ROAS de Meta) para compararlas con las reales. Tarjeta en **Hoy**.
- **Estudia las transportadoras (página Transportadoras):** cada día (04:10, hora de Bogotá) TuyOS lee de Dropi el historial de pedidos (`list_orders`, ventanas de 90 días) y lo guarda en `carrier_outcomes`. Con eso calcula, por transportadora, entregas, devoluciones, novedades, recuperación de novedades, oficina, días y flete, y una **probabilidad de entrega suavizada** (pocos envíos pesan poco: 2 de 2 no le gana a 80 de 100) por ciudad, departamento y país. Al elegir la transportadora de un pedido se usa la de mayor probabilidad de entrega (política `CARRIER_POLICY`), no la más barata, y el pedido guarda el motivo en español.
- Expone un servidor MCP propio para que agentes de IA consulten y operen TuyOS, incluido el stock (`ver_stock`), las métricas (`ver_metricas`) y las transportadoras (`ver_transportadoras`). Para el agente proactivo Duet suma tres: `pendientes` (qué necesita atención, priorizado y solo lo nuevo, sin llamar a Dropi), `brief_diario` (los números del resumen de la mañana) y `reintentar` (Dropi, mensaje o confirmación, solo con la aprobación de Germán).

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
    WK -->|"insights cada hora (ads_read)"| MA["Meta Marketing API"]
    WK -.->|"SOCKS, IP fija (cliente heredado)"| EG["egress: túnel SSH al VPS"]
    WK -->|"herramientas"| CL["Claude (asistente)"]
    CL -->|"buscar_ciudad, cotizar_envio, estado_envio"| DM
    AG["Agentes de IA (Claude)"] -->|"/agent/token/mcp"| API
    API -->|"/api"| WEB["Panel Angular PWA"]
    WEB -.->|"Web Push"| OWN["Dueño de la tienda"]
    API -.->|"Web Push"| OWN
```

Trabajos programados del worker (la tabla completa, con horarios, está en [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#1-componentes-y-procesos)):

| Trabajo | Cuándo | Qué hace |
|---|---|---|
| `dispatch_confirmed` | cada minuto | Busca en Dropi y crea los pedidos confirmados. |
| `sync_statuses` | cada 15 minutos | Copia el estado de Dropi de cada pedido abierto (`get_order`). |
| `stock_snapshot` | cada 3 horas | Lee el stock del proveedor (`list_products` con `get_stock`), lo guarda en `stock_snapshots` y avisa si un producto empeora o se recupera. |
| `sync_meta_insights` | cada hora | Copia el gasto y la entrega de Meta por campaña y día a `ad_spend_daily`. |
| `sync_carrier_history` | diario, 04:10 (Bogotá) | Copia el historial de pedidos de Dropi (`list_orders`, ventanas de 90 días) a `carrier_outcomes` para el estudio de transportadoras. La primera vez lee 180 días; después, 30. |
| `requeue_received` | cada 5 minutos | Vuelve a encolar pedidos atascados en `received`. |
| `sweep_shipments` | 08:00 y 19:30 (Bogotá) | Barrido de envíos detenidos y pedidos sin guía. |
| `check_health` | cada 10 minutos | Salud de Dropi, WhatsApp, Claude, Shopify, Meta Ads y respaldo, con alerta al celular. |

El túnel `egress` (perfil de Compose) es opcional y solo lo usan las llamadas que pasan por `DROPI_PROXY` (el cliente heredado de la API de Integraciones y sus comandos); el MCP de Dropi se conecta directo. Detalle de componentes, ciclo de estados, stock, métricas y manejo de errores en [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## 3. Herramientas del MCP de Dropi que usa TuyOS

Servidor: `https://mcp.dropi.co/mcp` (streamable HTTP, OAuth). De las <!-- metric:dropi_tools_referenced -->11<!-- /metric --> herramientas que aparecen en el código, <!-- metric:dropi_tools_production -->9<!-- /metric --> están en el flujo de producción.

| Herramienta | Dónde | Para qué |
|---|---|---|
| `list_orders` | `backend/app/services/dropi_mcp.py:McpDropi.find_orders` (la llama `backend/app/worker.py:dispatch_confirmed`) | Anti-duplicados: busca los pedidos recientes del cliente en Dropi antes de crear nada (Shopify puede haberlo subido ya). También recupera la transportadora de un pedido (`backend/app/services/dropi_mcp.py:McpDropi._carrier_from_list`). |
| `get_order` | `backend/app/services/dropi_mcp.py:McpDropi.get_orders`; lo usan `backend/app/services/sweep.py:sync_shipments` (cada 15 min), `backend/app/worker.py:_recheck_pending` y la herramienta `estado_envio` del asistente | Estado, guía y transportadora del pedido en Dropi; alimenta el ciclo de estados y los avisos. |
| `create_order` | `backend/app/services/dropi_mcp.py:McpDropi.create_order`; lo llama `backend/app/worker.py:dispatch_confirmed` | Crea el pedido contraentrega cuando el cliente confirmó y no existe en Dropi. |
| `quote_shipping` | `backend/app/services/dropi_mcp.py:McpDropi.quote_shipping`; `backend/app/services/risk.py:assess` (R4); herramienta `cotizar_envio` del asistente | Flete por transportadora: decide la pérdida si se devuelve (R4) y qué transportadora usar. |
| `search_cities` | `backend/app/services/dropi_mcp.py:McpDropi._resolve_city`; herramienta `buscar_ciudad` del asistente | Resuelve la ciudad al id y código DANE de Dropi. |
| `list_departments` | `backend/app/services/dropi_mcp.py:McpDropi._resolve_city`; `backend/app/services/assistant.py:_pick_city` | Desambigua la ciudad por departamento. |
| `list_carriers` | `backend/app/services/dropi_mcp.py:McpDropi._carrier_ids` | Mapea el nombre de la transportadora a su id para cotizar y crear. |
| `get_customer_fingerprint_profile` | `backend/app/services/dropi_mcp.py:McpDropi.fingerprint`; `backend/app/services/risk.py:assess` (R3) | Probabilidad de devolución del comprador por su teléfono. |
| `list_products` | `backend/app/services/dropi_mcp.py:McpDropi.product_stock` (con `get_stock`, la llama `backend/app/services/stock.py:take_snapshot`) y `backend/app/services/dropi_mcp.py:McpDropi.product_costs` (la llama `backend/app/services/risk.py:product_costs`) | Stock del proveedor por producto y por variación para el termómetro de stock (cada 3 h) y costo por unidad que cobra Dropi para el semáforo y las métricas, cuando el producto no está en `DROPI_PRODUCT_COST`. |
| `list_statuses` | Fuera de línea: generó `backend/tests/fixtures/dropi_statuses.txt` (<!-- metric:classifier_cases -->188<!-- /metric --> estados). También responde en el simulador. | Base de la tabla de `backend/app/services/dropi_status.py:classify`. |
| `list_categories` | Solo el simulador del modo demo (`backend/app/services/demo_dropi.py:DemoMcpSession`) | En producción el mapeo de productos está en `DROPI_PRODUCT_MAP`. |

Cada llamada deja un evento `tool_call` en el pedido (herramienta, argumentos sin datos largos, resumen en español, `ok`, milisegundos): la cotización y la huella al evaluar el riesgo (`backend/app/services/risk.py:assess`), la búsqueda, la cotización que elige la transportadora y la creación al despachar (`backend/app/worker.py:dispatch_confirmed`), las lecturas de `get_order` que traen un estado nuevo y las herramientas del asistente. Los reintentos y los rechazos de `create_order` quedan con la respuesta completa de Dropi. El panel los muestra como **Historial MCP** en el detalle del pedido (`frontend/src/app/tool-trace.ts`). La salida del MCP llega como texto TOON y se interpreta con `parse_toon`, que desde ahora también lee listas de objetos (`- clave: valor`), el formato de `list_products`; con eso la consulta del costo en el catálogo funciona con datos reales. La tabla completa, con el test de cada herramienta, está en [EVALUATION.md](EVALUATION.md#4-las-herramientas-del-mcp-de-dropi).

## 4. Pruébalo en 2 comandos

No necesitas cuenta de Shopify, WhatsApp ni Dropi: en modo demo WhatsApp, Shopify y las escrituras en Dropi son simuladas, y nada sale de tu máquina.

```bash
cp .env.demo.example .env
docker compose -f docker-compose.yml -f docker-compose.demo.yml up -d --build
```

`make demo` hace lo mismo y se niega si ya existe un `.env` (para no pisar una configuración real); `make demo-down` la detiene.

- Panel: http://localhost:8081 (contraseña `demo`), menú **Demo**. API en 127.0.0.1:8001; documentación interactiva en http://127.0.0.1:8001/docs (la especificación está en [docs/openapi.json](docs/openapi.json)).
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

El grupo **Funciones nuevas** del menú Demo muestra, con el código real contra el simulador: Dropi rechaza un pedido (reintento automático, rechazo completo en el Historial MCP y botón **Reintentar en Dropi**), una ciudad mal escrita que se limpia («Cali Valle» → CALI) y otra que Dropi no reconoce (se le pide el municipio al cliente), un producto con talla y color (`variation_id`), una confirmación con palabras naturales («Así es mi pedido tal cual»), una novedad sin respuesta (reenvío a las 24 h y alerta a las 48 h), un mensaje sin responder (**Volver a responder**) y Claude sin crédito (Integraciones en rojo y aviso).

### Recorrido de Stock y Métricas (2 pasos más)

El menú **Demo** lleva los 8 pasos de arriba. Después, dos páginas del panel (**Stock** y **Métricas**) se muestran con datos sembrados al arrancar la demo: lecturas de stock de los últimos 7 días y 14 días de gasto de Meta, todo ficticio y consistente con los pedidos de la demo. No hace falta una cuenta de Meta.

9. **Stock** (menú Stock): cada producto con su nivel (Sano, Atento, Riesgo, Crítico o Agotado), los días que le quedan, la fecha estimada de agotamiento, la acción sugerida y la curva de los últimos 7 días; el producto con tallas y colores muestra el nivel de cada variación vendida. «Actualizar» encola una lectura nueva (`POST /api/stock/refresh`). Si algún producto está en riesgo o peor, aparece la tarjeta **Stock** en **Hoy**.
10. **Métricas** (menú Métricas): elige el período (Hoy, 7 días, rango propio), mira las fichas (ventas totales y efectivas, devoluciones, en camino, gasto, ganancia real y proyectada, ROAS real, CPA efectivo frente al CPA de equilibrio), el veredicto por producto y activa «Ver métricas de Meta» para poner las cifras de Meta al lado de las reales. En **Campañas** se asigna cada campaña a un producto (la demo trae una campaña sin producto para que se vea el gasto sin asignar), y al final está la **calidad de los datos** con sus advertencias.

En producción, para que Métricas lea Meta de verdad, sigue los pasos de [Instalación real](#5-instalación-real).

### Capturas

Todas salen de la demo en ejecución (modo demo, datos ficticios; el Dropi es el simulador, no el real).

![Recorrido de la demo: pedido, confirmación, Dropi, guía, novedad y entrega](docs/assets/demo-flujo.gif)

| | |
|---|---|
| ![Pedidos con semáforo](docs/img/pedidos.png) | **Pedidos**: semáforo de rentabilidad (verde, amarillo, rojo) con filtro, estado de TuyOS y de Dropi, y transportadora. |
| ![Historial MCP del pedido](docs/img/pedido-historial-mcp.png) | **Historial MCP** de un pedido: cada llamada al MCP de Dropi (`list_orders`, `create_order`, `get_order`, `quote_shipping`, huella) con resultado, duración y los argumentos enviados. |
| ![Chat con el cliente](docs/img/chat.png) | **Chats**: la conversación de WhatsApp junto al pedido y el siguiente paso sugerido; **Volver a responder** cuando un mensaje quedó sin respuesta. |
| ![Integraciones](docs/img/integraciones.png) | **Integraciones**: estado de Dropi MCP, WhatsApp, Claude, Shopify y el respaldo diario (en la demo, simulados). |
| ![Resumen](docs/img/resumen.png) | **Resumen**: lo que requiere una decisión del dueño hoy. |
| ![Stock](docs/img/stock.png) | **Stock**: días que quedan del stock del proveedor, fecha estimada de agotamiento, nivel y acción sugerida por producto. |
| ![Métricas](docs/img/metricas.png) | **Métricas**: ventas totales y efectivas, ganancia real y proyectada, ROAS real frente al de Meta, CPA efectivo y de equilibrio, embudo y día a día. |
| ![Transportadoras](docs/img/transportadoras.png) | **Transportadoras**: puntaje, entregas, devoluciones, novedades, oficina y costo por entrega de cada transportadora, y la mejor por departamento. |
| ![Guion de la demo](docs/assets/demo-guion.png) | Menú **Demo**: el paso «TuyOS lo crea en Dropi (MCP)» con las llamadas `list_orders` y `create_order`. |
| ![Cliente riesgoso](docs/assets/riesgo-r3.png) | El escenario «Cliente riesgoso (R3)»: el pedido queda en revisión con el motivo. |

En el celular el panel funciona como app instalable (PWA):

<img src="docs/img/pedidos-movil.png" alt="Pedidos en el celular" width="260"> <img src="docs/img/pedido-transportadora-movil.png" alt="Elección de transportadora de un pedido en el celular" width="260">

## 5. Instalación real

1. `cp .env.example .env` y llena los valores (nunca los pegues en chats ni los subas al repositorio).
2. `docker compose up -d --build` levanta Postgres, Redis, la API (aplica las migraciones al arrancar), el worker y el panel (http://localhost:8080).
3. Para recibir webhooks hace falta una URL https pública: `docker compose --profile tunnel up -d` abre un túnel ngrok con `NGROK_DOMAIN`.
4. **Conectar Dropi:** en el panel, **Integraciones → Dropi → Conectar** (login OAuth). Los tokens se guardan en la base de datos, no en el `.env`. El callback es `{PUBLIC_BASE_URL}/api/integrations/dropi/callback` (sin `PUBLIC_BASE_URL`, se usa `https://$NGROK_DOMAIN`).
5. Registra los webhooks: Shopify → `/webhooks/shopify`; WhatsApp → `/webhooks/whatsapp` (`python -m app.cli wa-register`).
6. **(Opcional) Stock:** no necesita nada más que Dropi conectado y `DROPI_PRODUCT_MAP`; la primera lectura la hace el worker (o el botón «Actualizar»), y la velocidad del mercado aparece cuando hay 24 horas de lecturas. Ajusta los umbrales con `STOCK_*`.
7. **(Opcional) Meta Ads para Métricas:** sin `META_ADS_TOKEN` la página Métricas funciona sin gasto (y avisa que no está conectado). Para conectarlo con el mínimo privilegio:
   1. En developers.facebook.com crea una app de tipo Business y añade el caso de uso **Marketing API** («Crear y administrar anuncios con la API de marketing»).
   2. En Business Manager → Configuración del negocio → Usuarios → **Usuarios del sistema**, crea uno con rol de empleado (no administrador) y asígnale solo tu cuenta publicitaria con acceso de lectura al rendimiento.
   3. Genera el token de ese usuario del sistema para la app, marcando **solo `ads_read`** (sin `ads_management`), y cópialo una sola vez.
   4. En `.env` pon `META_ADS_TOKEN=...` y `META_AD_ACCOUNT_ID=act_<tu id>` (el valor por defecto del código es el de la cuenta del autor: cámbialo por el tuyo) y reinicia el worker. TuyOS solo lee (`insights`), nunca crea ni edita anuncios, y envía el token únicamente a `graph.facebook.com`.
   5. Comprueba en **Integraciones** que «Meta Ads» está en verde; la primera sincronización trae 90 días y las siguientes (cada hora) releen los últimos `META_SYNC_DAYS`. Los nombres de los menús de Meta cambian con el tiempo: si no los encuentras, busca «usuarios del sistema» en la ayuda de Business Manager.
8. **(Opcional) IP fija hacia Dropi:** `docker compose --profile egress up -d egress` levanta el túnel SOCKS por SSH a tu VPS (`EGRESS_HOST`, `EGRESS_KEY`) y se usa poniendo `DROPI_PROXY=socks5h://egress:1080`.

Variables principales (la lista completa, con su explicación, está en [.env.example](.env.example); todo campo de `backend/app/config.py` se puede definir ahí):

| Variable | Para qué | Obligatoria |
|---|---|---|
| `POSTGRES_PASSWORD` | Contraseña de la base de datos (Compose) | Sí |
| `ADMIN_PASSWORD`, `SECRET_KEY` | Acceso al panel y firma de sesiones; sin ambas el panel queda bloqueado | Sí |
| `SHOPIFY_WEBHOOK_SECRET` | Verifica la firma HMAC de los webhooks de pedidos | Sí |
| `SHOPIFY_SHOP_DOMAIN`, `SHOPIFY_CLIENT_ID`, `SHOPIFY_CLIENT_SECRET` | Admin API de Shopify (subir pedidos, ediciones) | Sí |
| `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_WABA_ID`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN` | WhatsApp Cloud API: envío, firma y verificación del webhook | Sí |
| `PUBLIC_BASE_URL` o `NGROK_DOMAIN` (+ `NGROK_AUTHTOKEN`) | URL pública para webhooks y callback OAuth de Dropi | Sí |
| `DROPI_PRODUCT_MAP` | Palabra del título del producto en Shopify → id de producto en Dropi (también es la lista de productos del termómetro de stock y de las métricas) | Sí, con tus productos |
| `DROPI_PRODUCT_COST`, `DROPI_VARIABLE_KEYS` | Costo por unidad que cobra Dropi (primera fuente; si falta, se busca en el catálogo) y productos cuyo SKU de Shopify es la variación de Dropi | No (hay valores por defecto) |
| `STOCK_WATCH_DAYS`, `STOCK_RISK_DAYS`, `STOCK_CRITICAL_DAYS`, `STOCK_MIN_UNITS`, `STOCK_WINDOW_DAYS`, `STOCK_KEEP_DAYS` | Umbrales del termómetro (14, 7 y 3 días; 20 unidades), ventana de ventas propias (7 días) y días de lecturas guardadas (60) | No (hay valores por defecto) |
| `META_ADS_TOKEN` | Token de usuario del sistema con solo `ads_read`; vacío = Meta apagado | No |
| `META_AD_ACCOUNT_ID`, `META_API_VERSION`, `META_SYNC_DAYS`, `META_CAMPAIGN_ALIASES` | Cuenta publicitaria (`act_...`), versión de la API, días que se releen cada hora y palabras del nombre de campaña → producto (JSON) | No |
| `METRICS_DEFAULT_FREIGHT`, `DROPI_COMMISSION_PCT` | Flete supuesto (COP) cuando un pedido no tiene evaluación de riesgo y comisión de Dropi (%) | No |
| `DROPI_SENDER_DANE`, `DROPI_ORIGIN_DANES` | Ciudad de origen (cod_dane) para cotizar el flete | Recomendada |
| `DROPI_MCP_URL`, `DROPI_MCP_TOKEN` | URL del MCP y token estático opcional si no usas OAuth | No |
| `ANTHROPIC_API_KEY`, `ASSISTANT_MODEL` | Asistente de chat con Claude; vacío = apagado | No |
| `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` | Notificaciones Web Push (`python -m app.cli vapid-keys`) | No |
| `AGENT_TOKEN` | Activa el servidor MCP de TuyOS para agentes en `/agent/<token>/mcp` | No |
| `BLOCKED_ZONES`, `REQUIRE_NEIGHBORHOOD`, `MAX_RETURN_LOSS`, `RETURN_LOSS_FACTOR`, `MAX_RETURN_PROBABILITY`, `HIGH_FREIGHT`, `HIGH_FREIGHT_MIN_DELIVERY` | Umbrales de las reglas R1, R5, R4, R3 y R6 | No (hay valores por defecto) |
| `TEST_ORDER_TAGS` | Etiquetas de pedidos de prueba (R12) | No |
| `SYNC_AUTO_NOTICES` | Avisos automáticos al cliente desde la sincronización de 15 min | No |
| `DROPI_INTEGRATION_KEY`, `DROPI_WHITE_BRAND_ID` | Cliente heredado de la API de Integraciones (sandbox) | No |
| `DROPI_PROXY`, `EGRESS_HOST`, `EGRESS_KEY` | Salida con IP fija (proxy SOCKS por SSH al VPS) para las llamadas del cliente heredado; perfil `egress` de Compose | No |

## 6. Reglas de negocio

Se evalúan al enviar la confirmación, pero solo deciden el despacho: el cliente recibe su mensaje igual. Si una regla bloquea, el pedido pasa a revisión humana (estado `exception`) cuando el cliente confirma, y no se crea en Dropi hasta que el dueño lo libere; TuyOS no cancela nada por su cuenta.

| Regla | Qué hace | Dónde |
|---|---|---|
| **R1** | Zonas bloqueadas por flete alto (`BLOCKED_ZONES`, por defecto Amazonas, San Andrés y Providencia). | `app/services/validation.py` |
| **R2** | Ciudad válida y reconocida por Dropi (`search_cities`, probando también el nombre limpio: «Cali Valle» → «Cali»); si Dropi no la reconoce, se le pide el municipio al cliente antes de confirmar. | `validation.py`, `dropi_mcp.py:_city_candidates` |
| **R5** | Datos completos: apellido, teléfono, dirección y barrio en zona urbana (`REQUIRE_NEIGHBORHOOD`). Lo que falta se pide por WhatsApp. | `validation.py` |
| **R3** | Bloquea si la probabilidad de devolución del comprador (huella de Dropi) llega a `MAX_RETURN_PROBABILITY`. Sin historial no bloquea. | `app/services/risk.py` |
| **R4** | Bloquea si la pérdida en caso de devolución (flete más barato × `RETURN_LOSS_FACTOR`) supera `MAX_RETURN_LOSS`, o si ninguna transportadora cubre el destino. | `risk.py` |
| **R6** | Flete alto (más de `HIGH_FREIGHT`) con un comprador que entrega menos de `HIGH_FREIGHT_MIN_DELIVERY` %: espera revisión. | `risk.py` |
| **R7** | Ganancia esperada negativa (probabilidad de entrega × margen − probabilidad de devolución × pérdida): rojo. Si es positiva pero no supera el flete, amarillo. | `risk.py` |
| **Transportadora** | Elige la de mayor probabilidad de entrega suavizada para la ciudad (ciudad → departamento → país → `DEFAULT_DELIVERY_PROBABILITY`), con `CARRIER_POLICY`: `entrega` (por defecto; empates dentro de `CARRIER_P_TIE` puntos van a la mayor ganancia esperada y luego a la más barata, y nunca una de ganancia esperada negativa si otra la tiene positiva), `ganancia` o `barata`. La recogida en oficina manda primero. Sin historial es la más barata. La probabilidad suavizada de la elegida reemplaza a `DEFAULT_DELIVERY_PROBABILITY` en R7 cuando el comprador no tiene huella. | `app/services/carriers.py`, `risk.py` |
| **R12** | Los pedidos con etiquetas de prueba (`TEST_ORDER_TAGS`) nunca llegan a Dropi. | `app/services/orders.py` |

Un **error del MCP al cotizar no es "sin cobertura"**: R4 no bloquea y deja una advertencia (`risk_warning`) en el historial del pedido; R3 sigue activa. Solo "ninguna transportadora cubre el destino" bloquea. Igual con R3: si la consulta de la huella falla, el pedido sigue y queda la advertencia «R3 sin verificar»; un comprador sin historial no genera advertencia (`backend/app/services/risk.py:assess`, `tests/test_risk_dispatch.py::test_fingerprint_failure_leaves_an_r3_warning`).

Las reglas R8 a R11 son reglas operativas del documento de requisitos y no se automatizan en este repositorio.

### Niveles del termómetro de stock

Para cada producto (y cada variación vendida en los últimos 30 días, si el producto es variable) TuyOS calcula (`backend/app/services/stock.py:assess`):

- **Velocidad por día** = la mayor entre (a) lo que baja el stock del proveedor, sumando solo las caídas entre lecturas y descartando las subidas (reposiciones), y (b) tus unidades vendidas por día en `STOCK_WINDOW_DAYS`. La caída del mercado necesita 24 horas de lecturas; antes se usa solo tu propia velocidad.
- **Días de cobertura** = (stock − unidades de tus pedidos que aún no están en Dropi) ÷ velocidad. Sin velocidad no hay días ni fecha.
- **Fecha de agotamiento** = hoy + días de cobertura, en fecha de Bogotá (hoy, si ya está agotado).

| Nivel | Cuándo (se evalúa en este orden) | Acción sugerida |
|---|---|---|
| Agotado | Stock en 0 | Campaña pausada: los pedidos nuevos no se pueden despachar |
| Crítico | Menos de `STOCK_MIN_UNITS` unidades (piso, 20 por defecto) o menos de `STOCK_CRITICAL_DAYS` días (3) | Pausa la campaña ya |
| Riesgo | Menos de `STOCK_RISK_DAYS` días (7) | Baja presupuesto y busca proveedor de respaldo |
| Atento | Menos de `STOCK_WATCH_DAYS` días (14) | No subas presupuesto; pregunta al proveedor por reposición |
| Sano | Lo demás | Puedes escalar |

Un producto variable toma el peor nivel entre el suyo y el de sus variaciones vendidas recientemente. El aviso al teléfono sale solo cuando el nivel cambia: al empeorar a Riesgo, Crítico o Agotado, y al recuperarse a Sano o Atento; el mismo nivel no avisa dos veces (`tests/test_stock.py::test_level_thresholds`, `tests/test_stock.py::test_notify_once_on_worsening_and_once_on_recovery`).

### Definiciones del estudio de transportadoras

Las calcula `backend/app/services/carriers.py`; la API es `GET /api/carriers` (ranking y mejor por departamento), `GET /api/carriers/suggest` (simulador con cotización real) y `POST /api/carriers/sync`.

- **Entregados / devueltos:** el estado de Dropi se clasifica con `dropi_status.classify`; devolución en tránsito cuenta como devuelto. Solo los pedidos cerrados (entregados + devueltos) cuentan para la probabilidad.
- **Probabilidad suavizada:** p = (entregados + k × p del nivel superior) ÷ (cerrados + k), con k = `CARRIER_PRIOR_STRENGTH` (8). El nivel de la ciudad se encoge al del departamento, éste al nacional y éste a `DEFAULT_DELIVERY_PROBABILITY`. Ejemplo con k = 8 y referencia 70 %: 2 de 2 da 76 % y 80 de 100 da 79,3 %.
- **Valor esperado de una cotización** = p × (total − costo del producto − flete) − (1 − p) × flete × `RETURN_LOSS_FACTOR`.
- **Novedades, oficina y días:** salen de los eventos del pedido en TuyOS cuando existe, y del estado actual de Dropi si no (los pedidos de antes de TuyOS no traen rastro); `novedad %` = con novedad ÷ enviados; `recuperación` = entregados entre los cerrados con novedad.
- **Confianza:** alta con 30 o más cerrados, media de 10 a 29, baja con menos de 10.

### Definiciones de las métricas

Todas las calcula el backend (`backend/app/services/metrics.py:compute`); la página solo las muestra. Dinero en pesos enteros; porcentajes de 0 a 100 con un decimal; una división por cero da «—», nunca 0.

- **Período y cohorte:** fechas de Bogotá. Un pedido pertenece al período por la fecha en que se creó y se cuenta con su estado de hoy; el gasto pertenece por su fecha en Meta.
- **Ventas totales:** pedidos que cuentan como venta (no cancelados ni de prueba) y su valor. **Ventas efectivas:** los entregados y su valor. **Devoluciones:** pedidos en devolución o devueltos. **En camino:** despachados sin resultado y pedidos aún sin despachar.
- **Efectividad** = entregados ÷ (entregados + devueltos). **Devolución %** = devueltos ÷ (entregados + devueltos).
- **CPA por pedido** = gasto ÷ pedidos; **CPA por despachado** = gasto ÷ despachados; **CPA efectivo** (por entregado) = gasto ÷ entregados.
- **Margen de un pedido entregado** = ingreso − costo del producto − flete − comisión de Dropi. El costo sale de `DROPI_PRODUCT_COST` y, si falta, del catálogo de Dropi; el flete es la **cotización** de la última evaluación de riesgo del pedido (o `METRICS_DEFAULT_FREIGHT` si no hay, y se avisa). La pérdida de un pedido devuelto es el flete × `RETURN_LOSS_FACTOR`.
- **Ganancia real** = margen de los entregados − pérdidas de los devueltos − gasto (solo resultados cerrados). **Ganancia proyectada** = la real + lo que se espera de los pedidos abiertos (p × margen − (1 − p) × pérdida), con p = la efectividad del producto en los últimos 60 días (o `DEFAULT_DELIVERY_PROBABILITY` si aún no hay cerrados).
- **CPA de equilibrio** = p × margen promedio por pedido − (1 − p) × pérdida promedio por devolución: lo máximo que puedes pagar por pedido sin perder.
- **ROAS real** = valor de lo entregado ÷ gasto. **ROAS de Meta** = valor de compras que reporta Meta ÷ gasto.
- **Métricas de Meta:** CPM = gasto ÷ impresiones × 1000; CTR = clics en el enlace ÷ impresiones; CPC = gasto ÷ clics en el enlace; frecuencia = impresiones ÷ alcance; CPA de Meta = gasto ÷ compras de Meta. El alcance y la frecuencia son aproximados al sumar varios días.
- **Veredicto por producto:** *escalar* si la ganancia proyectada es positiva, hubo gasto y el CPA por pedido es menor que el 80 % del CPA de equilibrio; *mantener* si la proyectada es 0 o más; *revisar* si es negativa con gasto; *sin datos* si no hay pedidos ni gasto.
- **Gasto por producto:** cada campaña de Meta se asigna a un producto, en este orden: la asignación manual del panel, la coincidencia de palabras del nombre con `META_CAMPAIGN_ALIASES` (debe coincidir exactamente un producto) o «sin asignar». «Ignorar» saca la campaña de todo. El gasto sin asignar no se reparte: se resta de la ganancia total y genera una advertencia. Un pedido con varios productos se divide por línea (ingreso y flete en proporción a precio × cantidad), así que no se mezclan productos.
- **Calidad de los datos:** advertencias cuando Meta no está conectado, hay gasto sin asignar, pedidos sin costo de producto (el margen queda sobrestimado), pedidos con flete estimado o líneas sin producto en Dropi (van a «Otros»).

## 7. Estructura de carpetas

```
.
├── backend/                  API FastAPI + worker arq (Python 3.12)
│   ├── app/
│   │   ├── api/              rutas: pedidos, conversaciones, integraciones, stock, métricas, webhooks, demo
│   │   ├── services/         reglas, riesgo, cliente Dropi (MCP), stock, Meta y métricas, asistente, avisos, demo
│   │   ├── agent_mcp.py      servidor MCP de TuyOS para agentes
│   │   ├── worker.py         trabajos y crons (arq)
│   │   ├── models.py         modelos SQLAlchemy y estados del pedido
│   │   └── cli.py            comandos (vapid-keys, wa-register, sync-dropi, demo-seed...)
│   ├── alembic/              migraciones
│   └── tests/                pruebas (sin red ni secretos)
├── frontend/                 panel Angular (PWA)
├── docs/                     ARCHITECTURE, DECISIONS, TESTING, CODEMAP, DEMO_SCRIPT y openapi.json
├── scripts/                  verificación de documentos y de comentarios, exportación de OpenAPI, túnel egress (egress-loop.sh, egress.Dockerfile)
├── Makefile                  demo, test, lint, build, verify
├── EVALUATION.md             guía de evaluación: afirmación, evidencia, test y comando
├── docker-compose.yml        Postgres, Redis, API, worker, panel, respaldo (+ perfiles tunnel y egress)
├── docker-compose.demo.yml   capa del modo demo
├── .env.example              configuración real
└── .env.demo.example         configuración de la demo (sin secretos)
```

## 8. Pruebas y lint

```bash
make test     # pruebas del backend
make lint     # ruff check app tests
make build    # npm ci y ng build del frontend
make verify   # rutas, símbolos, ids de test y números de los documentos
```

Sin `make`, el equivalente es:

```bash
cd backend && python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]" && pytest -q && ruff check app tests
cd frontend && npm ci && npx ng build
```

Las pruebas del backend (<!-- metric:tests_collected -->1091<!-- /metric --> casos, <!-- metric:classifier_cases -->188<!-- /metric --> de ellos del clasificador de estados) corren sin red ni secretos: base SQLite en memoria y un conector MCP falso. El frontend no tiene pruebas automáticas (<!-- metric:frontend_spec_files -->0<!-- /metric -->); solo se comprueba que compila. Detalle en [docs/TESTING.md](docs/TESTING.md).

## 9. Errores de Dropi y caída de la sesión

- **Errores visibles:** cuando Dropi rechaza una llamada, el detalle completo (mensaje, código y datos, sin teléfonos ni tokens) queda en el historial del pedido y en el panel («Ver error de Dropi»), en lugar de un genérico «core rejected the request».
- **Reintentos acotados:** solo los fallos transitorios (red, tiempo agotado, 5xx) se reintentan, máximo 3 intentos con espera creciente, y antes de cada intento se vuelve a buscar el pedido en Dropi por si el anterior sí se creó. Un rechazo de Dropi **no** se reintenta: el pedido pasa a revisión. Tampoco se crea nada si no se pudo comprobar que el pedido no existe: si `list_orders` falla (excepción) o responde con error y ningún término de búsqueda encuentra el pedido, el pedido sigue `confirmed` y se reintenta al minuto (`tests/test_dispatch_mcp.py::test_failed_lookup_never_creates`, `tests/test_dispatch_mcp.py::test_list_orders_tool_error_never_creates`).
- **Sesión caída:** si Dropi rechaza la sesión (OAuth vencido), TuyOS no la trata como «sin pedidos»: muestra un banner rojo «Reconectar» en el panel y envía una notificación push (como máximo una cada 6 h), y los pedidos confirmados esperan sin gastar intentos.
- **Salida con IP fija (egress):** el túnel SOCKS hacia el VPS tiene `openssh-client` dentro de su imagen (un reinicio no necesita internet para instalarlo) y un bucle que **nunca termina**: si el túnel SSH cae (sin red tras un reinicio, VPS reiniciado, cambio de Wi-Fi) espera 5 s, y si falla rápido varias veces duplica la espera hasta 60 s, y vuelve a conectar; un healthcheck comprueba el puerto 1080. Nació de un incidente real: tras un reinicio sin red el contenedor entraba en bucle de caídas y la API perdía la resolución del nombre `egress`. Ahora el contenedor sigue vivo, el nombre sigue resolviendo y la caída se ve como un error corto de Dropi que se cura sola (`scripts/egress-loop.sh`, `scripts/egress.Dockerfile`, `docker-compose.yml`; sin test automatizado).
- **Stock:** si Dropi falla al leer el stock, no se escribe nada de esa lectura, se registra y se vuelve a intentar en 3 horas; no hay reintentos en ráfaga (`tests/test_stock.py::test_worker_job_logs_dropi_errors_without_raising`, `tests/test_stock.py::test_take_snapshot_failure_writes_nothing`).
- **Meta:** si Meta falla (token vencido, límite de consultas, red), no se escribe nada de esa sincronización, se levanta la alerta «Meta Ads no está sincronizando el gasto» (push, como máximo una cada 6 h) y el texto del error nunca lleva el token; si se recupera, la alerta se limpia sola. El chequeo de salud de Meta Ads pasa a rojo si la última sincronización tiene 3 horas o más (`tests/test_metrics.py::test_job_failure_raises_an_alert_without_the_token_and_success_clears_it`, `tests/test_metrics.py::test_health_meta_ads_check`, `tests/test_meta_ads.py::test_a_failed_fetch_writes_nothing`).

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
| `list_wallet_movements` (wallet con flete real) | `list_wallet_movements(from, to, order_id?)` → `{order_id, type, amount, date}` | Las métricas usan la **cotización** del flete, no lo que Dropi cobró de la wallet; con los movimientos reales la ganancia real sería exacta y se verían los cobros de devolución. | El flete de cada pedido sale de la última cotización de la evaluación de riesgo (o de `METRICS_DEFAULT_FREIGHT`, con advertencia en «Calidad de los datos»). |
| `get_stock_history` | `get_stock_history(product_id, days)` → lecturas diarias y reposiciones | `list_products` solo da el stock de ahora; la velocidad del mercado exige guardar lecturas propias y esperar 24 horas. | Una lectura cada 3 horas en `stock_snapshots`; sin 24 horas de lecturas se usa solo la velocidad de venta propia. |
| Webhooks o suscripción a cambios de estado | `subscribe_status_changes(url)` | Evitar sondear Dropi. | Sondeo cada 15 minutos (`get_order` por pedido abierto). |

## 11. Licencia y créditos

Licencia [MIT](LICENSE), Copyright (c) 2026 Germán Díaz. Construido para el hackatón de Dropi sobre el MCP de Dropi, WhatsApp Cloud API, Shopify y Claude (Anthropic).
