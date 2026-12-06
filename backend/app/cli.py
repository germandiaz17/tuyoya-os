"""Operator commands. Run inside the api container:

    docker compose exec api python -m app.cli send-test +573001234567

`dropi-token` asks (in your terminal, nothing is stored) for the Dropi account email/password and
the integration identifier, and prints the permanent DROPI_INTEGRATION_KEY for the .env.
`wa-register` registers the WhatsApp number on the Cloud API (asks for the 6-digit PIN in your
terminal, nothing is stored) and subscribes the app to the account's webhooks. It reads the
WHATSAPP_TOKEN and WHATSAPP_PHONE_NUMBER_ID of the .env; add WHATSAPP_WABA_ID to subscribe.
`vapid-keys` prints the keys for phone notifications (Web Push).
`wa-templates` lists the account's WhatsApp templates with their review status and marks the ones
the .env uses; with `--crear` it submits for Meta's review every template of
app/services/templates.py that the account does not have yet. Needs WHATSAPP_TOKEN with the
whatsapp_business_management permission and WHATSAPP_WABA_ID.
`dropi-mcp-probe` prints what Dropi's MCP server advertises for OAuth (protected resource,
authorization server, whether clients can register themselves) and, when connected, its tool list.
`dropi-mcp-connect` prints the Dropi login URL (open it in a browser; Dropi redirects back to
PUBLIC_BASE_URL/api/integrations/dropi/callback, which stores the tokens).
`sync-dropi` runs the Dropi status sync once (the worker does it every 15 minutes) and prints
what changed, which Dropi texts TuyOS does not know and which orders Dropi no longer has.
`revalidate <#pedido>` re-runs the rules for one held order; if it passes, the worker sends the
WhatsApp confirmation at once.
`demo-seed [--reset]` fills the demo database with ten example orders (needs DEMO_MODE=true);
with --reset it first deletes the demo orders and the simulated Dropi.
`send-test` sends the confirmation template with sample data to one phone, to verify the
WhatsApp credentials and the template end to end. It creates no order.
"""

import asyncio
import sys

from app.config import get_settings
from app.services.whatsapp import WhatsAppError, get_whatsapp


async def send_test(phone: str) -> int:
    settings = get_settings()
    whatsapp = get_whatsapp()
    if not whatsapp.configured:
        print("Faltan WHATSAPP_TOKEN o WHATSAPP_PHONE_NUMBER_ID en el .env")
        return 1
    from app.services.templates import CONFIRMATION, get_template

    template = get_template(settings.whatsapp_template_confirmation, CONFIRMATION)
    try:
        wamid = await whatsapp.send_template(
            phone,
            template.name,
            settings.whatsapp_template_language,
            list(template.sample),
        )
    except WhatsAppError as exc:
        print(f"Error de WhatsApp: {exc}")
        return 1
    print(f"Enviado ({wamid}). Revisa el WhatsApp de {phone}.")
    return 0


async def wa_register() -> int:
    """Register the number on the Cloud API and subscribe the app to the WABA webhooks."""
    import getpass

    import httpx

    settings = get_settings()
    if not settings.whatsapp_token or not settings.whatsapp_phone_number_id:
        print("Faltan WHATSAPP_TOKEN o WHATSAPP_PHONE_NUMBER_ID en el .env")
        return 1
    pin = getpass.getpass("PIN de 6 dígitos para el número (no se muestra ni se guarda): ").strip()
    if not (pin.isdigit() and len(pin) == 6):
        print("El PIN debe tener exactamente 6 dígitos.")
        return 1
    base = f"https://graph.facebook.com/{settings.whatsapp_api_version}"
    headers = {"Authorization": f"Bearer {settings.whatsapp_token}"}
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            f"{base}/{settings.whatsapp_phone_number_id}/register",
            json={"messaging_product": "whatsapp", "pin": pin},
            headers=headers,
        )
        body = response.json() if response.content else {}
        if response.status_code >= 400:
            message = (body.get("error") or {}).get("message", "")
            print(f"No se pudo registrar el número ({response.status_code}): {message[:300]}")
            return 1
        print(f"Número registrado: {body}")
        if settings.whatsapp_waba_id:
            sub = await client.post(
                f"{base}/{settings.whatsapp_waba_id}/subscribed_apps", headers=headers
            )
            print(f"Suscripción de la app a la cuenta ({sub.status_code}): {sub.text[:200]}")
        else:
            print("Sin WHATSAPP_WABA_ID en el .env: no se suscribió la app a los webhooks.")
    return 0


