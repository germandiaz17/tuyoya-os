# Guía de evaluación de TuyOS

## At a glance

- TuyOS is an operations back office for cash-on-delivery dropshipping in Colombia: Shopify order, validation rules, WhatsApp confirmation, Dropi order through Dropi's MCP, shipment tracking, customer notices and an Angular PWA panel.
- Dropi MCP tools used in the production flow: <!-- metric:dropi_tools_production -->9<!-- /metric --> of the <!-- metric:dropi_tools_referenced -->11<!-- /metric --> referenced in the code (`list_statuses` was used offline; `list_products` and `list_categories` only exist in the simulator). Table in section 4.
- Before creating a Dropi order it searches for the customer's orders with `list_orders`, because Shopify's Dropi app may have uploaded it already. A failed lookup never creates an order.
- The dispatch calls (`list_orders`, `create_order`), the `get_order` reads that bring a new Dropi status and the chat assistant's tool calls leave a `tool_call` event on the order (tool, summary, ok, milliseconds), visible in the panel. The R3 and R4 lookups are recorded in `risk_assessed` and `risk_warning` events.
- Backend tests: <!-- metric:tests_collected -->770<!-- /metric --> collected cases in <!-- metric:test_files -->46<!-- /metric --> files, <!-- metric:classifier_cases -->188<!-- /metric --> of them one per real Dropi status text. They run without network or secrets.
- Frontend: <!-- metric:frontend_spec_files -->0<!-- /metric --> test files. The PWA is installable and receives Web Push, but has no offline cache.
- Try it without credentials: `make demo` (two commands, section 2). Interactive API docs in the demo: http://127.0.0.1:8001/docs.
- This file maps each claim to code, a test and a command. Numbers come from a script (`make verify`), not from memory.

---

El resto del documento está en español, igual que el panel y los mensajes al cliente. El código y los identificadores están en inglés.

## 1. Problema y propuesta

En el comercio contraentrega de Colombia el cliente paga al recibir. El flete de ida se gasta antes de cobrar: si el pedido se devuelve (dirección incompleta, comprador que no contesta, ciudad lejana), esa plata se pierde. El flujo habitual es Shopify, WhatsApp y Dropi, y la app de Dropi para Shopify puede subir el pedido a Dropi por su cuenta.

Lo que hace TuyOS, solo en términos de mecánica:

- Valida el pedido con reglas (R1 zona bloqueada, R2 ciudad, R5 datos completos) y revisa el riesgo con datos de Dropi cuando va a escribirle al cliente: R4 (pérdida si se devuelve, a partir de `quote_shipping`) y R3 (probabilidad de devolución del comprador, a partir de `get_customer_fingerprint_profile`). Las reglas de riesgo deciden si el pedido se despacha, no si se le escribe al cliente: un pedido que no las pasa recibe igual su confirmación, y cuando el cliente confirma queda en revisión humana sin crearse en Dropi; no se cancela solo.
- Pide la confirmación por WhatsApp con plantillas aprobadas y atiende las respuestas con un asistente (Claude).
- Busca el pedido en Dropi antes de crearlo, para no duplicarlo.
- Sigue el envío cada 15 minutos y avisa al cliente en los hitos (despachado, reparto, novedad, oficina).
- Registra cada llamada al MCP en el historial del pedido.

Este documento no incluye cifras de impacto (devoluciones evitadas, ahorro, tiempo). No hay una medición con fuente que las respalde en este repositorio.

> Pendiente del dueño: si puede afirmarse «TuyOS opera la tienda TuyoYa», y con qué dato real y fuente. Mientras no se confirme, no se escribe.

## 2. Verificar en 5 minutos

Los comandos de prueba se ejecutan desde la raíz del repositorio (el `Makefile` entra a `backend/` y `frontend/`):

```bash
make test      # pruebas del backend
make lint      # ruff check app tests
make build     # npm ci y ng build del frontend (NPM_CI=0 salta npm ci)
make verify    # rutas, símbolos, ids de test, métricas y lint de honestidad de los documentos
```

La demo, sin cuentas de Shopify, WhatsApp ni Dropi (todo lo que escribe es simulado):

```bash
make demo
```

