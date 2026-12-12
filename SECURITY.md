# Seguridad

Este documento describe los controles que existen hoy, los límites conocidos y cómo reportar un problema. Cada control cita el código y el test que lo sostiene; lo que no está cubierto por un test se dice.

## Cómo reportar un problema

Usa **GitHub private vulnerability reporting** del repositorio (pestaña Security, «Report a vulnerability»). No publiques el problema en un issue ni incluyas datos reales de clientes, tokens ni contraseñas en el reporte.

## Controles

| Control | Cómo funciona | Evidencia | Test |
|---|---|---|---|
| Webhook de Shopify | Exige la firma HMAC del cuerpo; sin ella responde 401. Cada entrega (por id) se procesa una sola vez. | `backend/app/services/shopify.py:verify_hmac`, `backend/app/api/webhooks_shopify.py:shopify_webhook` | `tests/test_shopify_webhook.py::test_rejects_bad_signature`, `tests/test_shopify_webhook.py::test_duplicate_delivery_is_processed_once` |
| Webhook de WhatsApp | Verifica `X-Hub-Signature-256` (HMAC-SHA256 con el secreto de la app) con comparación en tiempo constante. | `backend/app/services/whatsapp.py:verify_signature` | `tests/test_whatsapp.py::test_rejects_bad_signature` |
| Webhook de Dropi | Apagado mientras `DROPI_WEBHOOK_SECRET` esté vacío. Con secreto, solo prueba que quien llama lo conoce: el cuerpo no se usa y la llamada solo encola un barrido que vuelve a leer el estado real. | `backend/app/api/webhooks_dropi.py:receive` | `tests/test_webhook_dropi.py::test_wrong_or_missing_token_is_rejected`, `tests/test_webhook_dropi.py::test_disabled_without_secret` |
| Panel | Una contraseña (`ADMIN_PASSWORD`) y una clave de firma (`SECRET_KEY`); sin ambas nadie entra. El token de sesión es un HMAC-SHA256 que dura 12 horas. | `backend/app/auth.py:check_password`, `backend/app/auth.py:require_auth` | `tests/test_auth.py::test_api_routes_require_login`, `tests/test_auth.py::test_login_wrong_password`, `tests/test_auth.py::test_token_roundtrip_and_tamper` |
| Servidor MCP para agentes | Apagado (404) mientras `AGENT_TOKEN` esté vacío; el token va en la ruta y se compara en tiempo constante. Las acciones sensibles se firman con el nombre del agente y no tocan pedidos despachados. | `backend/app/agent_mcp.py:AgentGate`, `backend/app/agent_mcp.py:cambiar_estado_pedido` | `tests/test_board.py::test_agent_endpoint_hidden_without_token`, `tests/test_agent_orders.py::test_agent_cannot_touch_shipped_orders` |
| Errores sin datos personales | Todo texto que llega a eventos y registros pasa por `safe_error`: sin teléfonos, correos ni tokens, y con tope de longitud. | `backend/app/services/dropi_errors.py:safe_error` | `tests/test_mcp_errors.py::test_safe_error_hides_phones_emails_and_tokens`, `tests/test_mcp_errors.py::test_safe_error_caps_the_length` |
| Trazas con teléfono abreviado | El despacho registra solo los últimos 4 dígitos en los argumentos de la traza; el simulador hace lo mismo. | `backend/app/worker.py:dispatch_confirmed` | `tests/test_demo_dropi.py::test_calls_are_logged_with_short_phones` (cubre el simulador) |
| Secretos fuera del código | Los secretos van en `.env`, que está en `.gitignore`; el repositorio solo incluye `.env.example` y `.env.demo.example`, sin valores. | `.gitignore` | (sin test; se revisa a mano) |
| Puertos locales | La API y el panel de `docker-compose.yml` escuchan en `127.0.0.1`; a internet se sale solo por el túnel opcional (perfil `tunnel`). | `docker-compose.yml` | (sin test) |
| Demo aislada | Con `DEMO_MODE=true` WhatsApp siempre es simulado, no se llama a Shopify y `create_order` nunca llega al Dropi real. Con `DEMO_MODE=false`, `/api/demo/*` responde 404. | `backend/app/api/demo.py`, `backend/app/services/demo_dropi.py:DemoMcpSession` | `tests/test_demo_flow.py::test_nothing_reaches_meta_or_the_real_dropi`, `tests/test_demo_api.py::test_outside_demo_every_route_is_the_usual_404` |
| Token de Meta de solo lectura | `META_ADS_TOKEN` solo necesita `ads_read` sobre la cuenta publicitaria (acceso parcial «Ver rendimiento»): TuyOS lee métricas y no puede cambiar campañas, presupuestos ni pagos. El token nunca aparece en errores ni en los registros de httpx. | `backend/app/services/meta_ads.py:fetch_insights` | `tests/test_meta_ads.py::test_error_text_is_spanish_and_never_has_the_token`, `tests/test_meta_ads.py::test_token_is_masked_in_the_http_logs` |
| Túnel de salida a Dropi | El perfil `egress` sale por SSH a un VPS propio con una llave de solo ese uso (`EGRESS_KEY`, montada de solo lectura) y no publica el puerto SOCKS en la máquina. | `docker-compose.yml`, `scripts/egress-loop.sh` | (sin test) |
| La IA con límites | El asistente de chat no crea pedidos en Dropi ni cancela: la petición de cancelación pasa a una persona y un texto ambiguo no confirma. | `backend/app/services/assistant.py:_confirmar`, `backend/app/services/assistant.py:_solicitar_cancelacion` | `tests/test_assistant.py::test_cancel_request_goes_to_human`, `tests/test_assistant_tools.py::test_ambiguous_text_is_not_a_confirmation` |

