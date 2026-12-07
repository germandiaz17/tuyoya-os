# Decisiones de diseño

Cada decisión tiene su contexto, lo que se eligió, lo que cuesta, dónde está en el código y qué test la sostiene. Los tests se ejecutan con `pytest` desde `backend/`. Una decisión sin test se marca así: el documento dice qué no está cubierto.

Contenido: [1 MCP oficial](#adr-1-mcp-oficial-de-dropi-en-lugar-de-la-api-heredada) · [2 buscar antes de crear](#adr-2-buscar-antes-de-crear) · [3 un clasificador](#adr-3-un-clasificador-y-un-punto-de-entrada) · [4 errores tipados](#adr-4-errores-tipados-y-regla-de-reintento) · [5 cotización](#adr-5-un-error-de-cotización-no-es-sin-cobertura) · [6 la IA](#adr-6-la-ia-no-decide-despachos-ni-cancelaciones) · [7 historial](#adr-7-historial-solo-agregado-con-traza-tool_call) · [8 simulador](#adr-8-simulador-en-la-capa-de-sesión-mcp) · [9 sondeo](#adr-9-sondeo-frente-al-webhook-de-dropi) · [10 TOON](#adr-10-parser-toon-propio) · [11 OAuth](#adr-11-oauth-con-tokens-en-la-base-de-datos) · [12 cola](#adr-12-arq-con-job_id-idempotente)

## ADR 1: MCP oficial de Dropi en lugar de la API heredada

- **Contexto.** Dropi ofrece una API de Integraciones (cliente heredado, pensado para sandbox) y un servidor MCP con OAuth. El hackatón es sobre el MCP, y el MCP expone ciudades, transportadoras, fletes y la huella del comprador que la API heredada no usa.
- **Decisión.** El camino normal es `McpDropi`. `get_dropi()` elige el cliente según la configuración: demo, MCP conectado, API heredada si hay `DROPI_INTEGRATION_KEY`, o un cliente nulo. La API heredada se conserva para sandbox y para los comandos de línea de `backend/app/cli.py`.
- **Consecuencias.** TuyOS depende de lo que el MCP expone: no hay herramienta para confirmar pedidos, resolver novedades, abrir casos CAS ni consultar el saldo (propuestas en [EVALUATION.md](../EVALUATION.md#9-propuestas-para-el-mcp-de-dropi)). En el MCP real, `wallet_balance` devuelve `None`.
- **Evidencia.** `backend/app/services/dropi.py:get_dropi`, `backend/app/services/dropi_mcp.py:McpDropi`, `backend/app/services/dropi_http.py:HttpDropi`.
- **Test.** `tests/test_dropi_mcp.py::test_get_dropi_selection`, `tests/test_dropi_mcp.py::test_wallet_balance_is_none`, `tests/test_dropi_http.py::test_get_dropi_is_disabled_without_key`.

## ADR 2: Buscar antes de crear

- **Contexto.** La app de Shopify para Dropi puede subir el pedido a Dropi por su cuenta, en estado `PENDIENTE CONFIRMACION`. Si TuyOS lo creara a ciegas, el cliente tendría dos pedidos y dos fletes.
- **Decisión.** `dispatch_confirmed` busca con `list_orders` (por teléfono y por nombre) antes de cada `create_order`. Si encuentra un pedido libre del cliente lo vincula; si todos son de otro pedido de TuyOS o están cancelados, pasa a revisión humana. Si no puede comprobar que no existe (excepción, o `list_orders` responde con error y nadie encuentra nada), no crea y reintenta al minuto siguiente.
- **Consecuencias.** Una llamada más por pedido. Un pedido del mismo cliente con otro contenido puede vincularse por error; por eso un pedido ya vinculado a otro de TuyOS nunca se reutiliza y un caso dudoso va a una persona.
- **Evidencia.** `backend/app/worker.py:dispatch_confirmed`, `backend/app/services/dropi_mcp.py:McpDropi.find_orders`.
- **Test.** `tests/test_dispatch_mcp.py::test_links_pending_dropi_order_instead_of_creating`, `tests/test_dispatch_mcp.py::test_creates_when_dropi_has_nothing`, `tests/test_dispatch_mcp.py::test_failed_lookup_never_creates`, `tests/test_dispatch_mcp.py::test_list_orders_tool_error_never_creates`, `tests/test_dropi_sync.py::test_dispatch_does_not_link_a_dropi_order_that_belongs_to_another`, `tests/test_demo_flow.py::test_shopify_already_uploaded_links_instead_of_creating`.

## ADR 3: Un clasificador y un punto de entrada

- **Contexto.** Dropi y sus transportadoras producen cientos de textos de estado, algunos con la codificación rota (`ENVO ADMITIDO`). Si cada módulo los interpretara por su cuenta, dos partes del sistema podrían discrepar sobre el mismo texto.
- **Decisión.** Una tabla exacta sobre el texto normalizado (`classify`) y una sola función (`apply_shipment`) que decide si el pedido cambia de estado y qué avisos corresponden. El despacho, la sincronización de 15 minutos, el webhook de Shopify y las herramientas de los agentes pasan por ahí.
- **Consecuencias.** Un texto nuevo de Dropi queda como desconocido: el pedido no cambia y el evento `dropi_status` se marca, hasta que alguien lo añada a la tabla. La tabla es mantenimiento continuo.
- **Evidencia.** `backend/app/services/dropi_status.py:classify`, `backend/app/services/shipments.py:apply_shipment`, `backend/tests/fixtures/dropi_statuses.txt` (<!-- metric:classifier_cases -->188<!-- /metric --> textos).
- **Test.** `tests/test_dropi_status.py::test_every_dropi_status_is_classified_or_informational` (un caso por cada texto del fixture), `tests/test_dropi_status.py::test_map_status_is_the_same_classifier_and_constant_reexported`, `tests/test_dropi_sync.py::test_unknown_text_keeps_state_and_flags_the_event`.

## ADR 4: Errores tipados y regla de reintento

- **Contexto.** «Dropi falló» no basta: un timeout se puede reintentar, un 401 no sirve reintentarlo y un rechazo («core rejected the request») repetido solo hace ruido o duplica.
- **Decisión.** Tres clases: `DropiUnavailable` (transitorio), `DropiAuthError` (sesión caída; no gasta intentos y levanta una alerta) y `DropiRejected` (Dropi respondió con un error; no se reintenta y conserva el detalle). La sesión MCP etiqueta cada fallo con `kind` (`auth`, `timeout`, `network`, `rejected`). Solo lo transitorio se reintenta: máximo 3 intentos con esperas de 2 y 10 minutos, y antes de cada intento se vuelve a buscar el pedido.
- **Consecuencias.** Un rechazo siempre requiere a una persona. Un error de una clase desconocida deja el pedido en revisión («verifica en Dropi que no exista antes de repetir») en lugar de reintentar a ciegas.
- **Evidencia.** `backend/app/services/dropi_errors.py:DropiRejected`, `backend/app/services/dropi_mcp.py:DropiMcpError`, `backend/app/worker.py:dispatch_confirmed`.
- **Test.** `tests/test_mcp_errors.py::test_jsonrpc_error_is_rejected_with_detail_and_not_retried`, `tests/test_mcp_errors.py::test_mcp_errors_map_to_typed_dropi_errors`, `tests/test_risk_dispatch.py::test_transient_failure_retries_with_backoff_then_gives_up`, `tests/test_risk_dispatch.py::test_rejected_goes_to_exception_with_full_detail_and_is_not_retried`, `tests/test_risk_dispatch.py::test_dead_session_keeps_confirmed_and_warns_once`.

## ADR 5: Un error de cotización no es «sin cobertura»

- **Contexto.** R4 bloquea un pedido cuando ninguna transportadora cubre el destino. Si una caída del MCP se leyera como «sin cobertura», cada caída bloquearía pedidos buenos.
- **Decisión.** `quote_shipping` distingue una respuesta válida sin transportadoras utilizables (devuelve `[]`: sin cobertura, bloquea) de un error de Dropi (lanza `DropiRejected`). `risk.assess` captura el error, omite R4 y deja la advertencia «R4 sin verificar» en un evento `risk_warning`; R3 sigue evaluándose. Lo mismo vale para R3: si la consulta de la huella falla se deja «R3 sin verificar»; un comprador sin historial no genera advertencia.
- **Consecuencias.** Con el MCP caído, R3 y R4 no protegen el margen: el pedido avanza con una advertencia que una persona debe mirar. Es una decisión a favor de no bloquear ventas por una falla ajena.
- **Evidencia.** `backend/app/services/dropi_mcp.py:McpDropi.quote_shipping`, `backend/app/services/risk.py:assess`.
- **Test.** `tests/test_mcp_errors.py::test_quote_errors_are_rejected_not_empty`, `tests/test_mcp_errors.py::test_all_carriers_with_error_means_no_coverage`, `tests/test_risk_dispatch.py::test_quote_failure_skips_r4_with_a_warning`, `tests/test_risk_dispatch.py::test_quote_failure_still_applies_r3`, `tests/test_risk_dispatch.py::test_no_coverage_blocks`, `tests/test_risk_dispatch.py::test_fingerprint_failure_leaves_an_r3_warning`, `tests/test_risk_dispatch.py::test_no_fingerprint_history_is_not_a_warning`.

## ADR 6: La IA no decide despachos ni cancelaciones

- **Contexto.** El asistente de chat (Claude) lee respuestas libres del cliente. Un modelo no debe poder crear pedidos en Dropi ni cancelar por una frase ambigua.
- **Decisión.** Las herramientas del asistente son siete y ninguna crea pedidos en Dropi (eso lo hace `dispatch_confirmed`, sin IA). `confirmar` solo registra que el cliente confirmó y exige datos válidos y reglas de riesgo; `solicitar_cancelacion` no cancela, deja el pedido en revisión para una persona; un texto ambiguo no confirma. Las herramientas respaldadas por Dropi solo se ofrecen si el MCP está conectado. Las acciones sensibles de los agentes externos (avisos, confirmar o cancelar antes del despacho, editar) solo se ejecutan por orden expresa del dueño y quedan firmadas con el nombre del agente.
- **Consecuencias.** Más casos pasan por una persona (cancelaciones, dudas). El asistente tiene un tope de rondas de herramientas y un texto fijo de respaldo si no puede responder.
- **Evidencia.** `backend/app/services/assistant.py:_confirmar`, `backend/app/services/assistant.py:_solicitar_cancelacion`, `backend/app/services/assistant.py:offered_tools`, `backend/app/agent_mcp.py:cambiar_estado_pedido`.
- **Test.** `tests/test_assistant_tools.py::test_ambiguous_text_is_not_a_confirmation`, `tests/test_assistant.py::test_confirm_refused_when_data_is_incomplete`, `tests/test_assistant.py::test_cancel_request_goes_to_human`, `tests/test_assistant_tools.py::test_dropi_tools_not_offered_when_mcp_not_connected`, `tests/test_assistant.py::test_agent_stops_after_six_rounds`, `tests/test_agent_orders.py::test_agent_cannot_touch_shipped_orders`.

## ADR 7: Historial solo-agregado con traza `tool_call`

- **Contexto.** Para auditar un pedido (por qué está en revisión, qué respondió Dropi) hace falta una historia que no se reescriba.
- **Decisión.** Todo cambio de estado y todo hecho relevante se registra como un evento nuevo del pedido (`add_event`; `set_status` guarda el estado anterior y el nuevo). Las llamadas del despacho (`list_orders`, `create_order`), las lecturas de `get_order` que traen un estado nuevo de Dropi y las herramientas del asistente dejan un evento `tool_call` con herramienta, argumentos sin datos largos, resumen en español de hasta 140 caracteres, `ok` y milisegundos; si falló, el error va limpio con `safe_error`. El panel los muestra en el historial. Los resultados de R3 y R4 se registran aparte, en `risk_assessed` y `risk_warning`.
- **Consecuencias.** La tabla de eventos crece con cada llamada. El código no edita ni borra eventos; la única excepción es que el barrido de envíos ajusta la hora de los eventos que acaba de crear. Un estado final (`delivered`, `returned`, `test`) no se sobrescribe: los cambios de Dropi solo quedan como evento.
- **Evidencia.** `backend/app/services/orders.py:add_event`, `backend/app/services/orders.py:set_status`, `backend/app/worker.py:_trace`, `frontend/src/app/tool-trace.ts`.
- **Test.** `tests/test_dispatch_mcp.py::test_links_pending_dropi_order_instead_of_creating` (verifica la traza), `tests/test_risk_dispatch.py::test_trace_error_is_sanitized_and_capped`, `tests/test_dropi_sync.py::test_sync_applies_changes_and_traces_only_on_change`, `tests/test_dropi_sync.py::test_delivered_stays_closed`.

## ADR 8: Simulador en la capa de sesión MCP

- **Contexto.** Para que cualquiera pruebe TuyOS sin cuentas de Shopify, WhatsApp ni Dropi, hace falta una demo. Una demo que reimplemente las reglas enseñaría un código distinto del real.
- **Decisión.** El simulador de Dropi (`DemoMcpSession`) reemplaza solo el transporte: contesta las mismas herramientas con el mismo texto TOON, y el cliente real (`McpDropi`), el parser, las reglas, el despacho y la sincronización corren sin cambios. Cuatro principios: P1 con `DEMO_MODE=false` nada cambia y `/api/demo/*` responde 404; P2 mismo código, simulador por debajo; P3 nada sale de la máquina (WhatsApp siempre simulado, sin llamadas a Shopify, `create_order` nunca llega al Dropi real, ni siquiera en modo híbrido); P4 datos ficticios (teléfonos `3000000xxx`, ids de Dropi desde `900000000`).
- **Consecuencias.** El simulador es una aproximación: sus respuestas no prueban que el Dropi real conteste igual. Mantenerlo en sincronía con el MCP es trabajo continuo. El saldo que devuelve es ficticio.
- **Evidencia.** `backend/app/services/demo_dropi.py:DemoMcpSession`, `backend/app/services/demo_dropi.py:DemoDropi`, `backend/app/services/demo_whatsapp.py`, `backend/app/api/demo.py`.
- **Test.** `tests/test_demo_config.py::test_demo_off_changes_nothing` (P1), `tests/test_demo_flow.py::test_full_flow_through_the_api` (P2), `tests/test_demo_flow.py::test_nothing_reaches_meta_or_the_real_dropi` (P3), `tests/test_demo_dropi.py::test_demo_ids` (P4), `tests/test_demo_api.py::test_outside_demo_every_route_is_the_usual_404`, `tests/test_demo_dropi.py::test_hybrid_routing_sends_lookups_to_the_real_mcp_but_never_orders`.

## ADR 9: Sondeo frente al webhook de Dropi

- **Contexto.** Dropi puede avisar cambios de estado por webhook, pero su documentación no describe el cuerpo ni una firma.
- **Decisión.** El estado se lee por sondeo: `get_order` cada 15 minutos para los pedidos abiertos. El webhook de Dropi es opcional (apagado si `DROPI_WEBHOOK_SECRET` está vacío): el secreto en la URL solo prueba que quien llama lo conoce, el cuerpo nunca se usa, y una llamada válida solo encola un barrido (con un `job_id` fijo y 20 segundos de espera, así que una ráfaga se junta en uno) que vuelve a leer el estado real.
- **Consecuencias.** Un cambio puede tardar hasta 15 minutos en verse (menos con el webhook activo). Una suscripción a cambios de estado en el MCP lo evitaría (propuesta en [EVALUATION.md](../EVALUATION.md#9-propuestas-para-el-mcp-de-dropi)).
- **Evidencia.** `backend/app/worker.py:sync_statuses`, `backend/app/services/sweep.py:sync_shipments`, `backend/app/api/webhooks_dropi.py:receive`.
- **Test.** `tests/test_webhook_dropi.py::test_valid_token_queues_one_debounced_sweep`, `tests/test_webhook_dropi.py::test_wrong_or_missing_token_is_rejected`, `tests/test_webhook_dropi.py::test_disabled_without_secret`, `tests/test_dropi_sync.py::test_sync_statuses_job_stores_last_sync`.

## ADR 10: Parser TOON propio

- **Contexto.** Las herramientas del MCP de Dropi devuelven texto en formato TOON (`clave: valor` y tablas `nombre[N]{col,col}:`), no JSON.
- **Decisión.** Un parser propio sin dependencias (`parse_toon`) convierte el texto en estructuras. Si el servidor envía `structuredContent`, se prefiere ese; si el SDK lo envuelve como un `result` de texto plano, se interpreta el texto.
- **Consecuencias.** Hay que mantener un parser. Un formato no previsto no revienta: el texto no interpretable vuelve como texto sin datos estructurados.
- **Evidencia.** `backend/app/services/dropi_mcp.py:parse_toon`, `backend/app/services/dropi_mcp.py:_to_result`.
- **Test.** `tests/test_dropi_mcp.py::test_parse_list_orders`, `tests/test_dropi_mcp.py::test_parse_quote_shipping_nulls_and_commas`, `tests/test_dropi_mcp.py::test_parse_edge_cases`, `tests/test_dropi_mcp.py::test_call_tool_prefers_structured_content`, `tests/test_dropi_mcp.py::test_text_wrapped_as_structured_result_is_parsed`.

## ADR 11: OAuth con tokens en la base de datos

- **Contexto.** El MCP de Dropi usa OAuth 2.1. La API y el worker son procesos distintos y los dos llaman al MCP; un token en memoria de un proceso no le sirve al otro, y un token en el `.env` no se puede refrescar.
- **Decisión.** TuyOS hace el flujo completo (descubrimiento, registro dinámico de cliente, PKCE S256, refresco) y guarda el estado de la conexión en la tabla `settings` (fila `dropi_mcp_auth`). Un token estático (`DROPI_MCP_TOKEN`) es una alternativa. Si el refresco falla, la conexión queda marcada como desconectada y se levanta una alerta.
- **Consecuencias.** Los tokens están en la base sin cifrar por la aplicación: quien lea la tabla `settings` los lee. Es un límite conocido (ver [SECURITY.md](../SECURITY.md)).
- **Evidencia.** `backend/app/services/mcp_oauth.py:McpOAuth`, `backend/app/services/mcp_oauth.py:SETTING_KEY`.
- **Test.** `tests/test_integrations.py::test_discovery_registration_and_authorize_url`, `tests/test_integrations.py::test_finish_exchanges_code_and_stores_tokens`, `tests/test_integrations.py::test_token_refresh_near_expiry`, `tests/test_integrations.py::test_failed_refresh_marks_disconnected`, `tests/test_integrations.py::test_finish_rejects_bad_and_expired_state`.

## ADR 12: arq con `job_id` idempotente

- **Contexto.** Shopify reintenta entregas, un trabajo puede encolarse dos veces y varios procesos pueden pedir el mismo siguiente paso.
- **Decisión.** Los trabajos se encolan con un `job_id` determinista (por ejemplo `process_new_order:<id>`, `send_confirmation:<id>`, o con la hora o el número de eventos cuando un paso legítimo puede repetirse); arq no encola dos trabajos con el mismo id. Además, el webhook de Shopify guarda cada id de entrega y procesa una sola vez, y `send_confirmation` toma un bloqueo de fila.
- **Consecuencias.** Un id mal elegido bloquearía un paso legítimo o permitiría un duplicado. La deduplicación depende de Redis.
- **Evidencia.** `backend/app/queue.py:ArqQueue`, `backend/app/worker.py:_follow_up`, `backend/app/api/webhooks_shopify.py:shopify_webhook`.
- **Test.** `tests/test_shopify_webhook.py::test_duplicate_delivery_is_processed_once` (la entrega repetida). No hay un test que ejercite la deduplicación por `job_id` contra Redis: los tests usan una cola falsa que solo registra el `job_id` (`backend/tests/conftest.py:FakeQueue`).
