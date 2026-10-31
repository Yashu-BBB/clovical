"""
Admin API for shop microsites, mounted at /api/admin/microsites.

Same conventions as the other admin routers (routers/shopkeepers.py):
JSON in/out, `Depends(require_admin)` on every route, pydantic bodies, the
admin pages (templates/admin/microsites*.html) talk to it through apiFetch().

Because this is a JSON API (not HTML forms), a cross-site/same-site HTML form
cannot trigger writes: browsers cannot send `Content-Type: application/json`
cross-origin without a CORS preflight, and the CORS allow-list in main.py does
not include any shop subdomain. Shop subdomains are same-SITE as www, so
SameSite=Lax alone would NOT have protected form posts.

Every successful write clears the "microsites:*" cache so edits show up on
the public pages immediately.
"""

import logging
import re
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from utils.auth_utils import require_admin
from utils import microsites as ms
from utils.plans import VALID_PLANS, VALID_PAYMENT_MODES

logger = logging.getLogger(__name__)
router = APIRouter()


# ─── Models ────────────────────────────────────────────────────────────────

class MicrositeUpdate(BaseModel):
    brand_name: str = Field(..., max_length=200)
    logo_url: Optional[str] = Field(None, max_length=1000)
    meta_title: Optional[str] = Field(None, max_length=300)
    meta_description: Optional[str] = Field(None, max_length=1000)
    meta_keywords: Optional[str] = Field(None, max_length=500)
    instagram_url: Optional[str] = Field(None, max_length=1000)
    template_id: str = Field(ms.DEFAULT_TEMPLATE_ID, max_length=50)
    # showcase | self_ship | full. Optional here so an old legacy microsite
    # (plan NULL) can be edited without choosing one; required on create.
    plan: Optional[str] = Field(None, max_length=20)
    # prepaid_only | cod_and_prepaid. Optional here so a microsite that has no
    # payment mode yet (legacy: COD + prepaid, as before) can be edited without
    # choosing one; required on create, and cannot be cleared once set.
    payment_mode: Optional[str] = Field(None, max_length=20)


class MicrositeCreate(MicrositeUpdate):
    subdomain: str = Field(..., max_length=63)
    plan: str = Field(..., max_length=20)
    payment_mode: str = Field(..., max_length=20)


class LocationBody(BaseModel):
    shopkeeper_id: int = Field(..., ge=1)
    location_name: str = Field(..., max_length=200)
    address_text: Optional[str] = Field(None, max_length=500)
    contact_info: Optional[str] = Field(None, max_length=200)
    maps_url: Optional[str] = Field(None, max_length=1000)
    rating: Optional[float] = None
    review_count: Optional[int] = None
    review_quote: Optional[str] = Field(None, max_length=140)
    hours_summary: Optional[str] = Field(None, max_length=60)


# ─── Validation helpers ────────────────────────────────────────────────────

