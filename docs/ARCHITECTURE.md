# Arquitectura de TuyOS

Este documento describe los componentes, el ciclo de estados del pedido, los flujos principales (pedido nuevo, despacho a Dropi, seguimiento del envío), la capa de Dropi, el manejo de errores, el termómetro de stock, las métricas con Meta, la salida con IP fija y el modo demo. Las rutas son las del repositorio (carpetas `backend/` y `frontend/`). Los números salen de un script (`make verify`).

## 1. Componentes y procesos

```mermaid
flowchart LR
    SH["Shopify"] -->|"POST /webhooks/shopify (HMAC)"| API
    WA["WhatsApp Cloud API"] -->|"POST /webhooks/whatsapp (HMAC)"| API
    DR["Dropi (webhook opcional)"] -->|"POST /webhooks/dropi?token="| API
    subgraph Compose["docker compose"]
        WEB["web: Angular PWA + proxy"] -->|"/api"| API["api: FastAPI"]
        API --> PG[("db: Postgres")]
        API -->|"encola"| RD[("redis")]
        RD --> WK["worker: arq"]
        WK --> PG
    end
    WK -->|"plantillas y mensajes"| WA
    WK -->|"streamable HTTP + OAuth"| MCP["MCP de Dropi"]
    WK -->|"insights por hora, ads_read"| META["Meta Marketing API"]
    WK -.->|"SOCKS, solo cliente heredado"| EG["egress: túnel SSH"]
    EG -.->|"IP fija del VPS"| LEG["API de Integraciones de Dropi"]
    WK -->|"mensajes y herramientas"| CL["Claude: asistente"]
    CL --> MCP
    AG["Agentes de IA"] -->|"/agent/token/mcp"| API
    API -.->|"Web Push"| OWN["Dueño"]
    WK -.->|"Web Push"| OWN
```