def vapid_keys() -> int:
    from app.services.push import generate_keys

    public, private = generate_keys()
    print("Copia estas dos líneas en tu .env (no las compartas por chat):")
    print(f"VAPID_PUBLIC_KEY={public}")
    print(f"VAPID_PRIVATE_KEY={private}")
    return 0


async def dropi_token() -> int:
    """Login with the Dropi account and create the permanent integration token (once)."""
    import getpass

    import httpx

    settings = get_settings()
    if not settings.dropi_white_brand_id:
        print("Falta DROPI_WHITE_BRAND_ID en el .env")
        return 1
    email = input("Correo de la cuenta Dropi: ").strip()
    password = getpass.getpass("Contraseña (no se muestra ni se guarda): ")
    shop_name = input("Nombre de la tienda [TuyoYa]: ").strip() or "TuyoYa"
    shop_type = input("Identificador de integración (shop_type) que te dio Dropi: ").strip()
    base = settings.dropi_base_url.rstrip("/")
    async with httpx.AsyncClient(proxy=settings.dropi_proxy or None, timeout=30) as client:
        login = await client.post(
            f"{base}/login",
            json={
                "email": email,
                "password": password,
                "white_brand_id": settings.dropi_white_brand_id,
            },
        )
        token = login.json().get("token") if login.status_code < 400 else None
        if not token:
            detail = ""
            try:
                detail = str((login.json() or {}).get("message") or "")
            except ValueError:
                pass
            print(f"No se pudo iniciar sesión en Dropi ({login.status_code}): {detail[:200]}")
            return 1
        created = await client.post(
            f"{base}/shops/store",
            headers={"Authorization": f"Bearer {token}"},
            json={"name": shop_name, "shop_type": {"shop_type": shop_type}},
        )
    objects = (created.json() or {}).get("objects") or {}
    key = objects.get("token") if created.status_code < 400 else None
    if not key:
        print(f"No se pudo crear el token ({created.status_code}): {created.text[:200]}")
        return 1
    print("Listo. Copia esta línea en tu .env (no la compartas por chat):")
    print(f"DROPI_INTEGRATION_KEY={key}")
    return 0


