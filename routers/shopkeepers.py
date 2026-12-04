import logging
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field
from utils.db import supabase_admin, run_query, run_blocking
from utils.auth_utils import require_admin, hash_password
from utils import nimbuspost
from utils.plans import get_plan_map, PLAN_SELF_SHIP
from utils.cache import cache_get, cache_set, two_layer_get, two_layer_set, two_layer_clear_pattern

logger = logging.getLogger(__name__)
router = APIRouter()


class ShopkeeperCreate(BaseModel):
    shop_name: str = Field(..., max_length=200)
    shopkeeper_name: str = Field(..., max_length=200)
    contact: str = Field(..., max_length=15)
    address: str | None = Field(None, max_length=500)
    pincode: str | None = Field(None, max_length=6, min_length=6)
    city: str | None = Field(None, max_length=100)
    state: str | None = Field(None, max_length=100)


class ShopkeeperUpdate(BaseModel):
    shop_name: str | None = None
    shopkeeper_name: str | None = None
    contact: str | None = None
    address: str | None = None
    pincode: str | None = None
    city: str | None = None
    state: str | None = None


class ShopkeeperCredentials(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=6, max_length=100)


_ADDRESS_FIELDS = ("address", "pincode", "city", "state")


def _norm(value) -> str:
    return " ".join(str(value or "").split()).lower()


async def _with_plan_info(shopkeepers: list) -> list:
    """Adds `plan` and `needs_warehouse` to each row. Done AFTER the cache read because
    the plan can change without the shopkeepers:* cache being cleared. Never fails the list."""
    try:
        plan_map = await get_plan_map()
    except Exception as e:
        logger.warning(f"Could not read plans for shopkeepers list: {e}")
        plan_map = {}
    out = []
    for sk in shopkeepers:
        plan = plan_map.get(str(sk.get("id")))
        out.append({**sk, "plan": plan, "needs_warehouse": plan != PLAN_SELF_SHIP})
    return out


@router.get("/admin/all")
async def list_shopkeepers(admin=Depends(require_admin)):
    cache_key = "shopkeepers:all"
    try:
        cached = await cache_get(cache_key)
        if cached is not None:
            return await _with_plan_info(cached)

        res = await run_query(supabase_admin.table("shopkeepers").select("*").order("id"))
        shopkeepers = res.data or []

        # Enrich with product/sold counts
        for sk in shopkeepers:
            code = f"#{sk['id']:03d}"
            prods = await run_query(supabase_admin.table("products").select("id", count="exact").eq("shopkeeper_code", code))
            sold = await run_query(supabase_admin.table("orders").select("id", count="exact").eq("shopkeeper_code", code).not_.eq("status", "cancelled"))
            sk["total_products"] = prods.count or 0
            sk["total_sold"] = sold.count or 0
            sk["code"] = code
            sk["has_login"] = bool(sk.get("username"))
            sk.pop("password", None)  # never leak the hash to the admin client

        await cache_set(cache_key, shopkeepers, ttl=900)
        return await _with_plan_info(shopkeepers)
    except Exception as e:
        logger.error(f"Failed to list shopkeepers: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch shopkeepers")


@router.post("/admin/add")
async def add_shopkeeper(data: ShopkeeperCreate, admin=Depends(require_admin)):
    try:
        res = await run_query(supabase_admin.table("shopkeepers").insert({
            "shop_name": data.shop_name,
            "shopkeeper_name": data.shopkeeper_name,
            "contact": data.contact,
            "address": data.address,
            "pincode": data.pincode,
            "city": data.city,
            "state": data.state,
        }))
        new_sk = res.data[0]
        logger.info(f"Shopkeeper added: {data.shop_name} by admin {admin['sub']}")

        await two_layer_clear_pattern("shopkeepers:*")
        return new_sk
    except Exception as e:
        logger.error(f"Failed to add shopkeeper: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to add shopkeeper")


@router.put("/admin/{sk_id}")
async def update_shopkeeper(sk_id: int, data: ShopkeeperUpdate, admin=Depends(require_admin)):
    try:
        updates = {k: v for k, v in data.dict().items() if v is not None}

        # The edit form re-sends every field, so only treat it as an address change when a
        # value really differs. A changed address invalidates the NimbusPost warehouse: orders
        # must never be picked up from a stale address, so clear it and require re-registration.
        if any(k in updates for k in _ADDRESS_FIELDS):
            before = await run_query(supabase_admin.table("shopkeepers").select("*").eq("id", sk_id).maybe_single())
            old = (before.data if before else None) or {}
            changed = [k for k in _ADDRESS_FIELDS if k in updates and _norm(updates[k]) != _norm(old.get(k))]
            if changed and (old.get("nimbuspost_pickup_id") or old.get("nimbuspost_warehouse_status")):
                updates["nimbuspost_pickup_id"] = None
                updates["nimbuspost_warehouse_status"] = "needs_registration"
                logger.warning(f"Shopkeeper {sk_id} address changed ({', '.join(changed)}) by admin {admin['sub']}: "
                               f"NimbusPost warehouse cleared, re-registration required")

        res = await run_query(supabase_admin.table("shopkeepers").update(updates).eq("id", sk_id))
        updated = res.data[0] if res.data else {}

        await two_layer_clear_pattern("shopkeepers:*")
        return updated
    except Exception as e:
        logger.error(f"Failed to update shopkeeper: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update shopkeeper")