| Proceso | Qué hace |
|---|---|
| `api` (`backend/app/main.py`) | Recibe los webhooks (Shopify, WhatsApp, Dropi), sirve la API del panel (`/api/...`), el servidor MCP de TuyOS para agentes (`/agent/<AGENT_TOKEN>/mcp`, `backend/app/agent_mcp.py`) y, en modo demo, `/api/demo/*`. Aplica las migraciones de Alembic al arrancar. |
| `worker` (`backend/app/worker.py`, arq) | Ejecuta los trabajos encolados (validar pedido, pedir datos, enviar confirmación, recordatorios, responder al cliente) y los crons de la tabla siguiente. |
| `web` | Panel Angular (PWA) y proxy inverso: `/api` y `/webhooks` van a la API, el resto es la aplicación. |
| `db` / `redis` | Postgres (pedidos, eventos, mensajes, `settings`, `stock_snapshots`, `ad_spend_daily`, `carrier_outcomes`) y cola de trabajos. |
| `backup` | `pg_dump` diario en `./backups` y un archivo de estado para la tarjeta de salud. |
| `egress` (perfil `egress`, opcional) | Proxy SOCKS por SSH a un VPS para dar una IP fija a las llamadas que usan `DROPI_PROXY`. Solo en la red interna de Compose. Ver [sección 6.3](#63-salida-con-ip-fija-egress). |

Crons del worker (`WorkerSettings.cron_jobs`). Las horas de `sweep_shipments` están en UTC en el código (13:00 y 00:30) y equivalen a las de Bogotá (UTC-5, sin horario de verano):

| Trabajo | Frecuencia | Función |
|---|---|---|
| `dispatch_confirmed` | cada minuto (segundo 30) | Busca en Dropi y crea los pedidos confirmados; revisa los que esperan confirmación en Dropi. |
| `push_attention` | cada minuto | Notificación Web Push de lo que requiere decisión del dueño. |
| `sync_statuses` | cada 15 minutos | Copia a TuyOS el estado de Dropi de cada pedido abierto (`get_order`). |
| `dropi_keepalive` | cada 5 minutos | Renueva el login OAuth de Dropi antes de que venza. |
| `check_health` | cada 10 minutos | Revisa Dropi, WhatsApp, Claude, Shopify, Meta Ads y el respaldo; alerta (push, como máximo cada 6 h) o limpia la alerta. |
| `revalidate_waiting` | cada hora, minuto 5 | Vuelve a revisar los pedidos que esperan datos. |
| `follow_up_notices` | cada hora, minuto 20 | Reenvía a las 24 h la novedad u oficina sin respuesta y avisa al dueño a las 48 h. |
| `sync_meta_insights` | cada hora, minuto 25 | Copia el gasto y la entrega de Meta por campaña y día a `ad_spend_daily`. Sin `META_ADS_TOKEN` no hace nada. |
| `requeue_received` | cada 5 minutos | Vuelve a encolar los pedidos que llevan más de 5 minutos en `received` (red de seguridad si falló la cola al entrar el webhook). |
| `sync_carrier_history` | diario, 04:10 (hora de Bogotá, 09:10 UTC) | Copia el historial de pedidos de Dropi (`list_orders`) a `carrier_outcomes`: 180 días la primera vez, 30 después. Un error de Dropi se registra y el trabajo devuelve `error`. |
| `stock_snapshot` | cada 3 horas, minuto 45 | Lee el stock del proveedor en Dropi, lo guarda en `stock_snapshots` y avisa si un producto empeora o se recupera. |
| `sweep_shipments` | 08:00 y 19:30 (hora de Bogotá) | Barrido de envíos detenidos y pedidos sin guía; avisa del saldo cuando el cliente de Dropi lo permite (con el MCP no hay herramienta de saldo). |

`WorkerSettings` (`backend/app/worker.py:WorkerSettings`) registra <!-- metric:worker_jobs -->19<!-- /metric --> funciones y <!-- metric:cron_entries -->13<!-- /metric --> entradas de cron: son doce trabajos distintos, porque `sweep_shipments` aparece dos veces (mañana y tarde). Las ocho funciones restantes se encolan bajo demanda (validar, pedir datos, enviar la confirmación, recordatorios, responder al cliente, avisos); `stock_snapshot`, `sync_meta_insights` y `sync_carrier_history` también se encolan con los botones «Actualizar» de las páginas Stock, Métricas y Transportadoras.

## 2. Ciclo de estados del pedido

Los estados son `OrderStatus` en `backend/app/models.py` (<!-- metric:order_statuses -->16<!-- /metric --> en total). Cada arista del diagrama lleva la función que la produce; todas pasan por `set_status` (`backend/app/services/orders.py:set_status`), que registra el estado anterior y el nuevo en el historial. `backend/app/services/shipments.py:apply_shipment` es el único punto que traduce un estado de Dropi: puede llevar un pedido de cualquier estado de envío a cualquier otro que indique `classify`, así que las aristas de envío del diagrama son las del camino normal, no las únicas posibles.

```mermaid
stateDiagram-v2
    [*] --> received: upsert_from_shopify
    received --> test: upsert_from_shopify R12
    received --> validated: process_new_order con review_order
    received --> needs_info: process_new_order con review_order
    received --> exception: process_new_order R1
    needs_info --> validated: revalidate_order o patch_order
    needs_info --> exception: send_missing_info sin telefono
    validated --> awaiting_confirmation: send_confirmation
    confirmed --> exception: dispatch_confirmed (R3, R4 o R6 retienen el despacho)
    validated --> confirmed: order_action o _confirmar
    awaiting_confirmation --> confirmed: handle_inbound o _confirmar o order_action
    awaiting_confirmation --> cancelled: handle_inbound o order_action
    awaiting_confirmation --> exception: remind_confirmation sin respuesta
    confirmed --> awaiting_guide: dispatch_confirmed con apply_shipment
    confirmed --> dispatched: dispatch_confirmed con apply_shipment
    confirmed --> exception: dispatch_confirmed
    awaiting_guide --> dispatched: apply_shipment
    dispatched --> in_transit: apply_shipment
    in_transit --> at_office: apply_shipment
    in_transit --> incident: apply_shipment
    incident --> in_transit: apply_shipment
    in_transit --> delivered: apply_shipment
    at_office --> delivered: apply_shipment
    in_transit --> returning: apply_shipment
    incident --> returning: apply_shipment
    at_office --> returning: apply_shipment
    returning --> returned: apply_shipment
    cancelled --> exception: apply_shipment si Dropi lo despacha
    exception --> validated: review_order desde order_action o patch_order
    exception --> confirmed: order_action o cambiar_estado_pedido
    exception --> cancelled: order_action o cambiar_estado_pedido
    delivered --> [*]
    returned --> [*]
    cancelled --> [*]
    test --> [*]
```

Qué función es cada una:

| Función | Archivo |
|---|---|
| `upsert_from_shopify` | `backend/app/services/orders.py:upsert_from_shopify` |
| `process_new_order`, `revalidate_order`, `send_missing_info`, `send_confirmation`, `remind_confirmation`, `dispatch_confirmed` | `backend/app/worker.py:process_new_order`, `backend/app/worker.py:revalidate_order`, `backend/app/worker.py:send_missing_info`, `backend/app/worker.py:send_confirmation`, `backend/app/worker.py:remind_confirmation`, `backend/app/worker.py:dispatch_confirmed` |
| `review_order` (reglas R1, R2 y R5) | `backend/app/services/review.py:review_order` |
| `handle_inbound` (botón o texto del cliente por WhatsApp) | `backend/app/services/conversations.py:handle_inbound` |
| `_confirmar` (el asistente de chat) | `backend/app/services/assistant.py:_confirmar` |
| `order_action`, `patch_order` (decisiones del dueño en el panel) | `backend/app/api/orders.py:order_action`, `backend/app/api/orders.py:patch_order` |
| `cambiar_estado_pedido` (agente, solo por orden del dueño) | `backend/app/agent_mcp.py:cambiar_estado_pedido` |
| `reintentar` (agente, solo con aprobación del dueño: Dropi, mensaje o confirmación; misma lógica que el panel, en `backend/app/services/order_actions.py`) | `backend/app/agent_mcp.py:reintentar` |
| `pendientes` y `brief_diario` (agente proactivo Duet: qué necesita atención, con memoria de lo ya reportado por agente en `settings.agent_seen:<agente>`, y los números del resumen de la mañana; sin llamadas de red, en `backend/app/services/pending.py`) | `backend/app/agent_mcp.py:pendientes`, `backend/app/agent_mcp.py:brief_diario` |
| `apply_shipment` | `backend/app/services/shipments.py:apply_shipment` |

Un pedido `confirmed` cuyo pedido en Dropi sigue en `PENDIENTE CONFIRMACION` conserva el estado y lleva el motivo «Confirmar en Dropi: pedido N»; aparece en «Requiere tu decisión» y `backend/app/worker.py:_recheck_pending` lo vuelve a consultar cada minuto. Los estados finales (`delivered`, `returned`, `test`) no se sobrescriben: los cambios posteriores de Dropi solo quedan en el historial (`tests/test_dropi_sync.py::test_delivered_stays_closed`). Un pedido en `exception` cuya causa no viene de Dropi tampoco se sobrescribe desde Dropi (`tests/test_dropi_sync.py::test_non_dropi_exception_is_not_overwritten`).

### 2.1 Pedido nuevo hasta la confirmación

```mermaid
sequenceDiagram
    participant SH as Shopify
    participant API as API webhooks_shopify
    participant Q as Cola arq
    participant W as Worker
    participant D as MCP de Dropi
    participant WA as WhatsApp
    SH->>API: POST /webhooks/shopify con firma HMAC
    API->>API: verify_hmac y un solo proceso por id de entrega
    API->>API: upsert_from_shopify (etiqueta de prueba da estado test)
    API->>Q: encolar process_new_order
    Q->>W: process_new_order
    W->>W: review_order aplica R1, R2 y R5
    W->>Q: encolar send_confirmation (o send_missing_info)
    Q->>W: send_confirmation
    W->>W: dentro del horario silencioso se difiere el envio
    W->>D: quote_shipping (con search_cities, list_departments y list_carriers)
    W->>D: get_customer_fingerprint_profile
    alt R3 o R4 bloquean
        W->>W: estado exception, no se escribe al cliente
    else pasa
        W->>WA: plantilla de confirmacion
        W->>W: estado awaiting_confirmation y recordatorios
    end
```

Notas del diagrama:

- `backend/app/services/risk.py:assess` es lo que llama a `McpDropi.quote_shipping` (R4) y a `McpDropi.fingerprint` (R3). Si alguna de las dos llamadas falla con un error de Dropi, la regla correspondiente no se evalúa y queda un evento `risk_warning` («R4 sin verificar» o «R3 sin verificar»); el pedido sigue. «Ninguna transportadora cubre el destino» sí bloquea (`tests/test_risk_dispatch.py::test_no_coverage_blocks`).
- La plantilla solo se envía si WhatsApp está configurado; si no, queda el evento `whatsapp_not_configured`. La demo usa un WhatsApp simulado.
- `send_confirmation` toma un bloqueo de fila sobre el pedido para que dos trabajos del mismo pedido no manden la plantilla dos veces (con Postgres; los tests usan SQLite).
- Si la plantilla falla, queda `whatsapp_send_failed`; los errores transitorios (5xx, 429) se reintentan con `raise Retry` (1, 5 y 15 min, 4 intentos en total) y un 401 o código 190 de Meta levanta la alerta `whatsapp` sin reintentar (arq no reintenta excepciones genéricas). `health` cuenta esos eventos.

## 3. Capa de Dropi

`get_dropi()` (`backend/app/services/dropi.py`) elige el cliente según la configuración:

| Condición | Cliente | Notas |
|---|---|---|
| `DEMO_MODE=true` | `DemoDropi` | Simulador sobre la misma capa MCP; con MCP real conectado funciona en modo híbrido. |
| Dropi MCP conectado (OAuth o `DROPI_MCP_TOKEN`) | `McpDropi` | Camino normal: `backend/app/services/dropi_mcp.py`. |
| `DROPI_INTEGRATION_KEY` | `HttpDropi` (cliente heredado) | API de Integraciones, para sandbox. Hogar de `DropiError` y de los comandos `dropi-token`, `dropi-probe` y `dropi-test-order`. |
| Ninguno | `NullDropi` | Dropi desactivado: no se crea ni consulta nada. |

Detalles de `McpDropi` / `DropiMcpSession`:

- **Transporte:** streamable HTTP contra `DROPI_MCP_URL`, con token OAuth guardado en la tabla `settings` (login desde Integraciones) o token estático como alternativa.
- **Parser TOON:** las herramientas devuelven texto `clave: valor` con tablas `nombre[N]{col,col}:` y listas de objetos (`nombre[N]:` seguido de líneas `- clave: valor` con campos anidados, como las variaciones de `list_products`); `parse_toon` lo convierte en estructuras. Si el servidor devuelve `structuredContent`, se prefiere. Con las listas de objetos la consulta del costo de producto en el catálogo (`McpDropi.product_costs`) funciona con datos reales.
- **Catálogo y stock:** `list_products` se usa de dos formas: `McpDropi.product_costs` (costo por unidad, con caché de 6 horas, para el semáforo y las métricas) y `McpDropi.product_stock` (con `get_stock`, para el termómetro; una búsqueda por palabra del mapa de productos, hasta 3 páginas de 100). El stock de un producto variable es la suma de sus variaciones, porque la fila del producto trae 0.
- **Traza `tool_call`:** las llamadas del despacho (`list_orders`, `create_order`), las lecturas de `get_order` que traen un estado nuevo de Dropi y las herramientas del asistente dejan un evento en el pedido con herramienta, argumentos sin datos largos (el teléfono se reduce a sus últimos 4 dígitos), resumen en español (máx. 140 caracteres), `ok` y milisegundos. Si falló, incluye `error` (sin teléfonos, correos ni tokens). El panel los muestra en el historial. Los resultados de R3 y R4 no son `tool_call`: quedan en `risk_assessed` y `risk_warning`.
- **Cotización:** `quote_shipping` resuelve la ciudad (`search_cities`, `list_departments`) y las transportadoras (`list_carriers`); solo cuentan las filas con costo y sin error.

## 4. Anti-duplicados y despacho a Dropi

Shopify puede subir el pedido a Dropi por su cuenta (queda en `PENDIENTE CONFIRMACION`), así que crear a ciegas duplicaría. `dispatch_confirmed` (`backend/app/worker.py:dispatch_confirmed`) corre cada minuto y, por cada pedido `confirmed` sin id de Dropi:

1. Llama a `list_orders` (`backend/app/services/dropi_mcp.py:McpDropi.find_orders`) con el teléfono y luego con el nombre del cliente. **Si no puede comprobar que el pedido no existe, no lo crea y reintenta al minuto siguiente.** Eso cubre dos casos: una excepción (red, tiempo agotado) y una respuesta de error de `list_orders` cuando ningún término de búsqueda encuentra el pedido (en ese caso `find_orders` lanza `DropiRejected`, que `dispatch_confirmed` trata como cualquier fallo de la búsqueda). Si un término falla pero otro encuentra el pedido, se usa lo encontrado.
2. Si hay pedidos vivos del cliente, vincula el primero que no pertenezca a otro pedido de TuyOS (`_linked_ids`) y emite `dropi_linked`. Si todos ya están vinculados a otro pedido pasa a `exception` («posible duplicado de #N»); si solo hay cancelados, también.
3. Solo si no existe nada, arma la solicitud (`backend/app/services/dispatch.py:build_request`) y llama a `create_order`.
4. Si el pedido vinculado sigue en `PENDIENTE CONFIRMACION`, `_recheck_pending` lo vuelve a consultar cada minuto con `get_order` hasta que el dueño lo confirme en Dropi.

Tests: `tests/test_dispatch_mcp.py::test_links_pending_dropi_order_instead_of_creating`, `tests/test_dispatch_mcp.py::test_failed_lookup_never_creates`, `tests/test_dispatch_mcp.py::test_list_orders_tool_error_never_creates`, `tests/test_dropi_sync.py::test_dispatch_does_not_link_a_dropi_order_that_belongs_to_another`.

```mermaid
sequenceDiagram
    participant C as Cron cada minuto
    participant W as dispatch_confirmed
    participant D as MCP de Dropi
    participant DB as Historial del pedido
    C->>W: pedidos confirmed sin id de Dropi
    W->>D: list_orders por telefono y por nombre
    alt sesion caida
        W->>DB: dropi_auth_failed una sola vez, sigue confirmed
    else la busqueda falla (excepcion o error sin resultados)
        W->>DB: tool_call con ok falso, no se crea y se reintenta al minuto
    else hay un pedido libre del cliente
        W->>DB: dropi_linked y apply_shipment
    else todos ya son de otro pedido o estan cancelados
        W->>DB: estado exception para revision humana
    else no existe
        W->>D: create_order
        alt creado
            W->>DB: dropi_created y apply_shipment con PENDIENTE
        else red o tiempo agotado
            W->>DB: dropi_create_retry y espera de 2 o 10 minutos
            Note over W,DB: tras 3 intentos dropi_create_failed y exception
        else Dropi rechaza
            W->>DB: dropi_create_failed y exception sin reintento
        else error desconocido
            W->>DB: dropi_create_failed y exception sin reintento
        end
    end
```

Cada reintento por red o tiempo agotado vuelve a ejecutar `list_orders` antes de crear, por si el intento anterior sí creó el pedido (`tests/test_risk_dispatch.py::test_transient_then_found_in_dropi_links_without_creating`).

### 4.1 Seguimiento del envío

Cada 15 minutos, `sync_statuses` copia a TuyOS el estado de Dropi de los pedidos abiertos. El mismo punto de entrada (`apply_shipment`) lo usan también el despacho, el webhook de Shopify cuando la integración Shopify-Dropi escribe la guía en el pedido, el webhook opcional de Dropi (que solo encola un barrido) y la herramienta `actualizar_envio` del servidor MCP de agentes.

```mermaid
flowchart TD
    CR["Cron sync_statuses cada 15 minutos"] --> SS["sync_shipments: get_order por pedido abierto"]
    SS --> APL["apply_shipment"]
    APL --> NM["normalize: sin tildes, mayusculas, espacios"]
    NM --> CL{"classify: texto de Dropi"}
    CL -->|"estado de TuyOS"| ST["set_status con el motivo Dropi"]
    CL -->|"informativo"| KS["el estado no cambia"]
    CL -->|"desconocido"| UK["el estado no cambia y el evento dropi_status queda marcado unknown"]
    APL --> CS{"estado cerrado: delivered, returned o test"}
    CS -->|"si"| HI["solo se agrega el evento dropi_status"]
    ST --> NT["avisos: despachado, sale a reparto, novedad, oficina"]
    NT -->|"SYNC_AUTO_NOTICES activo"| JB["send_auto_notice por job_id"]
    NT -->|"apagado"| NO["no se avisa al cliente"]
```

- `normalize` y `classify` son `backend/app/services/dropi_status.py:normalize` y `backend/app/services/dropi_status.py:classify`: una tabla exacta sobre el texto normalizado, con las variantes que el feed de Dropi devuelve con la codificación rota (`tests/test_dropi_status.py::test_broken_encoding_variants`).
- Un texto desconocido o informativo no mueve el pedido; los desconocidos quedan marcados en el historial para añadirlos a la tabla (`tests/test_dropi_sync.py::test_unknown_text_keeps_state_and_flags_the_event`).
- Los avisos salen una vez por cambio (`tests/test_dropi_sync.py::test_incident_notice_once_per_change`) y, desde la sincronización, solo si `SYNC_AUTO_NOTICES` está activo (la demo lo activa) (`tests/test_dropi_sync.py::test_sync_notices_only_when_flag_is_on`).

## 5. Errores y alertas

**Errores tipados** (`backend/app/services/dropi_errors.py`, sin dependencias de la aplicación):

| Clase | Significado | Tratamiento |
|---|---|---|
| `DropiError` | Base común. | |
| `DropiUnavailable` | Transitorio: red, tiempo agotado, 5xx. | Reintentable. |
| `DropiAuthError` (hereda de `DropiUnavailable`) | Sesión de Dropi rechazada (401). | No consume intentos; dispara alerta. |
| `DropiRejected(message, detail)` | Dropi respondió con error (`is_error` o error JSON-RPC). | No se reintenta; pasa a revisión. |

`safe_error()` limpia todo texto que llega a eventos y registros: colapsa espacios, enmascara números largos (`•••1234`), correos y tokens `Bearer`, y recorta a 500 caracteres.

**Sesión MCP** (`dropi_mcp.py`): `DropiMcpError(kind)` distingue `auth`, `timeout`, `network` y `rejected`. Un error JSON-RPC del servidor (código, mensaje y datos) se conserva como `rejected` con el detalle completo, sin segundo intento.

**Despacho con reintento controlado** (`backend/app/worker.py:dispatch_confirmed`): hasta 3 intentos por pedido (`CREATE_MAX_ATTEMPTS`), con esperas de 2 y 10 minutos (`CREATE_BACKOFF`); antes de cada intento se vuelve a ejecutar `list_orders` por si el anterior sí creó el pedido. Un transitorio agotado o un rechazo dejan el pedido en `exception` con `dropi_create_failed` (tipo, intentos, detalle). Un fallo de sesión deja el pedido `confirmed` y registra `dropi_auth_failed` una sola vez.

**Riesgo:** si `quote_shipping` falla con un error de Dropi, R4 se omite y el veredicto lleva una advertencia (`risk_warning` en el historial); R3 sigue evaluándose (`tests/test_risk_dispatch.py::test_quote_failure_still_applies_r3`). Si falla la consulta de la huella, R3 se omite con la advertencia «R3 sin verificar» y el campo `fingerprint_error`; un comprador sin historial no genera advertencia (`tests/test_risk_dispatch.py::test_fingerprint_failure_leaves_an_r3_warning`, `tests/test_risk_dispatch.py::test_no_fingerprint_history_is_not_a_warning`). «Ninguna transportadora cubre el destino» (respuesta válida sin filas utilizables) sí bloquea.

**Alertas de integración** (`backend/app/services/alerts.py`): si la sesión de Dropi se cae (refresco de OAuth fallido o 401), se guarda la alerta `dropi` en `settings` y se envía un push («Dropi desconectado»), como máximo cada 6 horas. `GET /api/integrations/alerts` la expone y el panel muestra un banner con «Reconectar». La alerta se limpia al reconectar, al probar la conexión con éxito o cuando una llamada vuelve a salir bien.

## 6. Stock, métricas, transportadoras y salida con IP fija

Cuatro capacidades que no son del flujo de un pedido sino del negocio: cuánto stock queda, cuánto se gana de verdad, qué transportadora entrega mejor y que la salida hacia Dropi no se caiga. Las definiciones y los umbrales (para quien evalúa) están en el [README](../README.md#6-reglas-de-negocio); aquí está cómo se arman.

### 6.1 Termómetro de stock

```mermaid
flowchart LR
    CR["Cron stock_snapshot cada 3 h"] --> TS["take_snapshot"]
    TS -->|"list_products con get_stock"| D["MCP de Dropi"]
    TS --> SN[("stock_snapshots")]
    OR[("orders")] --> AS
    SN --> AS["assess"]
    AS -->|"GET /api/stock, ver_stock"| UI["Página Stock, tarjeta en Hoy, agentes"]
    AS --> NC["notify_changes"]
    NC -->|"solo si cambia el nivel"| PU["Web Push"]
    NC --- ST[("settings: stock_levels")]
```

- `take_snapshot` (`backend/app/services/stock.py:take_snapshot`) pregunta primero a Dropi y, si falla, no escribe nada. Por cada producto de `DROPI_PRODUCT_MAP` guarda una fila con el total (`variation_id` nulo) y, en los productos de `DROPI_VARIABLE_KEYS`, una por variación. Borra las lecturas de más de `STOCK_KEEP_DAYS` días.
- `assess` (`backend/app/services/stock.py:assess`) no llama a Dropi: lee las lecturas guardadas y los pedidos propios. Velocidad = la mayor entre la caída del stock del proveedor por día (solo bajadas entre lecturas; las subidas son reposiciones; sin 24 horas de datos no hay) y las ventas propias por día en `STOCK_WINDOW_DAYS`. Días = (stock − unidades de pedidos propios que aún no están en Dropi) ÷ velocidad. De ahí salen la fecha de agotamiento (Bogotá), el nivel (agotado, crítico, riesgo, atento, sano o sin datos), la acción y la última reposición.
- Un pedido cuenta como pendiente si está en recibido, validado, falta información, esperando confirmación o confirmado y todavía no tiene id de Dropi; los cancelados y de prueba no cuentan como venta. Una línea sin producto en el mapa se omite sin esconder el resto del pedido.
- `notify_changes` guarda el último nivel de cada producto en la fila `stock_levels` de `settings` y envía un push (URL `/stock`) solo cuando el nivel cambia a riesgo, crítico o agotado, o cuando se recupera a sano o atento.
- Consumidores: `GET /api/stock` y `POST /api/stock/refresh` (`backend/app/api/stock.py`), la herramienta `ver_stock` del servidor MCP de agentes, la página Stock y la tarjeta «Stock» de Hoy (solo si hay productos en riesgo o peor). Tests: `tests/test_stock.py::test_api_returns_the_contract`, `tests/test_stock.py::test_job_and_cron_are_registered`.

Tabla `stock_snapshots` (`backend/app/models.py:StockSnapshot`, migración `0006_stock_snapshots.py`): `product_key`, `dropi_product_id`, `variation_id` (nulo = total del producto), `label`, `stock` y `taken_at`, con índice por producto, variación y hora.

### 6.2 Métricas y Meta

```mermaid
flowchart LR
    CR2["Cron sync_meta_insights cada hora"] --> SY["meta_ads.sync"]
    SY -->|"GET insights, nivel campaña y día, ads_read"| MA["Meta Marketing API"]
    SY --> AD[("ad_spend_daily")]
    SY --- MS[("settings: meta_synced_at")]
    SH[("orders: ventas de Shopify")] --> CO
    ST2[("orders.status: resultado de Dropi")] --> CO
    RK[("order_events: risk_assessed, flete")] --> CO
    AD --> CO["metrics.compute"]
    CA[("settings: campaign_products")] --> CO
    CO -->|"GET /api/metrics, ver_metricas"| UI2["Página Métricas, tarjeta en Hoy, agentes"]
```

- **Meta** (`backend/app/services/meta_ads.py`): `fetch_insights` lee `/{cuenta}/insights` a nivel de campaña, un registro por campaña y día, y sigue `paging.next` (solo si el dominio es `graph.facebook.com`, con un tope de páginas). El gasto llega como texto decimal en pesos y se guarda entero; las compras, el inicio de pago y las vistas de la página salen de `actions` (primero el evento del pixel, luego el genérico). `sync` reescribe los últimos `META_SYNC_DAYS` días (Meta corrige cifras recientes) o 90 la primera vez, y guarda `meta_synced_at`. Si Meta falla, no se escribe nada. El token solo viaja a `graph.facebook.com`, nunca se escribe en un error ni en los registros HTTP y solo hace falta el permiso `ads_read`.
- **Motor** (`backend/app/services/metrics.py`): `compute` toma los pedidos del período, los convierte en líneas por producto (`split_order`, que reparte ingreso y flete por precio × cantidad en pesos enteros que suman exacto), calcula el margen de cada línea (`line_economics`: costo de `DROPI_PRODUCT_COST`, luego el del catálogo; flete de la última evaluación `risk_assessed` del pedido o `METRICS_DEFAULT_FREIGHT`; comisión `DROPI_COMMISSION_PCT`) y reúne el gasto de cada campaña con `campaign_key` (manual > alias > sin asignar, y «ignore»). `aggregate` produce las métricas de un producto o del total y `verdict` el veredicto. Cada estado del pedido pertenece a un grupo (cancelado, prueba, antes de despachar, en camino, devuelto, entregado); un test comprueba que ninguno quede sin grupo (`tests/test_metrics.py::test_every_order_status_is_in_a_bucket`).
- **Resultado de Dropi:** no hay una llamada nueva a Dropi: el estado del pedido ya lo copia `sync_statuses` cada 15 minutos (`dropi_synced_at` en la respuesta es la fecha de esa sincronización).
- **API** (`backend/app/api/metrics.py`): `GET /api/metrics?from&to` (por defecto los últimos 7 días con hoy), `PUT /api/metrics/campaigns/{campaign_id}` (asigna un producto, «ignore» o null para volver a la coincidencia automática; 422 si el producto no existe) y `POST /api/metrics/sync` (encola `sync_meta_insights`, uno por minuto). La respuesta trae `totals`, `products` con veredicto, `campaigns`, `daily`, `unassigned`, `data_quality` con advertencias y `sources` con la frescura de cada fuente.
- **Salud:** el chequeo `meta_ads` de `check_health` está en verde con una sincronización de menos de 3 horas, amarillo si falta el token o aún no sincronizó, y rojo si la última pasó de 3 horas (`backend/app/services/health.py:_meta_ads`). El trabajo `sync_meta_insights` levanta la alerta `meta` si falla y la limpia al tener éxito.

Tabla `ad_spend_daily` (`backend/app/models.py:AdSpendDaily`, migración `0007_ad_spend_daily.py`): una fila por `(day, campaign_id)` (clave única) con `campaign_name`, `spend` (COP), `impressions`, `reach`, `clicks`, `link_clicks`, `landing_views`, `checkouts`, `meta_purchases`, `meta_purchase_value` y `synced_at`. El alcance sumado entre días cuenta dos veces a quien vio el anuncio en días distintos: es aproximado, y la respuesta lo avisa en `notes`.

Filas de `settings` que usa este módulo: `campaign_products` (asignaciones manuales), `meta_synced_at`, `last_status_sync` (última sincronización de Dropi) y `stock_levels` (el último nivel avisado por producto).

### 6.3 Estudio y elección de transportadoras

```mermaid
flowchart LR
    CR["Cron sync_carrier_history 04:10"] --> SY["carriers.sync_history"]
    SY -->|"list_orders (ventanas de 90 días, start)"| DM["MCP de Dropi"]
    SY --> CO[("carrier_outcomes")]
    TU[("orders + eventos")] -->|"novedad, oficina, flete, departamento"| SY
    CO --> SC["build_scores (cerrados por ciudad, depto., país)"]
    SC --> CS["cached_scores (10 min)"]
    CS --> PC["risk.pick_carrier -> rank_quotes"]
    QS["quote_shipping"] --> PC
    PC --> EV["evento carrier_choice + R7 con la p de la transportadora"]
    CO --> RP["GET /api/carriers"]
```

- **Datos** (`backend/app/models.py:CarrierOutcome`, migración `0008_carrier_outcomes.py`): una fila por pedido de Dropi (`dropi_order_id` es la clave) con la transportadora y la ciudad normalizadas (`carriers.normalize_carrier`, `carriers.normalize_place`: una sola función para todo), `department` (del pedido de TuyOS con el mismo id de Dropi, o de otro pedido de TuyOS de la misma ciudad; si no, nulo), `status_bucket` (entregado, devuelto, en camino, cancelado u otro, con `dropi_status.classify`), `had_novelty`, `went_to_office`, `freight`, `closed_at`, `source` (`dropi` o `tuyos`) y `updated_at`. La sincronización es un upsert, así que repetirla no cambia nada; una bandera de novedad u oficina, una vez vista, se queda.
- **Lectura de Dropi:** solo por el MCP (`McpDropi.order_history`): `list_orders` con `from`/`until` en ventanas de 89 días y páginas de 100 (`result_number`, `start`). Un error de herramienta nunca se lee como «sin pedidos».
- **Elección** (`backend/app/services/carriers.py:rank_quotes`, pura): p suavizada de cada cotización para la ciudad y el departamento del pedido (ciudad → departamento → país → `DEFAULT_DELIVERY_PROBABILITY`, con `CARRIER_PRIOR_STRENGTH`), valor esperado y orden según `CARRIER_POLICY`. `risk.pick_carrier` mantiene su firma: sin `scores` (sin historial, o no se pudieron leer) elige la más barata como siempre. La recogida en oficina manda primero. Tanto `assess` como `choose_carrier` (despacho) dejan el evento `carrier_choice` (política, elegida, más barata, cotizaciones con p, nivel, muestra, valor esperado y el motivo en español); el detalle del pedido lo expone como `carrier_choice`.
- **Semáforo:** si el comprador no tiene huella usable, R7 usa la p suavizada de la transportadora elegida en vez de `DEFAULT_DELIVERY_PROBABILITY` (`profit.p_source = "transportadora"`).
- **API** (`backend/app/api/carriers.py`): `GET /api/carriers?days=180` (ranking y mejor por departamento), `GET /api/carriers/suggest?city&department&total&products` (cotiza por el MCP y ordena: simulador) y `POST /api/carriers/sync` (encola `sync_carrier_history`, uno por minuto). Herramienta de agente `ver_transportadoras`. El agente proactivo Duet usa además `pendientes`, `brief_diario` y `reintentar` (ver arriba).
- **Demo:** `demo_seed.seed_carrier_history` pone ~290 pedidos antiguos en la cuenta de Dropi simulada (4 transportadoras con tasas distintas por ciudad y una con 3 pedidos) y los lee con la sincronización real.

Tabla `carrier_outcomes`: `dropi_order_id` (PK), `carrier`, `city`, `department`, `status_bucket`, `dropi_status`, `created_at`, `closed_at`, `had_novelty`, `went_to_office`, `freight`, `source`, `updated_at`; índices por transportadora y por fecha. Fila de `settings`: `carrier_synced_at`.

### 6.4 Salida con IP fija (egress)

Dropi puede exigir que las llamadas salgan de una IP conocida. El servicio `egress` (perfil de Compose, opcional) es un proxy SOCKS en el puerto 1080 que sale por un túnel SSH a un VPS, y las llamadas que usan `DROPI_PROXY` (el cliente heredado de la API de Integraciones y sus comandos de línea) pasan por él. El MCP de Dropi se conecta directo. El puerto no se publica en la máquina.

- **Imagen:** `scripts/egress.Dockerfile` parte de Alpine con `openssh-client` ya instalado; un reinicio no necesita internet para instalar nada.
- **Bucle:** `scripts/egress-loop.sh` no termina nunca. Si el túnel cae (sin red tras un reinicio, VPS reiniciado, cambio de Wi-Fi) espera y reconecta; un túnel que vivió más de un minuto reintenta a los 5 s y los fallos rápidos duplican la espera hasta 60 s. Usa `ServerAliveInterval` para detectar un túnel muerto y `ExitOnForwardFailure` para no quedarse sin puerto.
- **Healthcheck:** `docker-compose.yml` comprueba cada 30 s que el puerto 1080 acepte conexiones.
- **Por qué:** tras un reinicio sin red, la versión anterior instalaba `openssh-client` al arrancar, fallaba, terminaba y entraba en bucle de caídas; mientras el contenedor caía en bucle, la API perdía la resolución del nombre `egress`. Ahora el contenedor sigue vivo, el nombre sigue resolviendo y un túnel caído se ve como un error corto de Dropi que se cura solo. No hay test automatizado. La clave SSH se monta de solo lectura y la huella del VPS se guarda en el volumen `egress_known_hosts`.

## 7. Modo demo

`DEMO_MODE=true` ejecuta el mismo código de producción con simuladores por debajo:

- **P1, producción intacta:** con `demo_mode=false` no cambia ninguna ruta, trabajo ni texto; `/api/demo/*` responde 404.
- **P2, mismo código, simulador por debajo:** Dropi se simula en la capa de sesión MCP (mismas herramientas y texto TOON, pasando por `parse_toon` y `McpDropi`) y WhatsApp en el envío (`DemoWhatsApp`). Las reglas, el riesgo, el despacho, la sincronización y los avisos son los reales; el estado de los pedidos nunca se escribe a mano.
- **P3, nada sale de la máquina:** WhatsApp siempre es simulado (aunque haya token), no se llama a Shopify y `create_order` nunca llega al Dropi real. Con un MCP real conectado, la demo es híbrida: ciudades, transportadoras y fletes reales; pedidos demo simulados.
- **P4, datos ficticios:** teléfonos `3000000xxx`, nombres inventados, ids de Shopify y de Dropi en rangos reservados (ids de Dropi de la demo desde `900000000`).

El estado del simulador vive en la fila `demo_dropi` de `settings` (la API y el worker son procesos distintos). El panel «Demo» (`/api/demo/*`) conduce el flujo con un guion de 8 pasos y escenarios (normal, cliente riesgoso, datos faltantes, pedido que Shopify ya subió). La semilla de la demo también deja 7 días de lecturas de stock (con productos en distintos niveles y uno con variaciones) y 14 días de gasto de Meta (con una campaña sin producto), para que las páginas Stock y Métricas se vean completas sin cuentas externas; el simulador de Dropi contesta `list_products` con stock.

## 8. Seguridad

- **Secretos solo en `.env`**, nunca en código, registros ni eventos. `.env` está en `.gitignore`; el repositorio incluye únicamente `.env.example` y `.env.demo.example`, sin valores.
- **Tokens OAuth de Dropi** en la tabla `settings` (no en el `.env`); `safe_error` evita que lleguen a eventos o mensajes de error.
- **Firmas HMAC:** los webhooks de Shopify (`SHOPIFY_WEBHOOK_SECRET`) y WhatsApp (`WHATSAPP_APP_SECRET`, cabecera `X-Hub-Signature-256`) se verifican antes de procesarse; el webhook de Dropi lleva un secreto en la URL (`DROPI_WEBHOOK_SECRET`) y está apagado si queda vacío.
- **Panel** protegido por `ADMIN_PASSWORD` y `SECRET_KEY`; sin ambos la API del panel queda bloqueada. El endpoint de agentes exige `AGENT_TOKEN` en la ruta y está apagado si queda vacío.
- **Meta con el mínimo privilegio:** `META_ADS_TOKEN` es de un usuario del sistema con solo `ads_read`; TuyOS únicamente lee insights, envía el token solo a `graph.facebook.com` y lo enmascara en errores y en los registros HTTP (`tests/test_meta_ads.py::test_token_is_masked_in_the_http_logs`).
- **Túnel egress:** la clave SSH se monta de solo lectura y el puerto SOCKS no se publica en el host; solo lo alcanzan los otros contenedores de Compose.
- **Puertos en 127.0.0.1:** la API (8000) y el panel (8080) solo escuchan en la máquina local; a internet se sale únicamente por el túnel opcional (perfil `tunnel`).
- **IA con límites:** el asistente no despacha nada dudoso; crear o cancelar pedidos sigue las reglas de riesgo, y las acciones sensibles de los agentes (avisos, cambios de estado, ediciones) solo se ejecutan por orden expresa del dueño.