async def dropi_probe(city: str = "Soacha", department: str = "Cundinamarca") -> int:
    """Read-only check against the Dropi sandbox: prints the raw shape of cities and the quote.

    Nothing secret is printed. Paste the output so the response parsers can be confirmed.
    """
    import json

    from app.services.dropi_http import DropiError, HttpDropi, _items

    settings = get_settings()
    dropi = HttpDropi(settings)
    if not dropi.configured:
        print("Falta DROPI_INTEGRATION_KEY en el .env (genéralo con dropi-token).")
        return 1

    def show(title: str, data: object, limit: int = 1500) -> None:
        print(f"\n== {title}")
        print(json.dumps(data, ensure_ascii=False, indent=1)[:limit])

    try:
        departments = await dropi._call("GET", "/department")
        items = departments.get("objects") if isinstance(departments, dict) else departments
        show("departamentos (primeros)", (items or [])[:2])
        wanted = department.upper()
        dept_id = next(
            (d.get("id") for d in (items or []) if str(d.get("name", "")).upper() == wanted),
            None,
        )
        raw = await dropi._call(
            "POST", "/trajectory/bycity", {"rate_type": "CON RECAUDO", "department_id": dept_id}
        )
        cities = _items(raw)
        print(f"\n== {len(cities)} ciudades en {department}")
        hits = [c for c in cities if city[:4].upper() in str(c.get("name", "")).upper()]
        show(
            f"coincidencias con '{city[:4]}' (sin precios)",
            [{k: v for k, v in c.items() if k not in ("precios", "zip_codes")} for c in hits[:3]],
            2500,
        )
        dane = await dropi._city_dane(city, department)
        print(f"\n== DANE de {city}, {department}: {dane}")
        if not dane:
            print("No se encontró la ciudad: revisar la respuesta de /trajectory/bycity.")
            return 1
        sender = settings.dropi_sender_dane or dane
        if not settings.dropi_sender_dane:
            print(f"(DROPI_SENDER_DANE vacío: uso {dane} como origen solo para esta prueba)")
        quote = await dropi._call(
            "POST",
            "/orders/cotizaEnvioTransportadoraV2",
            {
                "EnvioConCobro": True,
                "amount": 79900,
                "ciudad_destino": {"cod_dane": dane},
                "ciudad_remitente": {"cod_dane": sender},
            },
        )
        show("cotización cruda", quote, 3000)
    except DropiError as exc:
        print(f"Error de Dropi: {exc}")
        return 1
    return 0


async def dropi_test_order(
    product_id: int = 1434087, price: int = 79900, guide: bool = False
) -> int:
    """Create ONE fake order in the Dropi sandbox and read it back. Sandbox data only."""
    import time

    from app.services.dropi import DropiOrderRequest
    from app.services.dropi_http import DropiError, HttpDropi

    settings = get_settings()
    if "test-api" not in settings.dropi_base_url:
        print("Esto solo corre contra el sandbox (DROPI_BASE_URL con test-api). Abortado.")
        return 1
    dropi = HttpDropi(settings)
    if not dropi.configured:
        print("Falta DROPI_INTEGRATION_KEY en el .env.")
        return 1
    stamp = str(int(time.time()))
    request = DropiOrderRequest(
        name="Prueba",
        surname="Sandbox",
        phone="3000000000",
        address="Calle 1 # 1-1 Barrio Prueba",
        department="Cundinamarca",
        city="Soacha",
        products=[{"id": product_id, "price": price, "quantity": 1}],
        shop_order_id=f"TEST-{stamp}",
        shop_order_number=f"#TEST-{stamp}",
        total_order=price,
    )
    try:
        quotes = await dropi.quote_shipping("Soacha", "Cundinamarca", request.products)
        print("fletes:", [(q.carrier, q.cost, q.carrier_id) for q in quotes])
        created = await dropi.create_order(request)
        print(f"pedido creado en el sandbox: id={created.dropi_id} estado={created.status}")
        if guide:
            print("guía solicitada, estado:", await dropi.generate_guide(created.dropi_id))
        for order in await dropi.get_orders([created.dropi_id]):
            print(f"leído de vuelta: estado={order.status} guía={order.tracking_code}")
    except DropiError as exc:
        print(f"Error de Dropi: {exc}")
        return 1
    return 0