@router.delete("/admin/{sk_id}")
async def delete_shopkeeper(sk_id: int, admin=Depends(require_admin)):
    try:
        await run_query(supabase_admin.table("shopkeepers").delete().eq("id", sk_id))
        await two_layer_clear_pattern("shopkeepers:*")
        return {"success": True}
    except Exception as e:
        logger.error(f"Failed to delete shopkeeper: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete shopkeeper")


@router.get("/admin/dropdown")
async def shopkeepers_dropdown(admin=Depends(require_admin)):
    """For product form dropdown."""
    cache_key = "shopkeepers:dropdown"
    try:
        cached = await two_layer_get(cache_key)
        if cached is not None:
            return cached
        res = await run_query(supabase_admin.table("shopkeepers").select("id,shop_name").order("id"))
        data = [{"id": s["id"], "label": f"#{s['id']:03d} - {s['shop_name']}"} for s in (res.data or [])]
        await two_layer_set(cache_key, data, redis_ttl=900, mem_ttl=600)
        return data
    except Exception as e:
        logger.error(f"Shopkeeper dropdown failed: {e}", exc_info=True)
        return []


# ─── Shopkeeper Panel Login Credentials ────────────────────────────────────
# A shopkeeper only gets access to the Shopkeeper Panel once an admin sets a
# username/password for them here — there is no self-registration flow.

