# Pruebas

Este documento explica cómo correr las pruebas del backend, con qué dobles corren sin red ni secretos y qué escenarios cubre cada archivo. Los números salen de `pytest --collect-only` y los comprueba `make verify`.

## Resumen

- <!-- metric:tests_collected -->1091<!-- /metric --> casos recolectados en <!-- metric:test_files -->57<!-- /metric --> archivos de `backend/tests/`.
- <!-- metric:classifier_cases -->188<!-- /metric --> de esos casos son un solo test parametrizado (`tests/test_dropi_status.py::test_every_dropi_status_is_classified_or_informational`): uno por cada línea del fixture `backend/tests/fixtures/dropi_statuses.txt`, que son los textos de estado reales de Dropi. No son 188 escenarios distintos: es una sola comprobación repetida sobre cada texto.
- Los tests no usan red ni secretos. La base es SQLite en memoria; en producción es Postgres.
- Frontend: <!-- metric:frontend_spec_files -->0<!-- /metric --> archivos de prueba. El frontend solo se comprueba compilando (`make build`).

## Cómo correrlas

Desde la raíz del repositorio:

```bash
make test     # pruebas del backend
make lint     # ruff check app tests
make verify   # documentos: rutas, símbolos, ids de test, métricas
```

Sin `make`, desde `backend/` (Python 3.12 o superior):

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q
ruff check app tests
```

Para un archivo, un test o un grupo:

```bash
pytest tests/test_dispatch_mcp.py -q
pytest tests/test_risk_dispatch.py -q -k "r3 or r4"
pytest --collect-only -q
```

`asyncio_mode = "auto"` está activado en `backend/pyproject.toml`: los tests `async def` no necesitan decorador.

## Dobles de prueba

| Doble | Qué reemplaza | Dónde |
|---|---|---|
| Base SQLite en memoria con `StaticPool` | Postgres | `backend/tests/conftest.py:session_factory` |
| Cliente HTTP sobre la app con la sesión y la cola sustituidas | El servidor y Redis | `backend/tests/conftest.py:client` |
| `FakeQueue` | La cola arq: registra `(función, argumentos, job_id)` y el retraso pedido | `backend/tests/conftest.py:FakeQueue` |
| Token de sesión del panel | El inicio de sesión | `backend/tests/conftest.py:auth` |
| Firma de webhooks | Shopify y WhatsApp | `backend/tests/conftest.py:signed` |
| Conector MCP falso (`set_connector`) | La conexión al MCP de Dropi: se inyecta una función que devuelve respuestas de prueba | `backend/app/services/dropi_mcp.py:set_connector` |
| `FakeDropi` y `LookupDropi` | El cliente de Dropi, para probar reglas y despacho sin pasar por el parser TOON | `backend/tests/test_risk_dispatch.py:FakeDropi`, `backend/tests/test_dispatch_mcp.py:LookupDropi` |
| `demo_env` | El entorno del modo demo, sin secretos y con el MCP real desconectado: si algo lo llama, el test falla | `backend/tests/demo_support.py:demo_env` |

Por qué hay dos niveles para Dropi: los tests de `test_dropi_mcp.py` y `test_mcp_errors.py` pasan por el conector falso y ejercitan el cliente real (`McpDropi`) y el parser; los de reglas y despacho usan `FakeDropi` para forzar errores concretos (timeout, rechazo, sesión caída).

Lo que estas pruebas no demuestran: que el MCP real de Dropi conteste igual que los fixtures, que Postgres se comporte igual que SQLite (por ejemplo el bloqueo de fila de `send_confirmation`) ni que Redis deduplique los `job_id` (la cola falsa solo los registra).

## Archivos y escenarios

La tabla lista todos los archivos recolectados; `make verify` la compara con `pytest --collect-only`.

| Archivo | Casos | Escenarios |
|---|---|---|
| `tests/test_ack.py` | 4 | El acuse de confirmación se encola una sola vez; un texto libre no lo envía. |
| `tests/test_agent_orders.py` | 8 | Acciones de agentes sobre pedidos: aviso una sola vez, solo plantillas del dueño, cancelar solo antes del envío, no tocar pedidos despachados, ediciones. |
| `tests/test_agent_duet.py` | 13 | Agente proactivo Duet: `pendientes` (prioridad, orden y memoria de lo ya reportado), `reintentar` (Dropi, mensaje y confirmación como el panel, firmado por el agente, sin tocar pedidos despachados) y `brief_diario`. |
| `tests/test_assistant.py` | 18 | Asistente de chat: respuesta a texto libre, datos completados, confirmación por texto, cancelación pasa a una persona, tope de 6 rondas, texto de respaldo. |
| `tests/test_assistant_tools.py` | 17 | Herramientas del asistente: cotizar, estado del envío, confirmar con reglas de riesgo, pasar a humano, herramientas de Dropi solo con el MCP conectado; un «sí» con cancelar, devolver, cambiar o un número no confirma. |
| `tests/test_auth.py` | 4 | Token firmado y manipulado, rutas protegidas, inicio de sesión correcto e incorrecto. |
| `tests/test_board.py` | 5 | Tablero de tareas y servidor MCP de agentes: flujo con puerta de aprobación, nombre obligatorio, endpoint oculto sin token. |
| `tests/test_backup_health.py` | 6 | Respaldo diario: verde si el último respaldo salió bien hace menos de 26 h, amarillo sin respaldos o viejo, rojo si falló o tiene más de 50 h; alerta con clave propia. |
| `tests/test_carrier_trace.py` | 3 | La cotización con que se elige la transportadora al despachar queda en el historial MCP (éxito y error) y no se repiten trazas idénticas. |
| `tests/test_carriers.py` | 80 | Estudio de transportadoras: normalización de nombres y lugares, encogimiento beta con números calculados a mano, caída ciudad → departamento → país → referencia, una muestra pequeña que no le gana a una grande, políticas `entrega`, `ganancia` y `barata`, ventana de empate, nunca valor esperado negativo si otra lo tiene positivo, transportadora desconocida, reglas de oficina, `pick_carrier` sin historial igual que antes, evento `carrier_choice`, p de la transportadora en R7, métricas por transportadora, sincronización (upsert, ventanas, vínculo con pedidos de TuyOS, error sin escribir), paginación del MCP, trabajo del worker, API, herramienta de agente y semilla de la demo. |
| `tests/test_city_check.py` | 7 | Ciudad que Dropi no reconoce: se pide el municipio al cliente en vez de confirmar; otra ortografía no bloquea; Dropi caído es solo advertencia; limpieza de "Cali Valle" o "Bogotá D.C." antes de buscar. |
| `tests/test_conversations.py` | 7 | Bandeja de chats: orden por último mensaje, hilo, ventana de 24 horas, envío y fallo (502). |
| `tests/test_demo_api.py` | 14 | API de demo: 404 fuera de demo, login, validaciones, reinicio con y sin pedidos reales, integraciones simuladas e híbridas. |
| `tests/test_demo_config.py` | 3 | Valores por defecto del modo demo y que nunca pisan el `.env`. |
| `tests/test_demo_dropi.py` | 15 | Simulador de Dropi: textos TOON que el parser lee, ids ficticios, creación y consulta con el cliente real, huella segura/riesgosa/ausente, enrutamiento híbrido. |
| `tests/test_demo_flow.py` | 5 | Flujo completo de la demo por la API y escenarios: cliente riesgoso (R3), datos faltantes, pedido que Shopify ya subió; nada llega a Meta ni al Dropi real. |
| `tests/test_demo_scenarios_new.py` | 17 | Escenarios "Funciones nuevas" de la demo: rechazo de Dropi y botón Reintentar, ciudad limpiada y ciudad desconocida, talla y color con `variation_id`, confirmación con palabras naturales, novedad sin respuesta (24 h y 48 h), mensaje sin respuesta, Claude sin crédito y restablecido, tablero sembrado; solo en modo demo. |
| `tests/test_demo_seed.py` | 6 | Semilla de 10 pedidos de demo: idempotente, respeta la bandera, reinicio, se niega con pedidos reales. |
| `tests/test_demo_whatsapp.py` | 4 | WhatsApp simulado: solo en demo, nunca toca la red. |
| `tests/test_dispatch_mcp.py` | 7 | Anti-duplicados del despacho: vincula en vez de crear, crea si no hay nada, la búsqueda fallida nunca crea (excepción o error de herramienta), solo cancelados va al dueño. |
| `tests/test_dropi_alerts.py` | 5 | Alertas de integración: se guarda y notifica una vez, el push se repite a las 6 horas, limpiar, refresco OAuth muerto. |
| `tests/test_dropi_http.py` | 12 | Cliente heredado de la API de Integraciones: cuerpo documentado, errores, cotización, DANE de origen. |
| `tests/test_dropi_mcp.py` | 32 | Cliente MCP: parser TOON de cada herramienta (tablas, objetos anidados y listas de objetos), `structuredContent`, renovación en 401, errores de transporte, ciudad y departamento, cotización, creación, búsqueda por teléfono y nombre. |
| `tests/test_followups.py` | 10 | Seguimiento automático: reenvío de la plantilla de novedad u oficina a las 24 h sin respuesta (una vez, máximo 2), alerta al dueño a las 48 h, se detiene si el cliente responde. |
| `tests/test_dropi_status.py` | 208 | Clasificador de estados: un caso por cada texto real del fixture (188) y las pruebas de normalización, variantes con codificación rota y desconocidos. |
| `tests/test_dropi_sync.py` | 17 | Sincronización de estados y vínculo de pedidos de Dropi: estados cerrados, `PENDIENTE CONFIRMACION`, avisos una vez por cambio, no vincular un pedido de otro. |
| `tests/test_health.py` | 9 | Salud de integraciones: Anthropic sin crédito en rojo y recuperado, alerta una sola vez y se limpia, WhatsApp, Dropi y el endpoint. |
| `tests/test_integrations.py` | 23 | OAuth 2.1 del MCP de Dropi (descubrimiento, registro, PKCE, refresco), endpoints de Integraciones del panel, alertas y prueba de conexión. |
| `tests/test_meta_ads.py` | 14 | Cliente de la API de Meta (Marketing API insights): parámetros de la consulta, paginación, gasto decimal a pesos enteros, acciones de compra, checkout y landing (pixel primero), errores en español, el token nunca en errores ni en los logs, sincronización con respaldo de 90 días y luego 3, sin escribir si Meta falla. |
| `tests/test_metrics.py` | 66 | Módulo de métricas: cada estado de pedido en un grupo, división de pedidos mixtos por línea sin mezclar productos, costo y flete (real o estimado), ganancia real y proyectada y CPA de equilibrio calculados a mano, porcentajes de 0 a 100, cohorte por fecha de Bogotá, asignación de campañas (manual, automática, sin asignar, ignorar), gasto sin asignar restado en el total, divisiones por cero en null, API (contrato, validación del PUT, sincronización), trabajo del worker, salud de Meta, herramienta del agente y semilla de la demo. |
| `tests/test_mcp_errors.py` | 12 | Errores tipados: `safe_error`, jerarquía, error JSON-RPC sin reintento, timeout y red, 401, errores de cotización, huella. |
| `tests/test_mcp_oauth_keepalive.py` | 2 | Durabilidad de la sesión de Dropi: errores transitorios no la desconectan y el margen de renovación es de 10 minutos. |
| `tests/test_notices.py` | 4 | Catálogo y envío manual de avisos de novedad. |
| `tests/test_novelty.py` | 53 | Novedades de entrega: clasificar la respuesta del cliente, acción siguiente, texto de caso CAS, duplicados, API y agentes. |
| `tests/test_openapi_docs.py` | 57 | Cada operación de la API tiene resumen y descripción, y `docs/openapi.json` coincide con la especificación generada. |
| `tests/test_order_actions.py` | 7 | Acciones del dueño: resumen, confirmar (también desde excepción), cancelar, reenviar confirmación, retiro en oficina. |
| `tests/test_order_trace.py` | 2 | Historial MCP: el detalle del pedido trae cada llamada a Dropi con sus datos. |
| `tests/test_product_variations.py` | 5 | Productos con variaciones: el SKU como variación, el total pagado, producto desconocido. |
| `tests/test_push.py` | 6 | Notificaciones Web Push: llaves, una vez por llegada, suscripciones muertas, sin llaves. |
| `tests/test_qa_ingest.py` | 52 | Fallas de ingesta (QA): correcciones del panel y del asistente sobreviven a `orders/updated`, PATCH rechaza pedidos despachados o cerrados y teléfono nulo, entrega de Shopify no se pierde si falla el encolado (recibo borrado y barrido `requeue_received`), cancelación en Shopify, cubeta de `job_id` de Dropi, teléfonos solo móviles colombianos, firmas no ASCII dan 401, límites 422 y cuerpos firmados malformados. |
| `tests/test_qa_worker.py` | 17 | Fallas del worker (QA): envío de WhatsApp con reintento acotado y alerta por 401/190, salud cuenta `whatsapp_send_failed`, un pedido con datos rotos no frena el despacho, producto variable sin variación no se cotiza ni se crea, stock que Dropi dejó de listar pasa a «sin datos». |
| `tests/test_reanswer.py` | 5 | Volver a responder: encola al asistente para el último mensaje sin respuesta; 409 si ya tiene respuesta, fuera de la ventana de 24 h o pedido cerrado; 404 sin pedido o sin mensaje. |
| `tests/test_reminders.py` | 5 | Recordatorios de confirmación: programación, envío, omisión si el cliente escribió, horario silencioso, escalada final. |
| `tests/test_retry_dropi.py` | 6 | Botón Reintentar en Dropi: de excepción a confirmado, 409 si ya existe en Dropi o no falló en Dropi, 404. |
| `tests/test_risk_dispatch.py` | 44 | Reglas R3 y R4, transportadora elegida siempre antes de crear en Dropi (también en pedidos confirmados a mano), devoluciones > entregas, recogida en oficina (transportadora con sede propia), despacho (crear, rechazo, reintentos con espera, sesión caída), advertencias cuando falla la cotización o la huella. |
| `tests/test_traffic.py` | 12 | Semáforo de rentabilidad: ganancia por pedido, nivel verde/amarillo/rojo, luz pura desde los eventos, filtro y conteos de la API. |
| `tests/test_reply_fallback.py` | 11 | Respuesta del cliente sin IA: dirección o apellido que completan el pedido, mensajes que no cambian nada. |
| `tests/test_shipments.py` | 9 | Seguimiento de envíos: guía de Shopify, flujo despachado, reparto, novedad, entregado, avisos de oficina. |
| `tests/test_shopify_admin.py` | 4 | Cliente de la Admin API de Shopify: token, etiquetas, credenciales inválidas. |
| `tests/test_shopify_webhook.py` | 7 | Webhook de Shopify: firma, ingesta, entrega duplicada, pedido de prueba (R12), actualizaciones. |
| `tests/test_stock.py` | 35 | Termómetro de stock: caída del stock del proveedor sin reposiciones, niveles y umbrales, ventas propias y pedidos pendientes, variaciones, fecha de agotamiento, avisos una sola vez, API, trabajo del worker y lectura por el MCP (`list_products` con `get_stock`). |
| `tests/test_sweep.py` | 11 | Barrido de envíos: estados detenidos, recordatorios de oficina, saldo, pedidos que faltan en Dropi. |
| `tests/test_templates.py` | 20 | Plantillas de WhatsApp: cuerpos genéricos y consistentes, nombres únicos, parámetros por versión. |
| `tests/test_validation.py` | 23 | Conjuntos con torre y apto. Reglas R1, R2 y R5: zona bloqueada con tildes, datos faltantes, formatos de calle, retiro en oficina. |
| `tests/test_webhook_dropi.py` | 3 | Webhook opcional de Dropi: token válido encola un barrido, token incorrecto o ausente se rechaza, apagado sin secreto. |
| `tests/test_worker_fallback.py` | 11 | Plan B cuando el asistente está caído y revisión horaria de los pedidos que esperan datos. |
| `tests/test_whatsapp.py` | 29 | WhatsApp: firma, intención del cliente, horario silencioso, botones, envío de plantillas, datos faltantes y reenvío. |

## Escenarios por tema

- **Despacho y anti-duplicados:** vincular o crear, la búsqueda fallida nunca crea, reintentos con espera, rechazo, sesión caída (`tests/test_dispatch_mcp.py`, `tests/test_risk_dispatch.py`, `tests/test_dropi_sync.py`).
- **Riesgo:** R4 con tope y factor configurables, R3 por probabilidad de devolución, sin cobertura, error de cotización o de huella con advertencia (`tests/test_risk_dispatch.py`).
- **Cliente MCP de Dropi:** parser TOON (incluidas las listas de objetos de `list_products`), `structuredContent`, ciudades, cotización, errores tipados (`tests/test_dropi_mcp.py`, `tests/test_mcp_errors.py`, `tests/test_stock.py`).
- **Transportadoras:** encogimiento a mano, política y empates, sincronización idempotente, paginación del MCP, API y demo (`tests/test_carriers.py`).
- **Termómetro de stock:** caída del stock sin reposiciones, niveles, ventas propias y pedidos pendientes, variaciones, fecha de agotamiento, avisos una sola vez, API y trabajo del worker (`tests/test_stock.py`).
- **Métricas y Meta:** cliente de Meta con transporte falso (paginación, acciones de compra, el token nunca en errores ni en registros), cada estado del pedido en un grupo, división de pedidos mixtos, ganancia real y proyectada calculadas a mano, cohorte por fecha de Bogotá, asignación de campañas, salud y alerta de Meta, herramienta de agente (`tests/test_meta_ads.py`, `tests/test_metrics.py`).
- **Estados de Dropi:** clasificador, normalización, sincronización, avisos (`tests/test_dropi_status.py`, `tests/test_dropi_sync.py`, `tests/test_shipments.py`, `tests/test_sweep.py`).
- **Entrada de pedidos:** webhook de Shopify con firma, duplicados y pedidos de prueba; validación R1, R2 y R5 (`tests/test_shopify_webhook.py`, `tests/test_validation.py`).
- **WhatsApp y asistente:** firma, botones, horario silencioso, plantillas, recordatorios, asistente con herramientas (`tests/test_whatsapp.py`, `tests/test_templates.py`, `tests/test_reminders.py`, `tests/test_assistant.py`, `tests/test_assistant_tools.py`).
- **Seguridad:** firmas, inicio de sesión, endpoint de agentes oculto sin token, errores sin datos personales (`tests/test_auth.py`, `tests/test_board.py`, `tests/test_mcp_errors.py`).
- **Demo:** flujo completo, escenarios, semilla, aislamiento (`tests/test_demo_flow.py`, `tests/test_demo_api.py`, `tests/test_demo_dropi.py`, `tests/test_demo_seed.py`).

## Lo que no hay

- No hay pruebas del frontend: no existe ningún archivo `*.spec.ts`; las páginas Stock y Métricas solo se comprueban compilando.
- No hay pruebas contra la API real de Meta ni contra stock real de Dropi: el cliente de Meta usa un transporte HTTP falso y el stock sale de respuestas TOON de ejemplo.
- No hay prueba automatizada del túnel `egress` (`scripts/egress-loop.sh`, `docker-compose.yml`): necesita Docker, red y un VPS.
- La herramienta de agente `ver_stock` no tiene un test propio; usa la misma función que `GET /api/stock`.
- No hay pruebas de integración contra el MCP real de Dropi, ni contra Postgres, Redis o WhatsApp.
- No hay medición de cobertura en este repositorio.