async def wa_templates(create: bool = False) -> int:
    """List the WABA templates with their status; with create=True submit the missing ones."""
    import httpx

    from app.services.templates import TEMPLATES

    settings = get_settings()
    if not settings.whatsapp_token or not settings.whatsapp_waba_id:
        print("Faltan WHATSAPP_TOKEN o WHATSAPP_WABA_ID en el .env")
        return 1
    base = f"https://graph.facebook.com/{settings.whatsapp_api_version}"
    url = f"{base}/{settings.whatsapp_waba_id}/message_templates"
    headers = {"Authorization": f"Bearer {settings.whatsapp_token}"}
    params = {"limit": 100, "fields": "name,status,category,components"}
    async with httpx.AsyncClient(timeout=30) as client:
        listing = await client.get(url, headers=headers, params=params)
        if listing.status_code >= 400:
            print(f"No se pudo listar ({listing.status_code}): {listing.text[:300]}")
            return 1
        existing = {t["name"] for t in listing.json().get("data", [])}
        if create:
            pending = [t for t in TEMPLATES if t.name not in existing]
            if not pending:
                print("Meta ya tiene todas las plantillas del catálogo.")
            for template in pending:
                components: list[dict] = [
                    {
                        "type": "BODY",
                        "text": template.body,
                        "example": {"body_text": [list(template.sample)]},
                    }
                ]
                if template.buttons:
                    buttons = [{"type": "QUICK_REPLY", "text": b} for b in template.buttons]
                    components.append({"type": "BUTTONS", "buttons": buttons})
                response = await client.post(
                    url,
                    headers=headers,
                    json={
                        "name": template.name,
                        "language": settings.whatsapp_template_language,
                        "category": "UTILITY",
                        "components": components,
                    },
                )
                body_json = response.json() if response.content else {}
                if response.status_code >= 400:
                    err = body_json.get("error") or {}
                    detail = err.get("error_user_msg") or err.get("message", "")
                    print(f"{template.name}: ERROR {response.status_code} {detail[:300]}")
                else:
                    print(f"{template.name}: enviada a revisión ({body_json.get('status', '?')})")
            listing = await client.get(url, headers=headers, params=params)
    in_use = {
        settings.whatsapp_template_confirmation,
        settings.whatsapp_template_reminder,
        settings.whatsapp_template_missing_data,
        settings.whatsapp_template_office,
    }
    print()
    for t in listing.json().get("data", []):
        mark = "  <- en uso (.env)" if t["name"] in in_use else ""
        print(f"{t['name']}  [{t['status']}]  {t.get('category', '')}{mark}")
        for c in t.get("components", []):
            if c.get("type") == "BODY":
                print("   " + c.get("text", "").replace("\n", " / "))
    return 0


async def dropi_mcp_probe() -> int:
    from app.services.dropi_mcp import DropiMcpError, get_dropi_mcp
    from app.services.mcp_oauth import McpOAuth, McpOAuthError

    settings = get_settings()
    print(f"MCP: {settings.dropi_mcp_url}")
    oauth = McpOAuth(settings)
    try:
        found = await oauth.discover()
    except McpOAuthError as exc:
        print(f"Descubrimiento OAuth: {exc}")
    else:
        print(
            f"Recurso protegido: {found.resource_metadata or '(sin metadatos; se asume el origen)'}"
        )
        print(f"Servidor de autorización: {found.authorization_server}")
        print(f"Metadatos AS (claves): {', '.join(sorted(found.metadata))}")
        print(f"Registro dinámico de clientes: {'sí' if found.can_register else 'NO'}")
        print(f"Scopes: {' '.join(found.scopes) or '(ninguno anunciado)'}")
    session = get_dropi_mcp()
    if not session.configured:
        print("Dropi MCP no está conectado (panel -> Integraciones, o dropi-mcp-connect).")
        return 0
    try:
        for tool in await session.list_tools():
            print(f"  {tool['name']}: {tool['description'][:80]}")
    except DropiMcpError as exc:
        print(f"No pude listar las herramientas: {exc}")
        return 1
    return 0


async def dropi_mcp_connect() -> int:
    from app.services.mcp_oauth import McpOAuth, McpOAuthError

    try:
        url = await McpOAuth(get_settings()).start()
    except McpOAuthError as exc:
        print(str(exc))
        return 1
    print("Abre este enlace en el navegador e inicia sesión en Dropi:\n")
    print(url)
    return 0