@router.put("/admin/{sk_id}/credentials")
async def set_shopkeeper_credentials(sk_id: int, data: ShopkeeperCredentials, admin=Depends(require_admin)):
    try:
        existing = await run_query(supabase_admin.table("shopkeepers").select("id").eq("id", sk_id).single())
        if not existing.data:
            raise HTTPException(status_code=404, detail="Shopkeeper not found")

        # Username must be unique across shopkeepers
        clash = await run_query(
            supabase_admin.table("shopkeepers").select("id").eq("username", data.username).neq("id", sk_id)
        )
        if clash.data:
            raise HTTPException(status_code=400, detail="That username is already taken")

        await run_query(supabase_admin.table("shopkeepers").update({
            "username": data.username,
            "password": hash_password(data.password),
        }).eq("id", sk_id))

        await two_layer_clear_pattern("shopkeepers:*")
        logger.info(f"Shopkeeper panel credentials set for shopkeeper {sk_id} by admin {admin['sub']}")
        return {"success": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to set shopkeeper credentials for {sk_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to set credentials")


@router.delete("/admin/{sk_id}/credentials")
async def revoke_shopkeeper_credentials(sk_id: int, admin=Depends(require_admin)):
    """Revokes panel access without deleting the shopkeeper record itself."""
    try:
        await run_query(supabase_admin.table("shopkeepers").update({
            "username": None,
            "password": None,
        }).eq("id", sk_id))
        await two_layer_clear_pattern("shopkeepers:*")
        logger.info(f"Shopkeeper panel credentials revoked for shopkeeper {sk_id} by admin {admin['sub']}")
        return {"success": True}
    except Exception as e:
        logger.error(f"Failed to revoke shopkeeper credentials for {sk_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to revoke credentials")


# ─── NimbusPost pickup warehouse (one-time per shopkeeper, admin-only) ─────
# NimbusPost requires the pickup contact's phone to be OTP-verified before a warehouse
# can be created, so a human must read the OTP out. Flow: send-otp -> verify-otp.
# shopkeepers.nimbuspost_pickup_id now holds the NimbusPost v2 warehouse_id and
# shopkeepers.nimbuspost_warehouse_status its status (active | inactive | incomplete).

class WarehouseOtp(BaseModel):
    otp: str = Field(..., min_length=3, max_length=10)        # purpose "pickup"
    rto_otp: str = Field(..., min_length=3, max_length=10)    # purpose "rto" (returns go back to the shop)


_CLIENT_ERROR_CODES = {"INVALID_INPUT", "OTP_INVALID", "VALIDATION_FAILED", "RTO_OTP_REQUIRED",
                       "NO_WAREHOUSE", "COLLECTABLE_EXCEEDS_TOTAL"}


def _np_http_error(result: dict) -> HTTPException:
    code = result.get("error_code") or "ERROR"
    if code == "NOT_CONFIGURED":
        status = 503
    elif code in _CLIENT_ERROR_CODES:
        status = 400
    else:
        status = 502
    return HTTPException(status_code=status, detail=result.get("error") or "NimbusPost request failed")


async def _load_shopkeeper_for_warehouse(sk_id: int) -> dict:
    res = await run_query(supabase_admin.table("shopkeepers").select("*").eq("id", sk_id).maybe_single())
    sk = res.data if res else None
    if not sk:
        raise HTTPException(status_code=404, detail="Shopkeeper not found")
    return sk


def _check_warehouse_prereqs(sk: dict) -> None:
    if not nimbuspost.is_configured():
        raise HTTPException(status_code=503, detail="NimbusPost API key/secret are not configured on the server")
    missing = [label for label, key in (("address", "address"), ("city", "city"), ("state", "state"),
                                        ("pincode", "pincode")) if not (sk.get(key) or "").strip()]
    if missing:
        raise HTTPException(status_code=400, detail="Edit the shopkeeper and fill in: " + ", ".join(missing))


@router.post("/{sk_id}/nimbuspost/send-otp")
async def nimbuspost_send_otp(sk_id: int, admin=Depends(require_admin)):
    """Step 1: NimbusPost texts TWO OTPs to the shopkeeper's contact phone: purpose 'pickup' and
    purpose 'rto' (returns go back to the same shop address, which NimbusPost requires verified)."""
    sk = await _load_shopkeeper_for_warehouse(sk_id)
    _check_warehouse_prereqs(sk)
    for purpose in ("pickup", "rto"):
        result = await run_blocking(nimbuspost.send_warehouse_otp, sk.get("contact"), purpose)
        if not result.get("ok"):
            logger.warning(f"NimbusPost {purpose} OTP send failed for shopkeeper {sk_id} by admin {admin['sub']}: "
                           f"{result.get('error_code')} {result.get('error')}")
            raise _np_http_error(result)
    phone = "".join(ch for ch in str(sk.get("contact") or "") if ch.isdigit())
    logger.info(f"NimbusPost warehouse OTP sent for shopkeeper {sk_id} by admin {admin['sub']}")
    return {"success": True, "message": f"Two OTPs (pickup + return) sent to the number ending {phone[-4:]}"}


@router.post("/{sk_id}/nimbuspost/verify-otp")
async def nimbuspost_verify_otp(sk_id: int, data: WarehouseOtp, admin=Depends(require_admin)):
    """Step 2: verify both OTPs, create (or find) the warehouse, store its id + status."""
    sk = await _load_shopkeeper_for_warehouse(sk_id)
    _check_warehouse_prereqs(sk)

    verified = await run_blocking(nimbuspost.verify_warehouse_otp, sk.get("contact"), data.otp, "pickup")
    if not verified.get("ok"):
        logger.warning(f"NimbusPost pickup OTP verify failed for shopkeeper {sk_id}: "
                       f"{verified.get('error_code')} {verified.get('error')}")
        raise _np_http_error(verified)
    rto_verified = await run_blocking(nimbuspost.verify_warehouse_otp, sk.get("contact"), data.rto_otp, "rto")
    if not rto_verified.get("ok"):
        logger.warning(f"NimbusPost rto OTP verify failed for shopkeeper {sk_id}: "
                       f"{rto_verified.get('error_code')} {rto_verified.get('error')}")
        raise _np_http_error(rto_verified)

    wh = await run_blocking(nimbuspost.create_warehouse, sk, verified["verification_id"],
                            rto_verified["verification_id"])
    if not wh.get("ok"):
        logger.error(f"NimbusPost warehouse creation failed for shopkeeper {sk_id}: "
                     f"{wh.get('error_code')} {wh.get('error')}")
        raise _np_http_error(wh)

    status = wh.get("status") or "active"
    try:
        await run_query(supabase_admin.table("shopkeepers").update({
            "nimbuspost_pickup_id": wh["warehouse_id"],
            "nimbuspost_warehouse_status": status,
        }).eq("id", sk_id))
        await two_layer_clear_pattern("shopkeepers:*")
    except Exception as e:
        logger.error(f"Warehouse {wh['warehouse_id']} created for shopkeeper {sk_id} but saving it failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Warehouse was created at NimbusPost but could not be saved; press the button again (it is safe to repeat)")

    usable = status == "active"
    logger.info(f"NimbusPost warehouse {wh['warehouse_id']} ({status}, created={wh.get('created')}) "
                f"linked to shopkeeper {sk_id} by admin {admin['sub']}")
    return {
        "success": True,
        "warehouse_id": wh["warehouse_id"],
        "status": status,
        "created": wh.get("created"),
        "usable": usable,
        "message": "Pickup warehouse registered" if usable else
                   f"Warehouse saved but its NimbusPost status is '{status}' - it cannot be used for pickups until it is active",
    }