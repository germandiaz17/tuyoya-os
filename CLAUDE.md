# CLAUDE.md — contexto para trabajar en TuyOS

Léelo completo antes de tocar código. Después lee `PLAN_SAAS.md` (el plan vigente),
`docs/ARCHITECTURE.md`, `docs/DECISIONS.md`, `docs/CODEMAP.md` y `docs/TESTING.md`.

## Quién y qué

- Dueño: **Germán Díaz** (fullstack, Python/FastAPI/Angular). Escríbele en **español**, corto y
  directo. El código, los nombres y los comentarios van en **inglés**; los textos que ve el usuario,
  en español de Colombia.
- **TuyOS** es el centro de operaciones de **TuyoYa**, su tienda de dropshipping contraentrega en
  Colombia (Shopify + formulario contraentrega Releasit + Dropi + Meta Ads). Confirma pedidos por
  WhatsApp, pide datos faltantes, evalúa el riesgo del comprador (semáforo), crea el pedido en Dropi
  por MCP, elige transportadora por efectividad real, sigue el envío, gestiona novedades, mide stock
  del proveedor y la ganancia real por producto (Meta + Dropi). Tiene servidor MCP propio para
  agentes de IA (`backend/app/agent_mcp.py`, 22 herramientas, usado por Claude y Claude Duet).
- Fue la entrega de Germán a la **Hack-atón de Dropi** (repo público
  github.com/germandiaz17/tuyoya-os, video de 60 s). Si queda finalista, presenta el 14-dic-2026.

## El objetivo ahora: TuyOS como SaaS (rama `saas`)

Convertir TuyOS en un producto multi-tienda que cualquier dropshipper contraentrega de Dropi pueda
pagar y tener operando el mismo día. Plan completo y fases en `PLAN_SAAS.md`. Resumen de decisiones
ya tomadas con Germán:

1. **Cero fricción, plug and play. Es la regla número uno.** El cliente nunca ve una credencial
   (ni API keys, ni URLs de MCP, ni tokens, ni .env). Solo paga (o es de los primeros de la beta),
   pulsa botones "Conectar", responde 3 preguntas y TuyOS queda operando, adaptado a su negocio.
   Lo que no se pueda automatizar lo resolvemos nosotros desde una consola interna, solo como último
   recurso. Si una decisión técnica le agrega un paso al cliente, busca otra.
   - IA: clave de plataforma nuestra, costo incluido en el plan, medición y tope por tienda.
   - Shopify: app pública con OAuth (instalar con un clic), webhooks automáticos.
   - Dropi: el OAuth del MCP que ya existe (`services/mcp_oauth.py`), por tienda.
   - WhatsApp: TuyOS como **Tech Provider de Meta** con Embedded Signup; plantillas creadas y
     enviadas a aprobación automáticamente. Mientras llega la aprobación de Meta: onboarding asistido.
   - Meta Ads: Facebook Login for Business (`ads_read`), mapeo automático de campañas a productos.
   - Reglas del negocio: valores por defecto + 3 preguntas (zonas sin despacho, flete desde el que
     se revisa el pedido, horario sin mensajes).
2. **Arquitectura robusta**: una base de datos compartida, `tenant_id` en toda fila de negocio,
   aislamiento doble (sesión con filtro por tienda en la app + Row-Level Security en Postgres).
   Credenciales cifradas en reposo, nunca devueltas por la API ni escritas en logs. Jobs del worker
   siempre con `tenant_id`, con reparto justo y límites por tienda.
3. **TuyoYa es la tienda #1** y debe seguir funcionando en cada fase (migración con backfill).
4. **Comercial**: prueba gratis de 14 días sin tarjeta (hasta 300 pedidos), luego mensualidad
   (propuesta: Emprendedor $149.000 / Pro $349.000 / Operación $799.000 COP). Primeros 10 clientes
   fundadores con 50 % de descuento de por vida. La beta sale de los grupos de proveedores y
   dropshippers de Germán, desde ~12-ene-2027. Ángulo de venta: "tu equipo de operación
   contraentrega, sin contratar a nadie" (entregas, no mensajes). Dropi es el posible socio o
   comprador a futuro.
5. **Pendientes que solo puede hacer Germán**: verificación del negocio en Meta + solicitud de Tech
   Provider, cuenta de Shopify Partner, nombre/empresa (SAS) del producto, pasarela de cobro
   recurrente en COP (por decidir: Wompi, Mercado Pago u otra).

## Cómo trabajamos

- **Flujo de desarrollo** (pedido por Germán): tú (Opus) planificas y divides el trabajo por fases y
  agentes; luego lanzas subagentes con **Sonnet** que construyen según ese plan; tú verificas.
- Cada fase termina con: `make test` (pytest), `make lint` (ruff), `bash scripts/verify_claims.sh`
  (debe decir `verify_claims: OK`; usa `--fix` si cambiaron métricas o conteos), y
  `python scripts/gen_codemap.py --check` (o `--write`). Si cambian endpoints: `make openapi`.
  Hoy hay ~1.090 tests; las pruebas de aislamiento entre tiendas son obligatorias en la fase 1.
- Ramas: `develop` es la que corre en el servidor de Germán (producción de TuyoYa); `main` es la
  pública; trabaja en **`saas`**. Commits con el trailer
  `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- **Nunca hagas push** de las ramas locales `chat-asistente-fase1` ni `main-anterior` (tienen
  teléfonos reales de clientes en pruebas viejas).
- Germán usa **fish**: si le das comandos, en una línea encadenados con `; and`, sin heredocs.

## Servidor y producción (no romperlo)

- Servidor: ThinkPad T470 con CachyOS, repo en `~/Projects/tuyoya-os`, docker compose con perfiles
  `tunnel` (ngrok, URL pública) y `egress` (proxy SOCKS por un VPS con IP fija). Levantar:
  `docker compose --profile tunnel --profile egress up -d --build`. **Nunca** `down -v` (borra la base).
- TuyoYa está operando en vivo desde `develop`. Para desarrollar `saas` usa un clon aparte o un
  proyecto de compose con otro nombre y otros puertos, para no tocar la base ni los contenedores de
  producción. Hay modo demo (`make demo`, `.env.demo.example`) para probar sin datos reales.

## Reglas de seguridad y de negocio que no cambian

- Secretos solo en `.env`; nunca en git ni en el chat. Las contraseñas y tokens los escribe Germán.
- Nunca enviar mensajes desde el WhatsApp personal de Germán.
- Nada de mover dinero, comprar ni activar campañas de Meta por iniciativa propia.
- Nunca crear pedidos de prueba en Dropi o Shopify reales sin su OK; antes de crear un pedido en
  Dropi, verificar que no exista.
- Datos de compradores: nunca en commits, capturas ni fixtures; la ley de datos de Colombia
  (Ley 1581) aplica al SaaS (política de tratamiento, borrado al cancelar, sin compartir entre tiendas).

## Estado al 13-dic-2026

- `develop` = `main` (+ commit `7fcf832`: herramientas para Duet `pendientes`, `brief_diario`,
  `reintentar`). Rama `saas` recién creada con `PLAN_SAAS.md` y este archivo.
- Siguiente paso: **Fase 1 del plan** (tenancy core: tabla `tenants`, `tenant_id` + migración con
  backfill de TuyoYa como tienda 1, sesión por tienda, RLS, worker con tenant, tests de aislamiento).
