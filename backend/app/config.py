"""Runtime settings: one `Settings` class read from environment variables and `.env`.

Why: every secret and threshold lives in the environment, never in code.
Sections (in field order): database and Redis, panel login, Shopify, test-order tags (R12),
WhatsApp Cloud API and templates, agent token, quiet hours, R1/R5 zones, reminders, shipment
sweeps, Web Push, Dropi rules R3/R4, Dropi (MCP, legacy API, product map), stock thermometer,
Meta Ads and metrics, carrier choice, assistant, demo.
Invariants:
- Defaults are safe: an empty secret leaves that integration off (panel locked, agent endpoint 404).
- With DEMO_MODE=true `_demo_defaults` fills only what the .env left unset: admin password
  "demo", a random secret key, sync_auto_notices on and a 2 s reply debounce.
On failure: unparsable JSON in the product map yields an empty map (no Dropi equivalent).
Tests: tests/test_demo_config.py
"""

import secrets
from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration. Secrets come from the environment (.env), never from code."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    database_url: str = "postgresql+asyncpg://tuyoya:tuyoya@localhost:5432/tuyoya"
    redis_url: str = "redis://localhost:6379/0"

    # Panel login. Both must be set in .env; empty means the panel API is locked.
    admin_password: str = ""
    secret_key: str = ""

    # Shopify custom app: used to verify webhook signatures.
    shopify_webhook_secret: str = ""
    shopify_shop_domain: str = ""
    # Dev Dashboard app "TuyoYa OS": client credentials grant -> 24h Admin API token.
    shopify_client_id: str = ""
    shopify_client_secret: str = ""
    shopify_api_version: str = "2026-10"

    # Orders carrying any of these tags are test orders and never reach Dropi (rule R12).
    test_order_tags: str = "prueba,test"

    # WhatsApp Cloud API (Meta). Test number now; the business number replaces these later.
    whatsapp_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_waba_id: str = ""  # account id; used by wa-register to subscribe the webhooks
    whatsapp_app_secret: str = ""  # signs webhook deliveries (X-Hub-Signature-256)
    whatsapp_verify_token: str = ""  # echoed back when Meta verifies the webhook URL
    whatsapp_api_version: str = "v24.0"
    whatsapp_template_confirmation: str = "confirmacion_pedido"
    whatsapp_template_missing_data: str = "datos_faltantes"
    whatsapp_template_reminder: str = "recordatorio_confirmacion"
    whatsapp_template_office: str = "recogida_oficina"
    whatsapp_template_language: str = "es"

    # Quiet hours off: customers buy at night and expect an answer right away.
    # Set e.g. 7 and 21 to hold automatic messages overnight.
    # TuyoYa AI agents reach TuyOS at /agent/<agent_token>/mcp. Empty = endpoint off.
    agent_token: str = ""
    quiet_before_hour: int = 0
    quiet_after_hour: int = 24

    # R1: orders whose department or city contains any of these are blocked (freight too high).
    blocked_zones: str = "amazonas,san andres,providencia"
    # R5: urban addresses must say the neighborhood (barrio).
    require_neighborhood: bool = True

    # Reminders for orders waiting on the customer's confirmation, counted from the moment the
    # confirmation was sent. After the last one, the order goes to human review.
    reminder_first_hours: int = 12
    reminder_second_hours: int = 24
    reminder_expire_hours: int = 48

    # Shipment sweeps (Dropi): thresholds, counted in days since the status last changed.
    dispatched_stalled_days: int = 4
    transit_stalled_days: int = 8
    office_risk_days: int = 5
    wallet_min_balance: int = 25000
    # Orders confirmed in Dropi that still have no guide after this many days are reported.
    awaiting_guide_stalled_days: int = 1
    # The 15-minute Dropi sync queues customer notices only when this is on.
    sync_auto_notices: bool = False

    # Web Push (phone notifications). Generate keys with: python -m app.cli vapid-keys
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = "mailto:admin@tuyoya.local"

    # Folder (mounted read-only) where the `backup` service writes dumps and last_backup.json.
    backup_dir: str = "/backups"

    # Dropi rules. R4: an order is held for review if returning it could cost more than this
    # (freight x factor; use factor 2 if Dropi also charges the return trip). R3: held if the
    # buyer's return probability (0-100, Dropi fingerprint) reaches the limit.
    max_return_loss: int = 30000
    return_loss_factor: float = 1.0
    max_return_probability: int = 70
    # Profitability (traffic light). What Dropi charges us per product unit (JSON, Dropi product id
    # -> COP): the first source; products missing here are looked up with Dropi's catalog.
    dropi_product_cost: str = (
        '{"2106565": 13500, "2325604": 30000, "1893918": 32000, "2293984": 28000}'
    )
    # A buyer without Dropi history is assumed to deliver this % of the time (the rest returns).
    default_delivery_probability: int = 70
    # R6: an expensive freight needs a reliable buyer. Above `high_freight` pesos, an order
    # whose buyer delivers under `high_freight_min_delivery` % (Dropi fingerprint) waits.
    high_freight: int = 25000
    high_freight_min_delivery: int = 50
    # Dropi Integrations API. The key (permanent) comes from `python -m app.cli dropi-token`;
    # without it Dropi stays disabled. Test base URL until Dropi certifies the integration.
    # SOCKS proxy for every Dropi API call (fixed-IP exit through the VPS). Empty = direct.
    dropi_proxy: str = ""
    dropi_base_url: str = "https://test-api.dropi.co/integrations"
    dropi_integration_key: str = ""
    # Only for the legacy `dropi-token` CLI (Integrations API); Dropi provides it. Not for the MCP.
    dropi_white_brand_id: str = ""
    # 8-digit cod_dane (as in Dropi's city list) of the city the products ship from.
    dropi_sender_dane: str = ""
    # Origin DANE per Dropi product id (JSON), e.g. {"2106565": "76001000"}. The product's own
    # warehouse decides the freight, so add one entry per product you launch. Falls back to
    # DROPI_SENDER_DANE when a product is not listed.
    dropi_origin_danes: str = "{}"
    # Secret in the webhook URL (?token=...). Empty = webhook disabled.
    dropi_webhook_secret: str = ""

    # Dropi's official MCP server. Normally connected with the OAuth login of the panel
    # (Integraciones); DROPI_MCP_TOKEN is an optional static bearer used when there is no login.
    dropi_mcp_url: str = "https://mcp.dropi.co/mcp"
    dropi_mcp_token: str = ""
    # Public https URL of the panel/API (OAuth redirect URI). Empty = https://<NGROK_DOMAIN>.
    public_base_url: str = ""
    ngrok_domain: str = ""

    # Shopify product title keyword -> Dropi product id (JSON).
    dropi_product_map: str = (
        '{"candela": 2106565, "bloom": 2133430, "olla freidora": 1893918, '
        '"kit figura": 2325604, "polo": 2293984}'
    )

    # Product keywords (from dropi_product_map) whose Shopify SKU is a Dropi variation id.
    dropi_variable_keys: str = "polo"

    # Stock thermometer: days of operation left with the supplier's stock in Dropi. A product is
    # "watch" under `stock_watch_days`, "risk" under `stock_risk_days`, "critical" under
    # `stock_critical_days` or below `stock_min_units` units. The own sales speed looks back
    # `stock_window_days`; snapshots older than `stock_keep_days` are deleted.
    stock_watch_days: int = 14
    stock_risk_days: int = 7
    stock_critical_days: int = 3
    stock_min_units: int = 20
    stock_window_days: int = 7
    stock_keep_days: int = 60

    # Meta Marketing API (ad spend and delivery per campaign and day). Empty token = Meta off.
    # The token needs `ads_read` on the ad account; it is only ever sent to graph.facebook.com.
    meta_ads_token: str = ""
    meta_ad_account_id: str = "act_38975436942070495"
    meta_api_version: str = "v21.0"
    # The hourly sync re-reads this many recent days (Meta revises them); 90 if the table is empty.
    meta_sync_days: int = 3
    # Campaign name words -> product key (JSON). Only keys that exist in the product map are used,
    # and each key itself always matches. Manual assignments in the panel win over these.
    meta_campaign_aliases: str = (
        '{"candela": ["candela", "crema"], "polo": ["polo"], "kit figura": ["figura", "kit"], '
        '"bloom": ["bloom"], "olla freidora": ["olla", "freidora"]}'
    )
    # Carrier choice (carrier study): "entrega" = the carrier with the best smoothed delivery
    # probability (ties within `carrier_p_tie` points go to the better expected profit, then the
    # cheaper); "ganancia" = best expected profit; "barata" = always the cheapest (old behavior).
    # `carrier_prior_strength` = how many "virtual" orders at DEFAULT_DELIVERY_PROBABILITY each
    # carrier starts with (shrinkage: a few orders cannot beat many).
    carrier_policy: str = "entrega"
    carrier_prior_strength: float = 8.0
    carrier_p_tie: float = 3.0
    # Metrics module: freight assumed when an order has no risk assessment (COP), and Dropi's
    # commission as a % of the order revenue.
    metrics_default_freight: int = 12000
    dropi_commission_pct: float = 0.0

    # Chat assistant (Claude) that reads customer replies and fills in missing order data.
    anthropic_api_key: str = ""
    assistant_model: str = "claude-haiku-5-5"
    # Wait this long after a customer message before answering, so several quick messages
    # are read together.
    reply_debounce_seconds: int = 12

    timezone: str = "America/Bogota"

    # Demo mode: WhatsApp, Shopify and Dropi writes are simulated; nothing leaves the machine.
    demo_mode: bool = False
    demo_seed_on_start: bool = True

    @model_validator(mode="after")
    def _demo_defaults(self) -> "Settings":
        """Demo conveniences; never override what the .env sets explicitly."""
        if not self.demo_mode:
            return self
        if not self.admin_password:
            self.admin_password = "demo"
        if not self.secret_key:
            self.secret_key = secrets.token_hex(32)
        if "sync_auto_notices" not in self.model_fields_set:
            self.sync_auto_notices = True
        if "reply_debounce_seconds" not in self.model_fields_set:
            self.reply_debounce_seconds = 2
        return self

    @property
    def demo_password_hint(self) -> str | None:
        return "demo" if self.demo_mode and self.admin_password == "demo" else None

    @property
    def test_tags(self) -> set[str]:
        return {t.strip().lower() for t in self.test_order_tags.split(",") if t.strip()}

    @property
    def product_map(self) -> dict[str, int]:
        import json

        try:
            return {str(k).lower(): int(v) for k, v in json.loads(self.dropi_product_map).items()}
        except (ValueError, AttributeError):
            return {}

    @property
    def product_cost_map(self) -> dict[int, float]:
        import json

        try:
            return {int(k): float(v) for k, v in json.loads(self.dropi_product_cost).items()}
        except (ValueError, TypeError, AttributeError):
            return {}

    @property
    def campaign_aliases(self) -> dict[str, list[str]]:
        """Campaign-name words per product key, only for keys in the product map."""
        import json

        try:
            raw = json.loads(self.meta_campaign_aliases)
            wanted = set(self.product_map)
            return {
                str(k).lower(): [str(w) for w in words]
                for k, words in raw.items()
                if str(k).lower() in wanted and isinstance(words, list)
            }
        except (ValueError, AttributeError, TypeError):
            return {}

    @property
    def meta_configured(self) -> bool:
        return bool(self.meta_ads_token.strip() and self.meta_ad_account_id.strip())

    @property
    def variable_keys(self) -> set[str]:
        return {k.strip().lower() for k in self.dropi_variable_keys.split(",") if k.strip()}

    @property
    def public_url(self) -> str:
        """Public base URL of the panel, without a trailing slash ('' when unknown)."""
        if self.public_base_url.strip():
            return self.public_base_url.strip().rstrip("/")
        domain = self.ngrok_domain.strip().removeprefix("https://").removeprefix("http://")
        return f"https://{domain.strip('/')}" if domain.strip("/") else ""

    @property
    def blocked_zone_keys(self) -> list[str]:
        return [z.strip().lower() for z in self.blocked_zones.split(",") if z.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