def _clean(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip()
    return value or None


def _clean_http_url(value: Optional[str], label: str) -> Optional[str]:
    """Blank -> None. Otherwise must be an http(s) URL: these values end up in
    href/src attributes on public pages, so javascript:/data: are refused."""
    value = _clean(value)
    if value is None:
        return None
    if not re.match(r"^https?://[^\s]+$", value, re.IGNORECASE):
        raise HTTPException(status_code=400, detail=f"{label} must start with http:// or https://")
    return value


def _require_uuid(value: str, what: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=404, detail=f"{what} not found")


def _clean_plan(raw: Optional[str], *, required: bool) -> Optional[str]:
    plan = (raw or "").strip().lower() or None
    if plan is None:
        if required:
            raise HTTPException(status_code=400, detail="Please choose a plan")
        return None
    if plan not in VALID_PLANS:
        raise HTTPException(status_code=400, detail="Unknown plan")
    return plan


def _clean_payment_mode(raw: Optional[str], *, required: bool) -> Optional[str]:
    mode = (raw or "").strip().lower() or None
    if mode is None:
        if required:
            raise HTTPException(status_code=400, detail="Please choose a payment setting")
        return None
    if mode not in VALID_PAYMENT_MODES:
        raise HTTPException(status_code=400, detail="Unknown payment setting")
    return mode


def _microsite_fields(body: MicrositeUpdate, *, plan_required: bool = False,
                      payment_required: bool = False) -> dict:
    brand_name = (body.brand_name or "").strip()
    if not brand_name:
        raise HTTPException(status_code=400, detail="Brand name is required")
    template_id = (body.template_id or ms.DEFAULT_TEMPLATE_ID).strip().lower()
    if template_id not in ms.TEMPLATE_FILES:
        raise HTTPException(status_code=400, detail="Unknown template")
    return {
        "brand_name": brand_name,
        "logo_url": _clean_http_url(body.logo_url, "Logo URL"),
        "meta_title": _clean(body.meta_title),
        "meta_description": _clean(body.meta_description),
        "meta_keywords": _clean(body.meta_keywords),
        "instagram_url": _clean_http_url(body.instagram_url, "Instagram URL"),
        "template_id": template_id,
        "plan": _clean_plan(body.plan, required=plan_required),
        "payment_mode": _clean_payment_mode(body.payment_mode, required=payment_required),
    }


async def _location_fields(body: LocationBody) -> dict:
    location_name = (body.location_name or "").strip()
    if not location_name:
        raise HTTPException(status_code=400, detail="Location name is required")

    rating = body.rating
    if rating is not None:
        if not (0 <= rating <= 5):
            raise HTTPException(status_code=400, detail="Rating must be between 0 and 5")
        rating = round(rating, 1)
    if body.review_count is not None and body.review_count < 0:
        raise HTTPException(status_code=400, detail="Review count cannot be negative")

    if not await ms.shopkeeper_exists(body.shopkeeper_id):
        raise HTTPException(status_code=400, detail=f"No shopkeeper with ID {body.shopkeeper_id}")

    return {
        # microsite_locations.shopkeeper_id is a TEXT column
        "shopkeeper_id": str(body.shopkeeper_id),
        "location_name": location_name,
        "address_text": _clean(body.address_text),
        "contact_info": _clean(body.contact_info),
        "maps_url": _clean_http_url(body.maps_url, "Maps URL"),
        "rating": rating,
        "review_count": body.review_count,
        "review_quote": _clean(body.review_quote),
        "hours_summary": _clean(body.hours_summary),
    }


# ─── Microsites ────────────────────────────────────────────────────────────

@router.get("")
async def list_microsites(admin=Depends(require_admin)):
    try:
        microsites = await ms.list_microsites()
        counts = await ms.count_locations_by_microsite()
    except Exception as e:
        logger.error(f"Failed to list microsites: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to load microsites")
    for m in microsites:
        m["location_count"] = counts.get(m["id"], 0)
    return {"base_domain": ms.BASE_DOMAIN, "microsites": microsites}


@router.post("")
async def create_microsite(body: MicrositeCreate, admin=Depends(require_admin)):
    subdomain, error = ms.validate_subdomain(body.subdomain)
    if error:
        raise HTTPException(status_code=400, detail=error)
    # Plan AND payment setting are both required on create. The payment setting
    # is required even for a Showcase microsite (where it has no effect while
    # the plan stays Showcase) so that a later upgrade to a paid plan never
    # silently turns into "no setting = COD allowed".
    fields = _microsite_fields(body, plan_required=True, payment_required=True)
    try:
        if await ms.get_microsite_by_subdomain(subdomain):
            raise HTTPException(status_code=409, detail=f"Subdomain '{subdomain}' is already in use")
        created = await ms.create_microsite({"subdomain": subdomain, **fields})
        await ms.invalidate_microsite_cache()
        return created
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to create microsite {subdomain}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create microsite")


@router.get("/{microsite_id}")
async def get_microsite(microsite_id: str, admin=Depends(require_admin)):
    microsite_id = _require_uuid(microsite_id, "Microsite")
    try:
        microsite = await ms.get_microsite_by_id(microsite_id)
        if not microsite:
            raise HTTPException(status_code=404, detail="Microsite not found")
        locations = await ms.list_locations_for_microsite(microsite_id)
        names = await ms.shopkeeper_names([loc.get("shopkeeper_id") for loc in locations])
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to load microsite {microsite_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to load microsite")
    for loc in locations:
        try:
            loc["shopkeeper_shop_name"] = names.get(int(str(loc.get("shopkeeper_id")).strip()))
        except (TypeError, ValueError):
            loc["shopkeeper_shop_name"] = None
    return {"base_domain": ms.BASE_DOMAIN, "microsite": microsite, "locations": locations}


@router.put("/{microsite_id}")
async def update_microsite(microsite_id: str, body: MicrositeUpdate, admin=Depends(require_admin)):
    microsite_id = _require_uuid(microsite_id, "Microsite")
    try:
        existing = await ms.get_microsite_by_id(microsite_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Microsite not found")
        # A microsite that already has a plan cannot be edited back to "no plan"
        # (that would silently turn it into a legacy shop); a legacy one may
        # stay empty. The same rule applies to the payment setting: once set it
        # cannot be cleared, while a microsite that never had one may stay
        # empty (no backfill — it keeps behaving as COD + prepaid).
        # Note: subdomain is immutable, never in `fields`.
        fields = _microsite_fields(
            body,
            plan_required=bool(existing.get("plan")),
            payment_required=bool(existing.get("payment_mode")),
        )
        updated = await ms.update_microsite(microsite_id, fields)
        await ms.invalidate_microsite_cache()
        return updated
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update microsite {microsite_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update microsite")


@router.delete("/{microsite_id}")
async def delete_microsite(microsite_id: str, admin=Depends(require_admin)):
    microsite_id = _require_uuid(microsite_id, "Microsite")
    try:
        await ms.delete_microsite(microsite_id)
        await ms.invalidate_microsite_cache()
        return {"success": True}
    except Exception as e:
        logger.error(f"Failed to delete microsite {microsite_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete microsite")


# ─── Locations ─────────────────────────────────────────────────────────────

@router.post("/{microsite_id}/locations")
async def create_location(microsite_id: str, body: LocationBody, admin=Depends(require_admin)):
    microsite_id = _require_uuid(microsite_id, "Microsite")
    try:
        if not await ms.get_microsite_by_id(microsite_id):
            raise HTTPException(status_code=404, detail="Microsite not found")
        fields = await _location_fields(body)
        created = await ms.create_location({"microsite_id": microsite_id, **fields})
        await ms.invalidate_microsite_cache()
        return created
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to create location for {microsite_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create location")


@router.put("/locations/{location_id}")
async def update_location(location_id: str, body: LocationBody, admin=Depends(require_admin)):
    location_id = _require_uuid(location_id, "Location")
    try:
        if not await ms.get_location_by_id(location_id):
            raise HTTPException(status_code=404, detail="Location not found")
        fields = await _location_fields(body)
        updated = await ms.update_location(location_id, fields)
        await ms.invalidate_microsite_cache()
        return updated
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update location {location_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update location")


@router.delete("/locations/{location_id}")
async def delete_location(location_id: str, admin=Depends(require_admin)):
    location_id = _require_uuid(location_id, "Location")
    try:
        if not await ms.get_location_by_id(location_id):
            raise HTTPException(status_code=404, detail="Location not found")
        await ms.delete_location(location_id)
        await ms.invalidate_microsite_cache()
        return {"success": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to delete location {location_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete location")