## Límites conocidos

- **Tokens de Dropi sin cifrar por la aplicación.** El estado de la conexión OAuth (incluidos los tokens) vive en la fila `dropi_mcp_auth` de la tabla `settings`; el código no los cifra. Quien lea la base los lee (`backend/app/services/mcp_oauth.py:SETTING_KEY`).
- **Sesión del panel sin revocación.** El token dura 12 horas (`backend/app/auth.py:TOKEN_TTL_SECONDS`) y no hay lista de revocación: cambiar `SECRET_KEY` invalida todos los tokens a la vez. El frontend guarda el token en `localStorage` (`frontend/src/app/api.ts`).
- **Una sola contraseña de administrador y una sola tienda.** No hay usuarios ni roles.
- **Sin bloqueo por intentos fallidos.** Un intento de acceso incorrecto espera 1 segundo antes de responder, pero no hay límite de intentos ni bloqueo (`backend/app/api/auth.py:login`).
- **Secretos en la URL.** El token del servidor MCP de agentes (`/agent/<AGENT_TOKEN>/mcp`) y el del webhook de Dropi (`?token=`) viajan en la URL; cualquier registro de acceso que guarde URLs completas los guardaría.
- **La protección contra DNS rebinding del servidor MCP de agentes está desactivada** en su configuración de transporte (`backend/app/agent_mcp.py:mcp_app`); el control de acceso es el token de la ruta.
- **Sin pruebas contra servicios reales.** Las pruebas usan dobles; no hay una prueba de seguridad automática contra Postgres, Redis ni el MCP real.
- **Alcance de la demo.** La demo es para una máquina local con contraseña `demo`: no la expongas a internet.
- **No hay auditoría externa** ni escaneo de dependencias automatizado en este repositorio.

## Qué hacer si se filtró un secreto

Rota el secreto en el servicio que lo emitió (Shopify, Meta, Dropi, el `AGENT_TOKEN` o `SECRET_KEY`), actualiza el `.env` y reinicia los procesos. Los tokens de Dropi se renuevan desconectando y volviendo a conectar la integración en el panel (Integraciones).