`make demo` equivale a copiar `.env.demo.example` a `.env` y ejecutar `docker compose -f docker-compose.yml -f docker-compose.demo.yml up -d --build`; se niega si ya existe un `.env` (usa un clon aparte, ver el [README](README.md#4-pruébalo-en-2-comandos)). Después: panel en http://localhost:8081 (contraseña `demo`, menú **Demo**) y documentación interactiva de la API en http://127.0.0.1:8001/docs (la especificación completa está en [docs/openapi.json](docs/openapi.json)).

Un recorrido de la demo en imágenes (datos ficticios, Dropi simulado): [docs/assets/demo-flujo.gif](docs/assets/demo-flujo.gif); más capturas en la sección «Capturas» del [README](README.md#capturas).

Para ejecutar un solo test, desde `backend/`:

```bash
pytest tests/test_dispatch_mcp.py -q
```

## 3. Mapa por criterio

Los criterios son los habituales en una evaluación de hackatón. Si el reglamento oficial usa otros, la tabla se reordena; las filas no cambian. Los comandos `pytest` se ejecutan desde `backend/` (en CI, `pytest -q` corre todo).

### 3.1 Uso del MCP de Dropi

| Afirmación | Evidencia | Test | Comando |
|---|---|---|---|
| Ocho herramientas del MCP forman el flujo de producción (tabla de la sección 4). | `backend/app/services/dropi_mcp.py:McpDropi` | `tests/test_dropi_mcp.py::test_find_orders_filters_by_phone`, `tests/test_dropi_mcp.py::test_quote_shipping_picks_city_by_department`, `tests/test_dropi_mcp.py::test_fingerprint` | `pytest tests/test_dropi_mcp.py -q` |
| La salida TOON de Dropi se interpreta con un parser propio, que prefiere `structuredContent` cuando el servidor lo envía. | `backend/app/services/dropi_mcp.py:parse_toon`, `backend/app/services/dropi_mcp.py:_to_result` | `tests/test_dropi_mcp.py::test_parse_list_orders`, `tests/test_dropi_mcp.py::test_call_tool_prefers_structured_content`, `tests/test_dropi_mcp.py::test_text_wrapped_as_structured_result_is_parsed` | `pytest tests/test_dropi_mcp.py -q` |
| La conexión usa OAuth 2.1 con PKCE (S256) y registro dinámico de cliente; los tokens se guardan en la base de datos y se refrescan solos. | `backend/app/services/mcp_oauth.py:McpOAuth` | `tests/test_integrations.py::test_discovery_registration_and_authorize_url`, `tests/test_integrations.py::test_finish_exchanges_code_and_stores_tokens`, `tests/test_integrations.py::test_token_refresh_near_expiry` | `pytest tests/test_integrations.py -q` |
| Las llamadas del despacho (`list_orders`, `create_order`), las lecturas de `get_order` que traen un estado nuevo de Dropi y las herramientas del asistente dejan un evento `tool_call` en el pedido (herramienta, argumentos sin datos largos, resumen, `ok`, milisegundos). | `backend/app/worker.py:_trace`, `backend/app/services/assistant.py:_trace`, `frontend/src/app/tool-trace.ts` | `tests/test_dispatch_mcp.py::test_links_pending_dropi_order_instead_of_creating`, `tests/test_dropi_sync.py::test_sync_applies_changes_and_traces_only_on_change`, `tests/test_assistant_tools.py::test_cotizar_envio_quotes_and_leaves_a_trace` | `pytest tests/test_dispatch_mcp.py tests/test_dropi_sync.py tests/test_assistant_tools.py -q` |
| La ciudad y el departamento se envían a `create_order` con la grafía que devuelve `search_cities`. | `backend/app/services/dropi_mcp.py:McpDropi.create_order` | `tests/test_dropi_mcp.py::test_create_order_sends_dropis_own_city_and_department`, `tests/test_dropi_mcp.py::test_create_order_falls_back_to_upper_when_city_lookup_fails` | `pytest tests/test_dropi_mcp.py -q` |

### 3.2 Innovación

| Afirmación | Evidencia | Test | Comando |
|---|---|---|---|
| Un solo clasificador traduce los textos de estado de Dropi a los <!-- metric:order_statuses -->16<!-- /metric --> estados de TuyOS, y un solo punto de entrada (`apply_shipment`) aplica el cambio. El fixture tiene <!-- metric:classifier_cases -->188<!-- /metric --> textos reales y hay un caso por cada uno. | `backend/app/services/dropi_status.py:classify`, `backend/app/services/shipments.py:apply_shipment` | `tests/test_dropi_status.py::test_every_dropi_status_is_classified_or_informational`, `tests/test_dropi_status.py::test_broken_encoding_variants` | `pytest tests/test_dropi_status.py -q` |
| El simulador de Dropi está en la capa de sesión MCP: el código de producción (`McpDropi`, el parser TOON, las reglas, el despacho) corre igual en la demo. | `backend/app/services/demo_dropi.py:DemoMcpSession` | `tests/test_demo_dropi.py::test_every_tool_answers_in_toon_that_parses`, `tests/test_demo_dropi.py::test_create_and_get_order_through_the_real_client` | `pytest tests/test_demo_dropi.py -q` |
| En modo híbrido (con un MCP real conectado) las consultas van al Dropi real y los pedidos siguen simulados. | `backend/app/services/demo_dropi.py:DemoMcpSession` | `tests/test_demo_dropi.py::test_hybrid_routing_sends_lookups_to_the_real_mcp_but_never_orders` | `pytest tests/test_demo_dropi.py -q` |
| TuyOS expone su propio servidor MCP (<!-- metric:agent_mcp_tools -->16<!-- /metric --> herramientas) para agentes de IA, detrás de un token en la ruta. | `backend/app/agent_mcp.py:AgentGate` | `tests/test_board.py::test_agent_task_flow_and_gate`, `tests/test_board.py::test_agent_endpoint_hidden_without_token` | `pytest tests/test_board.py tests/test_agent_orders.py -q` |
| Ante una novedad de entrega, TuyOS lee la respuesta del cliente y prepara la acción exacta (reofrecer, devolver, abrir caso CAS); el dueño la ejecuta en Dropi. | `backend/app/services/novelty.py:novelty_action` | `tests/test_novelty.py::test_reply_decides_action`, `tests/test_novelty.py::test_office_builds_cas_text` | `pytest tests/test_novelty.py -q` |

### 3.3 Impacto operativo (mecánica, sin cifras)

| Afirmación | Evidencia | Test | Comando |
|---|---|---|---|
| Un pedido que no pasa R1 (zona bloqueada) va a revisión sin escribirle al cliente; R2 y R5 piden por WhatsApp lo que falta. | `backend/app/services/validation.py:validate`, `backend/app/services/review.py:review` | `tests/test_validation.py::test_blocked_department_with_accents`, `tests/test_validation.py::test_missing_surname_and_phone`, `tests/test_validation.py::test_worker_sends_blocked_zone_to_exception_and_is_idempotent` | `pytest tests/test_validation.py -q` |
| Si la pérdida por devolución supera `MAX_RETURN_LOSS` (R4) o la probabilidad de devolución llega a `MAX_RETURN_PROBABILITY` (R3), el pedido pasa a revisión antes de la confirmación. | `backend/app/services/risk.py:assess` | `tests/test_risk_dispatch.py::test_r4_blocks_when_return_loss_exceeds_cap`, `tests/test_risk_dispatch.py::test_r3_return_probability`, `tests/test_risk_dispatch.py::test_blocked_order_still_gets_its_confirmation_and_is_held_at_dispatch` | `pytest tests/test_risk_dispatch.py -q` |
| Los pedidos de prueba (R12) quedan en estado `test` y nunca se encolan para procesarlos. | `backend/app/services/orders.py:upsert_from_shopify` | `tests/test_shopify_webhook.py::test_test_order_never_enqueued` | `pytest tests/test_shopify_webhook.py -q` |
| El estado del envío se copia de Dropi cada 15 minutos y, solo si `SYNC_AUTO_NOTICES` está activo (en la demo lo está), se avisa al cliente una vez por cambio. | `backend/app/worker.py:sync_statuses`, `backend/app/services/sweep.py:sync_shipments` | `tests/test_dropi_sync.py::test_sync_applies_changes_and_traces_only_on_change`, `tests/test_dropi_sync.py::test_sync_notices_only_when_flag_is_on`, `tests/test_dropi_sync.py::test_incident_notice_once_per_change` | `pytest tests/test_dropi_sync.py -q` |
| Los envíos detenidos, los pedidos sin guía y los recordatorios de oficina se revisan dos veces al día. | `backend/app/services/sweep.py:run_sweep` | `tests/test_sweep.py::test_stalled_uses_days_since_status_change`, `tests/test_sweep.py::test_office_reminders_day_0_2_4_and_risk` | `pytest tests/test_sweep.py -q` |

### 3.4 Robustez y errores

| Afirmación | Evidencia | Test | Comando |
|---|---|---|---|
| No crea duplicados: antes de `create_order` busca con `list_orders`; si encuentra un pedido libre del cliente lo vincula. | `backend/app/worker.py:dispatch_confirmed`, `backend/app/services/dropi_mcp.py:McpDropi.find_orders` | `tests/test_dispatch_mcp.py::test_links_pending_dropi_order_instead_of_creating`, `tests/test_dropi_sync.py::test_dispatch_does_not_link_a_dropi_order_that_belongs_to_another`, `tests/test_demo_flow.py::test_shopify_already_uploaded_links_instead_of_creating`, `tests/test_dispatch_mcp.py::test_creates_when_dropi_has_nothing` | `pytest tests/test_dispatch_mcp.py tests/test_dropi_sync.py tests/test_demo_flow.py -q` |
| Si la búsqueda falla (excepción de red, o `list_orders` responde con error y ningún término encuentra nada) no se crea el pedido; se reintenta al minuto siguiente. | `backend/app/services/dropi_mcp.py:McpDropi.find_orders`, `backend/app/worker.py:dispatch_confirmed` | `tests/test_dispatch_mcp.py::test_failed_lookup_never_creates`, `tests/test_dispatch_mcp.py::test_list_orders_tool_error_never_creates` | `pytest tests/test_dispatch_mcp.py -q` |
| Solo los fallos transitorios se reintentan (máximo 3 intentos, esperas de 2 y 10 minutos, y antes de cada intento se vuelve a buscar el pedido). | `backend/app/worker.py:dispatch_confirmed`, `backend/app/worker.py:_waiting_to_retry` | `tests/test_risk_dispatch.py::test_transient_failure_retries_with_backoff_then_gives_up`, `tests/test_risk_dispatch.py::test_transient_then_found_in_dropi_links_without_creating` | `pytest tests/test_risk_dispatch.py -q` |
| Un rechazo de Dropi no se reintenta: el pedido pasa a revisión con el detalle completo del error. | `backend/app/services/dropi_errors.py:DropiRejected` | `tests/test_risk_dispatch.py::test_rejected_goes_to_exception_with_full_detail_and_is_not_retried`, `tests/test_mcp_errors.py::test_jsonrpc_error_is_rejected_with_detail_and_not_retried` | `pytest tests/test_risk_dispatch.py tests/test_mcp_errors.py -q` |
| Si la sesión de Dropi se cae, el pedido sigue `confirmed`, se avisa una vez y hay alerta (banner y push, como máximo una cada 6 horas). | `backend/app/services/alerts.py:raise_alert` | `tests/test_risk_dispatch.py::test_dead_session_keeps_confirmed_and_warns_once`, `tests/test_mcp_errors.py::test_401_is_auth_and_raises_the_alert`, `tests/test_dropi_alerts.py::test_push_repeats_after_six_hours` | `pytest tests/test_risk_dispatch.py tests/test_mcp_errors.py tests/test_dropi_alerts.py -q` |
| Un error de cotización no se confunde con «sin cobertura»: R4 se omite con una advertencia y R3 sigue activa. | `backend/app/services/risk.py:assess` | `tests/test_risk_dispatch.py::test_quote_failure_skips_r4_with_a_warning`, `tests/test_risk_dispatch.py::test_quote_failure_still_applies_r3` | `pytest tests/test_risk_dispatch.py -q` |
| Si falla la consulta de la huella (R3), no se toma como «comprador sin historial»: queda una advertencia «R3 sin verificar» en el historial; sin historial no hay advertencia. | `backend/app/services/risk.py:assess`, `backend/app/services/dropi_mcp.py:McpDropi.fingerprint` | `tests/test_risk_dispatch.py::test_fingerprint_failure_leaves_an_r3_warning`, `tests/test_risk_dispatch.py::test_no_fingerprint_history_is_not_a_warning` | `pytest tests/test_risk_dispatch.py -q` |
| El webhook de Shopify es idempotente: una misma entrega (mismo id) se procesa una sola vez. | `backend/app/api/webhooks_shopify.py:shopify_webhook` | `tests/test_shopify_webhook.py::test_duplicate_delivery_is_processed_once` | `pytest tests/test_shopify_webhook.py -q` |

### 3.5 Calidad técnica

| Afirmación | Evidencia | Test | Comando |
|---|---|---|---|
| El historial de cada pedido es solo-agregado: `add_event` agrega y `set_status` registra el estado anterior y el nuevo. Los estados finales no se sobrescriben. | `backend/app/services/orders.py:add_event`, `backend/app/services/shipments.py:apply_shipment` | `tests/test_dropi_sync.py::test_delivered_stays_closed`, `tests/test_dropi_sync.py::test_returning_never_notifies_and_returned_is_final` | `pytest tests/test_dropi_sync.py -q` |
| Una decisión humana (un pedido en `exception` que no viene de Dropi) no se sobrescribe desde Dropi. | `backend/app/services/shipments.py:apply_shipment` | `tests/test_dropi_sync.py::test_non_dropi_exception_is_not_overwritten` | `pytest tests/test_dropi_sync.py -q` |
| Las pruebas corren sin red ni secretos: base SQLite en memoria, cola falsa y un conector MCP falso. | `backend/tests/conftest.py:FakeQueue`, `backend/app/services/dropi_mcp.py:set_connector` | `tests/test_mcp_errors.py::test_mcp_errors_map_to_typed_dropi_errors` | `pytest -q` |
| La especificación OpenAPI se genera desde el código; un test comprueba que `docs/openapi.json` está al día y que cada operación tiene resumen y descripción. | `docs/openapi.json`, `scripts/export_openapi.py` | `tests/test_openapi_docs.py::test_docs_openapi_json_is_up_to_date`, `tests/test_openapi_docs.py::test_operation_has_summary_description_and_declared_tag` | `pytest tests/test_openapi_docs.py -q` |
| Los documentos se comprueban solos: rutas, símbolos, ids de test, métricas y lint de honestidad. | `scripts/verify_claims.py` | (ver [docs/TESTING.md](docs/TESTING.md)) | `make verify` |

### 3.6 Seguridad y privacidad

| Afirmación | Evidencia | Test | Comando |
|---|---|---|---|
| El webhook de Shopify exige firma HMAC; el de WhatsApp, `X-Hub-Signature-256`. | `backend/app/services/shopify.py:verify_hmac`, `backend/app/services/whatsapp.py:verify_signature` | `tests/test_shopify_webhook.py::test_rejects_bad_signature`, `tests/test_whatsapp.py::test_rejects_bad_signature` | `pytest tests/test_shopify_webhook.py tests/test_whatsapp.py -q` |
| Los errores que llegan a eventos y registros se limpian: sin teléfonos, correos ni tokens, y con tope de longitud. | `backend/app/services/dropi_errors.py:safe_error` | `tests/test_mcp_errors.py::test_safe_error_hides_phones_emails_and_tokens`, `tests/test_risk_dispatch.py::test_trace_error_is_sanitized_and_capped` | `pytest tests/test_mcp_errors.py tests/test_risk_dispatch.py -q` |
| Las trazas guardan solo los últimos 4 dígitos del teléfono (el despacho registra `phone[-4:]`; el registro del simulador, también). | `backend/app/worker.py:dispatch_confirmed`, `backend/app/services/demo_dropi.py:DemoMcpSession` | `tests/test_demo_dropi.py::test_calls_are_logged_with_short_phones` (cubre el simulador) | `pytest tests/test_demo_dropi.py -q` |
| El panel exige sesión; sin `ADMIN_PASSWORD` y `SECRET_KEY` nadie entra. El servidor MCP de agentes no existe (404) sin `AGENT_TOKEN`. | `backend/app/auth.py:require_auth`, `backend/app/agent_mcp.py:AgentGate` | `tests/test_auth.py::test_api_routes_require_login`, `tests/test_board.py::test_agent_endpoint_hidden_without_token` | `pytest tests/test_auth.py tests/test_board.py -q` |
| Los agentes no pueden tocar pedidos ya despachados. | `backend/app/agent_mcp.py:cambiar_estado_pedido` | `tests/test_agent_orders.py::test_agent_cannot_touch_shipped_orders` | `pytest tests/test_agent_orders.py -q` |
| La demo está aislada: WhatsApp siempre simulado, Shopify sin llamadas y `create_order` nunca llega al Dropi real. Fuera de la demo, `/api/demo/*` responde 404. | `backend/app/api/demo.py`, `backend/app/services/demo_whatsapp.py` | `tests/test_demo_flow.py::test_nothing_reaches_meta_or_the_real_dropi`, `tests/test_demo_api.py::test_outside_demo_every_route_is_the_usual_404` | `pytest tests/test_demo_flow.py tests/test_demo_api.py -q` |

Los límites conocidos de seguridad están en la sección 7 y en [SECURITY.md](SECURITY.md).

### 3.7 IA y agentes

| Afirmación | Evidencia | Test | Comando |
|---|---|---|---|
| El asistente de chat (Claude) tiene <!-- metric:assistant_tools -->7<!-- /metric --> herramientas, <!-- metric:assistant_dropi_tools -->3<!-- /metric --> de ellas respaldadas por el MCP de Dropi (`buscar_ciudad`, `cotizar_envio`, `estado_envio`); si Dropi no está conectado, esas tres no se le ofrecen. | `backend/app/services/assistant.py:offered_tools`, `backend/app/services/assistant.py:TOOLS` | `tests/test_assistant_tools.py::test_dropi_tools_not_offered_when_mcp_not_connected`, `tests/test_assistant_tools.py::test_cotizar_envio_quotes_and_leaves_a_trace` | `pytest tests/test_assistant_tools.py -q` |
| El asistente no despacha ni cancela: confirmar exige datos completos y pasar las reglas de riesgo; una petición de cancelación pasa a un asesor; un texto ambiguo no confirma. | `backend/app/services/assistant.py:_confirmar`, `backend/app/services/assistant.py:_solicitar_cancelacion` | `tests/test_assistant_tools.py::test_confirm_from_validated_runs_the_risk_rules`, `tests/test_assistant_tools.py::test_ambiguous_text_is_not_a_confirmation`, `tests/test_assistant.py::test_cancel_request_goes_to_human` | `pytest tests/test_assistant_tools.py tests/test_assistant.py -q` |
| El asistente tiene un tope de rondas de herramientas y un texto de respaldo si no puede responder. | `backend/app/services/assistant.py:MAX_ROUNDS` | `tests/test_assistant.py::test_agent_stops_after_six_rounds`, `tests/test_assistant.py::test_reply_falls_back_to_fixed_text` | `pytest tests/test_assistant.py -q` |
| Una herramienta con error devuelve un resultado de error al modelo, no una excepción. | `backend/app/services/assistant.py:_estado_envio` | `tests/test_assistant_tools.py::test_mcp_failure_is_an_error_result_not_an_exception` | `pytest tests/test_assistant_tools.py -q` |
| Los agentes externos solo hacen acciones sensibles por orden del dueño, con su nombre en el historial; no editan lo ya despachado. | `backend/app/agent_mcp.py:enviar_aviso`, `backend/app/agent_mcp.py:cambiar_estado_pedido` | `tests/test_agent_orders.py::test_agent_cancels_before_shipping_only`, `tests/test_agent_orders.py::test_agent_sends_notice_once` | `pytest tests/test_agent_orders.py -q` |

### 3.8 Demo y experiencia de uso

| Afirmación | Evidencia | Test | Comando |
|---|---|---|---|
| La demo recorre el flujo completo (pedido, riesgo, confirmación, Dropi, guía, novedad, entrega) con el código real contra el simulador. | `backend/app/api/demo.py`, `frontend/src/app/pages/demo.ts` | `tests/test_demo_flow.py::test_full_flow_through_the_api` | `pytest tests/test_demo_flow.py -q` |
| La demo incluye escenarios: cliente riesgoso (R3), datos faltantes y pedido que Shopify ya subió a Dropi. | `backend/app/services/demo.py` | `tests/test_demo_flow.py::test_risky_scenario_goes_to_exception_r3`, `tests/test_demo_flow.py::test_missing_data_scenario_asks_for_the_neighborhood` | `pytest tests/test_demo_flow.py -q` |
| La semilla de demo deja 10 pedidos en estados distintos y se puede reiniciar. | `backend/app/services/demo_seed.py` | `tests/test_demo_seed.py::test_seed_leaves_the_ten_states`, `tests/test_demo_seed.py::test_reset_then_seed_gives_the_same_result` | `pytest tests/test_demo_seed.py -q` |
| El panel tiene <!-- metric:panel_pages -->7<!-- /metric --> páginas (incluido el acceso), tema claro y oscuro, y notificaciones Web Push. | `frontend/src/app/app.routes.ts`, `frontend/public/sw.js` | `tests/test_push.py::test_notify_once_per_arrival` (la parte del servidor) | `pytest tests/test_push.py -q` |

## 4. Las herramientas del MCP de Dropi

Totales: <!-- metric:dropi_tools_production -->9<!-- /metric --> en el flujo de producción, de las <!-- metric:dropi_tools_referenced -->11<!-- /metric --> que aparecen en el código. Las otras tres no se usan en producción: `list_statuses` es fuera de línea y las otras dos solo existen en el simulador.

| Herramienta | Uso | Dónde | Para qué | Test |
|---|---|---|---|---|
| `list_orders` | producción | `backend/app/services/dropi_mcp.py:McpDropi.find_orders` | Buscar pedidos recientes del cliente antes de crear. | `tests/test_dropi_mcp.py::test_find_orders_filters_by_phone` |
| `get_order` | producción | `backend/app/services/dropi_mcp.py:McpDropi.get_orders` | Estado, guía y transportadora; alimenta la sincronización de 15 minutos. | `tests/test_dropi_mcp.py::test_get_orders_with_carrier_lookup` |
| `create_order` | producción | `backend/app/services/dropi_mcp.py:McpDropi.create_order` | Crear el pedido contraentrega cuando no existe. | `tests/test_dropi_mcp.py::test_create_order` |
| `quote_shipping` | producción | `backend/app/services/dropi_mcp.py:McpDropi.quote_shipping` | Flete por transportadora (R4 y elección de transportadora). | `tests/test_dropi_mcp.py::test_quote_shipping` |
| `search_cities` | producción | `backend/app/services/dropi_mcp.py:McpDropi._resolve_city` | Ciudad al id y código DANE de Dropi. | `tests/test_dropi_mcp.py::test_quote_shipping_unknown_city` |
| `list_departments` | producción | `backend/app/services/dropi_mcp.py:McpDropi._resolve_city` | Desambiguar la ciudad por departamento. | `tests/test_dropi_mcp.py::test_quote_shipping_picks_city_by_department` |
| `list_carriers` | producción | `backend/app/services/dropi_mcp.py:McpDropi._carrier_ids` | Nombre de la transportadora a su id. | `tests/test_dropi_mcp.py::test_quote_shipping` |
| `get_customer_fingerprint_profile` | producción | `backend/app/services/dropi_mcp.py:McpDropi.fingerprint` | Probabilidad de devolución del comprador (R3). | `tests/test_dropi_mcp.py::test_fingerprint` |
| `list_statuses` | fuera de línea y simulador | `backend/tests/fixtures/dropi_statuses.txt` | Generó el fixture de estados que alimenta el clasificador. | `tests/test_dropi_status.py::test_fixture_is_loaded` |
| `list_products` | solo simulador | `backend/app/services/demo_dropi.py:DemoMcpSession` | Catálogo en la demo; en producción el mapeo es `DROPI_PRODUCT_MAP`. | `tests/test_demo_dropi.py::test_every_tool_answers_in_toon_that_parses` |
| `list_categories` | solo simulador | `backend/app/services/demo_dropi.py:DemoMcpSession` | Categorías en la demo. | `tests/test_demo_dropi.py::test_every_tool_answers_in_toon_that_parses` |

## 5. Métricas

Todas salen de comandos; `make verify` las recalcula y falla si algún valor de este documento quedó viejo.

| Métrica | Valor |
|---|---|
| Casos de prueba recolectados (`pytest --co -q`) | <!-- metric:tests_collected -->770<!-- /metric --> |
| Archivos de prueba del backend | <!-- metric:test_files -->46<!-- /metric --> |
| Casos del clasificador de estados (dentro del total anterior) | <!-- metric:classifier_cases -->188<!-- /metric --> |
| Líneas de Python en `backend/app` | <!-- metric:py_app_lines -->12803<!-- /metric --> |
| Líneas de Python en `backend/tests` | <!-- metric:py_test_lines -->7631<!-- /metric --> |
| Líneas de TypeScript del frontend | <!-- metric:ts_lines -->3832<!-- /metric --> |
| Módulos de Python no vacíos en `backend/app` | <!-- metric:py_app_modules -->53<!-- /metric --> |
| Operaciones HTTP en OpenAPI | <!-- metric:http_operations -->45<!-- /metric --> |
| Rutas en OpenAPI | <!-- metric:http_paths -->40<!-- /metric --> |
| Herramientas del servidor MCP de TuyOS | <!-- metric:agent_mcp_tools -->16<!-- /metric --> |
| Herramientas del asistente de chat (de ellas, con Dropi) | <!-- metric:assistant_tools -->7<!-- /metric --> (<!-- metric:assistant_dropi_tools -->3<!-- /metric -->) |
| Funciones registradas en el worker | <!-- metric:worker_jobs -->16<!-- /metric --> |
| Entradas de cron del worker | <!-- metric:cron_entries -->9<!-- /metric --> |
| Estados del pedido | <!-- metric:order_statuses -->16<!-- /metric --> |
| Herramientas de Dropi: en el código / en producción | <!-- metric:dropi_tools_referenced -->11<!-- /metric --> / <!-- metric:dropi_tools_production -->9<!-- /metric --> |
| Reglas automatizadas (R1, R2, R3, R4, R5, R12) | <!-- metric:automated_rules -->8<!-- /metric --> |
| Migraciones de base de datos | <!-- metric:migrations -->5<!-- /metric --> |
| Campos de configuración (`Settings`) | <!-- metric:settings_fields -->65<!-- /metric --> |
| Páginas del panel | <!-- metric:panel_pages -->7<!-- /metric --> |
| Archivos de prueba del frontend | <!-- metric:frontend_spec_files -->0<!-- /metric --> |

Notas para leerlas bien:

- Las líneas se cuentan con `wc -l`: incluyen líneas en blanco y comentarios.
- Los <!-- metric:classifier_cases -->188<!-- /metric --> casos del clasificador están **dentro** de los <!-- metric:tests_collected -->770<!-- /metric -->: es un solo test parametrizado, uno por línea del fixture.
- Los tests usan SQLite en memoria; en producción la base es Postgres. Las diferencias de motor (por ejemplo, el bloqueo de fila de `send_confirmation`) no se ejercitan con SQLite.
- El frontend no tiene tests automáticos (<!-- metric:frontend_spec_files -->0<!-- /metric -->). Lo único que se comprueba del frontend en CI es que compila.

## 6. Decisiones y trade-offs

El detalle (contexto, consecuencias, evidencia y test de cada una) está en [docs/DECISIONS.md](docs/DECISIONS.md). En resumen:

1. MCP oficial de Dropi en lugar de la API de Integraciones heredada, que queda solo para sandbox. Costo: depende de lo que el MCP expone.
2. Buscar antes de crear. Costo: una llamada más por pedido y revisión humana ante duplicados dudosos.
3. Un solo clasificador de estados y un solo punto de entrada. Costo: un texto nuevo de Dropi queda como «desconocido» (se registra, el estado no cambia) hasta añadirlo a la tabla.
4. Errores tipados (transitorio, sesión, rechazo) con una regla de reintento. Costo: un rechazo siempre requiere a una persona.
5. Un error de cotización no es «sin cobertura». Costo: con el MCP caído, R4 no protege el margen y solo deja una advertencia.
6. La IA no despacha ni cancela. Costo: más casos pasan por una persona.

## 7. Limitaciones

Cada una con su evidencia.

- **Sin tests de frontend.** Hay <!-- metric:frontend_spec_files -->0<!-- /metric --> archivos `*.spec.ts`; `frontend/package.json` define `ng test`, pero no hay nada que ejecutar. El panel se comprueba con `make build` y a mano.
- **Los tests no usan el MCP real.** Usan un conector falso (`backend/app/services/dropi_mcp.py:set_connector`); el comportamiento ante respuestas reales de Dropi depende de que los fixtures las imiten.
- **Sondeo cada 15 minutos.** El estado de Dropi se lee con `get_order` (`backend/app/worker.py:sync_statuses`). Existe un webhook opcional de Dropi (`backend/app/api/webhooks_dropi.py:receive`), pero no se confía en su cuerpo: solo encola un barrido que vuelve a leer el estado real.
- **Pasos manuales.** El MCP no tiene herramienta para confirmar un pedido ni para resolver una novedad: el pedido queda en «Confirmar en Dropi» (`backend/app/worker.py:_recheck_pending`) y para las novedades TuyOS solo prepara la acción (`backend/app/services/novelty.py:novelty_action`).
- **Saldo no disponible.** `McpDropi.wallet_balance` devuelve `None` porque el MCP no tiene herramienta de saldo (`tests/test_dropi_mcp.py::test_wallet_balance_is_none`).
- **Una tienda y una contraseña de administrador.** El token de sesión dura 12 horas y no se puede revocar (`backend/app/auth.py:TOKEN_TTL_SECONDS`); un intento fallido espera 1 segundo y no hay bloqueo por intentos (`backend/app/api/auth.py:login`). La configuración es de una sola tienda (`backend/app/config.py:Settings`).
- **Tokens de Dropi sin cifrar en la aplicación.** Los guarda `McpOAuth` en la fila `dropi_mcp_auth` de la tabla `settings` (`backend/app/services/mcp_oauth.py:SETTING_KEY`); el código no los cifra.
- **PWA sin caché offline.** `frontend/public/sw.js` solo atiende `push` y `notificationclick`; no intercepta `fetch`. La app es instalable (`frontend/public/manifest.webmanifest`) y recibe Web Push, pero sin conexión no carga.
- **R6 a R11 no están automatizadas.** Son reglas operativas del documento de requisitos; solo se automatizan R1, R2, R3, R4, R5 y R12 (<!-- metric:automated_rules -->8<!-- /metric -->).
- **Mapeo de productos estático.** Shopify a Dropi se define a mano en `DROPI_PRODUCT_MAP` (`backend/app/services/risk.py:dropi_products`); un producto sin mapeo bloquea el pedido (`tests/test_risk_dispatch.py::test_unmapped_product_blocks`).
- **Hipótesis sin confirmar.** El rechazo genérico «core rejected the request» pudo deberse a la grafía de la ciudad y del departamento. TuyOS ahora envía la grafía de Dropi (`tests/test_dropi_mcp.py::test_create_order_sends_dropis_own_city_and_department`), pero no se ha confirmado que esa fuera la causa.
- **Una falla de R3 no bloquea.** Si la consulta de la huella falla, el pedido sigue y queda una advertencia «R3 sin verificar» (`backend/app/services/risk.py:assess`); la decisión de revisar esos pedidos es de una persona.
- **Panel solo en español.** No hay internacionalización.

## 8. Roadmap (no implementado)

Nada de esta lista existe en el código:

- Webhooks o suscripción a cambios de estado de Dropi, para dejar el sondeo.
- Cifrado de los tokens guardados y revocación de sesiones del panel.
- Varias tiendas y usuarios con roles.
- Automatizar las reglas R6 a R11.
- Caché offline en la PWA.
- Pruebas automáticas del frontend.
- Pruebas contra un MCP de Dropi real en un entorno de ensayo.

## 9. Propuestas para el MCP de Dropi

Lo que TuyOS haría con el MCP si existiera, y el código que hoy hace el rodeo:

| Herramienta propuesta | Qué haría | Código que hoy hace el rodeo |
|---|---|---|
| `confirm_order(order_id)` | Pasar `PENDIENTE CONFIRMACION` a `PENDIENTE` sin entrar a Dropi. | El estado «Confirmar en Dropi» y el re-chequeo de `backend/app/worker.py:_recheck_pending`. |
| `solve_novelty(order_id, solution, notes)` | Resolver la novedad cuando el cliente acepta reofrecer. | `backend/app/services/novelty.py:novelty_action` prepara la acción; el dueño la ejecuta. |
| `create_case` / `list_cases` | Abrir y consultar casos CAS de soporte. | `backend/app/services/novelty.py:_cas_text` redacta el texto para copiar. |
| `get_order` con novedad e historial | Devolver motivo, fecha y línea de tiempo de la novedad. | Se infiere del estado `NOVEDAD` y del detalle que dicta el dueño o un agente (`backend/app/services/shipments.py:apply_shipment`). |
| Errores `{code, field, message}` | Decir qué campo corregir. | `backend/app/services/dropi_mcp.py:_error_detail` muestra lo disponible y la ciudad se normaliza con `search_cities` (`backend/app/services/dropi_mcp.py:McpDropi.create_order`). |
| `get_wallet_balance()` | Avisar cuando el saldo no alcanza para los fletes. | `backend/app/services/dropi_mcp.py:McpDropi.wallet_balance` devuelve `None`. |
| Suscripción a cambios de estado | Evitar sondear Dropi. | `backend/app/services/sweep.py:sync_shipments` cada 15 minutos. |

## 10. Índice de documentos

| Documento | Contenido |
|---|---|
| [README.md](README.md) | Qué es, demo en dos comandos, instalación, reglas y herramientas del MCP. |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Componentes, ciclo de estados, diagramas de secuencia, errores y modo demo. |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Decisiones de diseño con su evidencia y su test. |
| [docs/TESTING.md](docs/TESTING.md) | Cómo correr las pruebas, dobles de prueba y escenarios por archivo. |
| [docs/CODEMAP.md](docs/CODEMAP.md) | Por dónde empezar a leer el código y árbol de archivos. |
| [docs/openapi.json](docs/openapi.json) | Especificación OpenAPI generada. |
| [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md) | Guion del video de demo. |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Entorno, comandos y convenciones. |
| [SECURITY.md](SECURITY.md) | Controles, límites conocidos y cómo reportar un problema. |
| [llms.txt](llms.txt) | Índice corto del repositorio. |
