from fastapi import APIRouter, Depends

from app.config import Settings, get_settings
from app.services.shopify_admin import ShopifyAdmin, ShopifyError, get_shopify_admin

router = APIRouter(prefix="/api/system", tags=["system"])


@router.get("/shopify")
async def shopify_check(
    admin: ShopifyAdmin = Depends(get_shopify_admin), settings: Settings = Depends(get_settings)
) -> dict[str, object]:
    """Connection check: confirms the credentials work without exposing any secret."""
    if settings.demo_mode:  # demo: Shopify is simulated, never called
        return {"connected": True, "shop": "demo (simulado)"}
    if not admin.configured:
        return {"connected": False, "error": "credentials missing in .env"}
    try:
        return {"connected": True, "shop": await admin.shop_name()}
    except ShopifyError as exc:
        return {"connected": False, "error": str(exc)}
