# Arquitectura de TuyOS

Este documento describe los componentes, el ciclo de estados del pedido, la capa de Dropi, el manejo de errores y el modo demo. Las rutas de archivos son relativas a `backend/`.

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
    WK -->|"mensajes y herramientas"| CL["Claude: asistente"]
    CL --> MCP
    AG["Agentes de IA"] -->|"/agent/token/mcp"| API
    API -.->|"Web Push"| OWN["Dueño"]
    WK -.->|"Web Push"| OWN
```

| Proceso | Qué hace |
|---|---|
| `api` (`app/main.py`) | Recibe los webhooks (Shopify, WhatsApp, Dropi), sirve la API del panel (`/api/...`), el servidor MCP de TuyOS para agentes (`/agent/<AGENT_TOKEN>/mcp`, `app/agent_mcp.py`) y, en modo demo, `/api/demo/*`. Aplica las migraciones de Alembic al arrancar. |
| `worker` (`app/worker.py`, arq) | Ejecuta los trabajos encolados (validar pedido, pedir datos, enviar confirmación, recordatorios, responder al cliente) y los crons de la tabla siguiente. |
| `web` | Panel Angular (PWA) y proxy inverso: `/api` y `/webhooks` van a la API, el resto es la aplicación. |
| `db` / `redis` | Postgres (pedidos, eventos, mensajes, `settings`) y cola de trabajos. |

Crons del worker (`WorkerSettings.cron_jobs`):

| Trabajo | Frecuencia | Función |
|---|---|---|
| `dispatch_confirmed` | cada minuto | Busca en Dropi y crea los pedidos confirmados; revisa los que esperan confirmación en Dropi. |
| `sync_statuses` | cada 15 minutos | Copia a TuyOS el estado de Dropi de cada pedido abierto (`get_order`). |
| `sweep_shipments` | 08:00 y 19:30 (hora de Bogotá) | Barrido de envíos detenidos y pedidos sin guía; avisa del saldo cuando el cliente de Dropi lo permite (con el MCP no hay herramienta de saldo). |
| `push_attention` | cada minuto | Notificación Web Push de lo que requiere decisión del dueño. |

## 2. Ciclo de estados del pedido

Los estados son `OrderStatus` en `app/models.py`. Las transiciones salen de `app/worker.py`, `app/services/review.py`, `app/services/conversations.py` y `app/services/shipments.py` (`apply_shipment`, la única tabla que traduce estados de Dropi).

```mermaid
stateDiagram-v2
    [*] --> received: webhook de Shopify
    received --> test: etiqueta de prueba (R12)
    received --> validated: pasa R1, R2 y R5
    received --> needs_info: falta ciudad o datos (R2, R5)
    received --> exception: zona bloqueada (R1)
    needs_info --> validated: el cliente completa los datos
    validated --> awaiting_confirmation: pasa R3 y R4, se envía el WhatsApp
    validated --> exception: R3 o R4 bloquean
    awaiting_confirmation --> confirmed: el cliente confirma
    awaiting_confirmation --> cancelled: el cliente cancela
    awaiting_confirmation --> exception: sin respuesta tras 2 recordatorios
    confirmed --> awaiting_guide: creado en Dropi (PENDIENTE)
    confirmed --> dispatched: Dropi ya tiene guía
    confirmed --> exception: duplicado o rechazo de Dropi
    awaiting_guide --> dispatched: GUIA GENERADA
    dispatched --> in_transit
    in_transit --> at_office
    in_transit --> incident: novedad
    incident --> in_transit: novedad solucionada
    in_transit --> delivered
    at_office --> delivered
    in_transit --> returning
    incident --> returning
    at_office --> returning
    returning --> returned
    delivered --> [*]
    returned --> [*]
    cancelled --> [*]
    test --> [*]
    exception --> validated: revisión del dueño
    exception --> cancelled: el dueño cancela
```

Un pedido `confirmed` cuyo pedido en Dropi sigue en `PENDIENTE CONFIRMACION` conserva el estado y lleva el motivo «Confirmar en Dropi: pedido N»; aparece en «Requiere tu decisión». Los estados finales (`delivered`, `returned`, `test`) no se sobrescriben: los cambios posteriores de Dropi solo quedan en el historial.

## 3. Capa de Dropi

`get_dropi()` (`app/services/dropi.py`) elige el cliente según la configuración:

| Condición | Cliente | Notas |
|---|---|---|
| `DEMO_MODE=true` | `DemoDropi` | Simulador sobre la misma capa MCP; con MCP real conectado funciona en modo híbrido. |
| Dropi MCP conectado (OAuth o `DROPI_MCP_TOKEN`) | `McpDropi` | Camino normal: `app/services/dropi_mcp.py`. |
| `DROPI_INTEGRATION_KEY` | `HttpDropi` (cliente heredado) | API de Integraciones, para sandbox. Hogar de `DropiError` y de los comandos `dropi-token`, `dropi-probe` y `dropi-test-order`. |
| Ninguno | `NullDropi` | Dropi desactivado: no se crea ni consulta nada. |

Detalles de `McpDropi` / `DropiMcpSession`:

- **Transporte:** streamable HTTP contra `DROPI_MCP_URL`, con token OAuth guardado en la tabla `settings` (login desde Integraciones) o token estático como alternativa.
- **Parser TOON:** las herramientas devuelven texto `clave: valor` con tablas `nombre[N]{col,col}:`; `parse_toon` lo convierte en estructuras. Si el servidor devuelve `structuredContent`, se prefiere.
- **Traza `tool_call`:** cada llamada deja un evento en el pedido con herramienta, argumentos sin datos largos (el teléfono se reduce a sus últimos 4 dígitos), resumen en español (máx. 140 caracteres), `ok` y milisegundos. Si falló, incluye `error` (sin teléfonos, correos ni tokens). El panel los muestra en el historial.
- **Cotización:** `quote_shipping` resuelve la ciudad (`search_cities`, `list_departments`) y las transportadoras (`list_carriers`); solo cuentan las filas con costo y sin error.

## 4. Anti-duplicados

Shopify puede subir el pedido a Dropi por su cuenta (queda en `PENDIENTE CONFIRMACION`), así que crear a ciegas duplicaría. `dispatch_confirmed` (`app/worker.py`), por cada pedido confirmado y sin id de Dropi:

1. Llama a `list_orders` (`McpDropi.find_orders`) con el teléfono y el nombre del cliente. Si la llamada falla, **no crea** y reintenta al minuto siguiente.
2. Si hay pedidos vivos del cliente, vincula el primero que no pertenezca a otro pedido de TuyOS (`_linked_ids`) y emite `dropi_linked`. Si todos ya están vinculados a otro pedido pasa a `exception` («posible duplicado de #N»); si solo hay cancelados, también.
3. Solo si no existe nada, arma la solicitud (`build_request`) y llama a `create_order`.
4. Si el pedido vinculado sigue en `PENDIENTE CONFIRMACION`, `_recheck_pending` lo vuelve a consultar cada minuto con `get_order` hasta que el dueño lo confirme en Dropi.

## 5. Errores y alertas

**Errores tipados** (`app/services/dropi_errors.py`, sin dependencias de la aplicación):

| Clase | Significado | Tratamiento |
|---|---|---|
| `DropiError` | Base común. | |
| `DropiUnavailable` | Transitorio: red, tiempo agotado, 5xx. | Reintentable. |
| `DropiAuthError` (hereda de `DropiUnavailable`) | Sesión de Dropi rechazada (401). | No consume intentos; dispara alerta. |
| `DropiRejected(message, detail)` | Dropi respondió con error (`is_error` o error JSON-RPC). | No se reintenta; pasa a revisión. |

`safe_error()` limpia todo texto que llega a eventos y registros: colapsa espacios, enmascara números largos (`•••1234`), correos y tokens `Bearer`, y recorta a 500 caracteres.

**Sesión MCP** (`dropi_mcp.py`): `DropiMcpError(kind)` distingue `auth`, `timeout`, `network` y `rejected`. Un error JSON-RPC del servidor (código, mensaje y datos) se conserva como `rejected` con el detalle completo, sin segundo intento.

**Despacho con reintento controlado** (`worker.dispatch_confirmed`): hasta 3 intentos por pedido, con esperas de 2 y 10 minutos; antes de cada intento se vuelve a ejecutar `list_orders` por si el anterior sí creó el pedido. Un transitorio agotado o un rechazo dejan el pedido en `exception` con `dropi_create_failed` (tipo, intentos, detalle). Un fallo de sesión deja el pedido `confirmed` y registra `dropi_auth_failed` una sola vez.

**Riesgo:** si `quote_shipping` falla con un error de Dropi, R4 se omite y el veredicto lleva una advertencia (`risk_warning` en el historial); R3 sigue evaluándose. «Ninguna transportadora cubre el destino» (respuesta válida sin filas utilizables) sí bloquea.

**Alertas de integración** (`app/services/alerts.py`): si la sesión de Dropi se cae (refresco de OAuth fallido o 401), se guarda la alerta `dropi` en `settings` y se envía un push («Dropi desconectado»), como máximo cada 6 horas. `GET /api/integrations/alerts` la expone y el panel muestra un banner con «Reconectar». La alerta se limpia al reconectar, al probar la conexión con éxito o cuando una llamada vuelve a salir bien.

## 6. Modo demo

`DEMO_MODE=true` ejecuta el mismo código de producción con simuladores por debajo:

- **P1, producción intacta:** con `demo_mode=false` no cambia ninguna ruta, trabajo ni texto; `/api/demo/*` responde 404.
- **P2, mismo código, simulador por debajo:** Dropi se simula en la capa de sesión MCP (mismas herramientas y texto TOON, pasando por `parse_toon` y `McpDropi`) y WhatsApp en el envío (`DemoWhatsApp`). Las reglas, el riesgo, el despacho, la sincronización y los avisos son los reales; el estado de los pedidos nunca se escribe a mano.
- **P3, nada sale de la máquina:** WhatsApp siempre es simulado (aunque haya token), no se llama a Shopify y `create_order` nunca llega al Dropi real. Con un MCP real conectado, la demo es híbrida: ciudades, transportadoras y fletes reales; pedidos demo simulados.
- **P4, datos ficticios:** teléfonos `3000000xxx`, nombres inventados, ids de Shopify y de Dropi en rangos reservados (ids de Dropi de la demo desde `900000000`).

El estado del simulador vive en la fila `demo_dropi` de `settings` (la API y el worker son procesos distintos). El panel «Demo» (`/api/demo/*`) conduce el flujo con un guion de 8 pasos y escenarios (normal, cliente riesgoso, datos faltantes, pedido que Shopify ya subió).

## 7. Seguridad

- **Secretos solo en `.env`**, nunca en código, registros ni eventos. `.env` está en `.gitignore`; el repositorio incluye únicamente `.env.example` y `.env.demo.example`, sin valores.
- **Tokens OAuth de Dropi** en la tabla `settings` (no en el `.env`); `safe_error` evita que lleguen a eventos o mensajes de error.
- **Firmas HMAC:** los webhooks de Shopify (`SHOPIFY_WEBHOOK_SECRET`) y WhatsApp (`WHATSAPP_APP_SECRET`, cabecera `X-Hub-Signature-256`) se verifican antes de procesarse; el webhook de Dropi lleva un secreto en la URL (`DROPI_WEBHOOK_SECRET`) y está apagado si queda vacío.
- **Panel** protegido por `ADMIN_PASSWORD` y `SECRET_KEY`; sin ambos la API del panel queda bloqueada. El endpoint de agentes exige `AGENT_TOKEN` en la ruta y está apagado si queda vacío.
- **Puertos en 127.0.0.1:** la API (8000) y el panel (8080) solo escuchan en la máquina local; a internet se sale únicamente por el túnel opcional (perfil `tunnel`).
- **IA con límites:** el asistente no despacha nada dudoso; crear o cancelar pedidos sigue las reglas de riesgo, y las acciones sensibles de los agentes (avisos, cambios de estado, ediciones) solo se ejecutan por orden expresa del dueño.