async def sync_dropi() -> int:
    from app.db import SessionLocal
    from app.services.dropi import get_dropi
    from app.services.sweep import sync_shipments

    dropi = get_dropi()
    if not dropi.configured:
        print("Dropi no está conectado (Integraciones -> Dropi).")
        return 1
    async with SessionLocal() as session:
        result = await sync_shipments(session, dropi)
    print(f"Revisados: {result['checked']}")
    for c in result["changed"]:
        print(f"  {c['name']}: {c['from']} -> {c['to']}  (Dropi: {c['dropi']})")
    if not result["changed"]:
        print("Sin cambios.")
    for raw in sorted(set(result["unknown"])):
        print(f"  Estado de Dropi desconocido: {raw}")
    for name in result["missing_in_dropi"]:
        print(f"  No está en Dropi: {name}")
    return 0


async def revalidate(name: str) -> int:
    """Re-run the rules for one held order (e.g. after adding its product to the Dropi map).
    If it passes, the worker sends the WhatsApp confirmation right away."""
    import time

    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Order
    from app.queue import ArqQueue

    name = name if name.startswith("#") else f"#{name}"
    async with SessionLocal() as session:
        order = (
            await session.execute(select(Order).where(Order.shopify_name == name))
        ).scalar_one_or_none()
    if order is None:
        print(f"No encontré el pedido {name}")
        return 1
    print(f"{name}: estado actual {order.status.value} ({order.status_reason})")
    await ArqQueue().enqueue("revalidate_order", order.id, f"cli{int(time.time())}",
                             job_id=f"revalidate_order:{order.id}:cli{int(time.time())}")
    print("Revalidación en cola: si pasa las reglas, TuyOS envía la confirmación por WhatsApp.")
    return 0


async def demo_seed(reset: bool = False) -> int:
    from app.config import get_settings

    if not get_settings().demo_mode:
        print("Activa DEMO_MODE=true")
        return 1
    from app.db import SessionLocal
    from app.queue import get_queue
    from app.services.demo import DemoError, reset_demo
    from app.services.demo_seed import seed

    if reset:
        try:
            async with SessionLocal() as session:
                deleted = await reset_demo(session)
        except DemoError as exc:
            print(exc.detail)
            return 1
        print(f"Datos de demo borrados ({deleted} pedidos).")
    result = await seed(get_queue())
    if not result["created"]:
        print("ya hay datos de demo")
        return 0
    print(f"Datos de demo creados: {result['created']} pedidos.")
    for name, status in result["orders"].items():
        print(f"  {name}: {status}")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[1] == "vapid-keys":
        return vapid_keys()
    if len(argv) >= 2 and argv[1] == "dropi-test-order":
        return asyncio.run(dropi_test_order(guide="--guide" in argv))
    if len(argv) == 2 and argv[1] == "dropi-probe":
        return asyncio.run(dropi_probe())
    if len(argv) == 2 and argv[1] == "dropi-token":
        return asyncio.run(dropi_token())
    if len(argv) == 2 and argv[1] == "wa-register":
        return asyncio.run(wa_register())
    if len(argv) >= 2 and argv[1] == "wa-templates":
        return asyncio.run(wa_templates(create="--crear" in argv))
    if len(argv) == 2 and argv[1] == "dropi-mcp-probe":
        return asyncio.run(dropi_mcp_probe())
    if len(argv) == 2 and argv[1] == "dropi-mcp-connect":
        return asyncio.run(dropi_mcp_connect())
    if len(argv) == 2 and argv[1] == "sync-dropi":
        return asyncio.run(sync_dropi())
    if len(argv) == 3 and argv[1] == "revalidate":
        return asyncio.run(revalidate(argv[2]))
    if len(argv) >= 2 and argv[1] == "demo-seed":
        return asyncio.run(demo_seed(reset="--reset" in argv))
    if len(argv) == 3 and argv[1] == "send-test":
        return asyncio.run(send_test(argv[2]))
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
