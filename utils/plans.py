"""
Microsite subscription plans — ONE place for plan rules.

  plan       monthly   customer can order?   who delivers?
  ---------  --------  --------------------  -----------------------
  showcase   Rs 1000   NO (details only)     -
  self_ship  Rs 1500   yes                   the shop itself
  full       Rs 2000   yes                   Clovical (Nimbuspost)
  NULL       -         yes (legacy shops)    Clovical (Nimbuspost)

There is NO platform fee and NO price logic here: the customer-facing price is
always products.our_price, set by admin.

`microsites.plan` is NULL for every microsite created before plans existed.
NULL = legacy = today's behaviour exactly. A shopkeeper with no microsite is
also "no plan".

A shopkeeper's plan is the plan of the microsite(s) they are linked to through
microsite_locations.shopkeeper_id. If a shopkeeper is linked to several
microsites with different plans the MOST RESTRICTIVE one wins
(showcase > self_ship > full).

Caching: one small map {shopkeeper_id: plan} is kept in the two-layer cache
under "microsites:plan_map" (60s). Because the key starts with "microsites:",
utils.microsites.invalidate_microsite_cache() — which every admin write already
calls — clears it. Nothing else needs to remember to invalidate it.
"""

import logging
import uuid
from typing import Optional

from utils.db import supabase_admin, run_query
from utils.cache import two_layer_get, two_layer_set

logger = logging.getLogger(__name__)

# ─── Config ────────────────────────────────────────────────────────────────
PLAN_SHOWCASE = "showcase"
PLAN_SELF_SHIP = "self_ship"
PLAN_FULL = "full"
VALID_PLANS = (PLAN_SHOWCASE, PLAN_SELF_SHIP, PLAN_FULL)

PLAN_LABELS = {
    PLAN_SHOWCASE: "Showcase",
    PLAN_SELF_SHIP: "Self-ship",
    PLAN_FULL: "Full",
}
PLAN_MONTHLY_PRICE = {PLAN_SHOWCASE: 1000, PLAN_SELF_SHIP: 1500, PLAN_FULL: 2000}

# lower = more restrictive
_RESTRICTIVENESS = {PLAN_SHOWCASE: 0, PLAN_SELF_SHIP: 1, PLAN_FULL: 2}

PLAN_MAP_KEY = "microsites:plan_map"
_PLAN_MAP_TTL = 60

SHOWCASE_BLOCK_MESSAGE = "This shop's products can't be ordered online. Please visit the shop."


# ─── Pure helpers ──────────────────────────────────────────────────────────

def can_order(plan: Optional[str]) -> bool:
    return plan != PLAN_SHOWCASE


def shop_ships_itself(plan: Optional[str]) -> bool:
    return plan == PLAN_SELF_SHIP


# orders.delivery_mode — stamped ONCE at order creation (see routers/orders.py)
# and the only thing used for orders that already exist.
MODE_SELF_SHIP = "self_ship"
MODE_FULL = "full"
MODE_LEGACY = "legacy"


def delivery_mode_for_plan(plan: Optional[str]) -> str:
    """The value to stamp on a NEW order. showcase never reaches this point
    (create_order rejects it first)."""
    if plan == PLAN_SELF_SHIP:
        return MODE_SELF_SHIP
    if plan == PLAN_FULL:
        return MODE_FULL
    return MODE_LEGACY


def order_is_self_ship(order: dict) -> bool:
    """For an EXISTING order row. NULL / missing delivery_mode = legacy."""
    return (order or {}).get("delivery_mode") == MODE_SELF_SHIP


def _norm_id(value) -> Optional[str]:
    try:
        return str(int(str(value).strip()))
    except (TypeError, ValueError):
        return None


# ─── Cached plan lookup ────────────────────────────────────────────────────

async def _build_plan_map() -> dict:
    ms_res = await run_query(
        supabase_admin.table("microsites").select("id,plan").not_.is_("plan", "null")
    )
    plan_by_microsite = {
        row["id"]: row["plan"] for row in (ms_res.data or [])
        if row.get("plan") in VALID_PLANS
    }
    if not plan_by_microsite:
        return {}
    loc_res = await run_query(
        supabase_admin.table("microsite_locations").select("microsite_id,shopkeeper_id")
    )
    out: dict = {}
    for loc in (loc_res.data or []):
        plan = plan_by_microsite.get(loc.get("microsite_id"))
        sk = _norm_id(loc.get("shopkeeper_id"))
        if not plan or sk is None:
            continue
        current = out.get(sk)
        if current is None or _RESTRICTIVENESS[plan] < _RESTRICTIVENESS[current]:
            out[sk] = plan
    return out


async def get_plan_map() -> dict:
    """{ "12": "full", "7": "showcase", ... } — shopkeepers with no plan are absent."""
    cached = await two_layer_get(PLAN_MAP_KEY)
    if cached is not None:
        return cached
    try:
        data = await _build_plan_map()
    except Exception as e:
        # Fail OPEN to legacy behaviour would let showcase items be ordered;
        # fail CLOSED would block every order. Neither is acceptable silently,
        # so surface the error to the caller.
        logger.error(f"Could not build plan map: {e}", exc_info=True)
        raise
    await two_layer_set(PLAN_MAP_KEY, data, redis_ttl=_PLAN_MAP_TTL, mem_ttl=_PLAN_MAP_TTL)
    return data


async def get_shopkeeper_plan(shopkeeper_id) -> Optional[str]:
    """THE helper. Returns 'showcase' | 'self_ship' | 'full' | None (no plan)."""
    sk = _norm_id(shopkeeper_id)
    if sk is None:
        return None
    return (await get_plan_map()).get(sk)


async def get_showcase_shopkeeper_ids() -> list:
    """Integer ids of every shopkeeper currently on the showcase plan."""
    plan_map = await get_plan_map()
    return sorted(int(k) for k, v in plan_map.items() if v == PLAN_SHOWCASE)


async def get_showcase_shopkeeper_ids_safe() -> list:
    """For BROWSE pages only: if the plan lookup fails, show everything rather
    than break browsing. (Ordering never uses this — it fails closed.)"""
    try:
        return await get_showcase_shopkeeper_ids()
    except Exception:
        return []


# ─── Shop details for the showcase notice box ──────────────────────────────

async def get_shop_locations(shopkeeper_id) -> list:
    """Public shop details (name, address, contact, maps link) for a shopkeeper,
    from microsite_locations. Cached with the same 'microsites:' prefix so
    admin edits clear it immediately."""
    sk = _norm_id(shopkeeper_id)
    if sk is None:
        return []
    key = f"microsites:shop_locations:{sk}"
    cached = await two_layer_get(key)
    if cached is not None:
        return cached
    res = await run_query(
        supabase_admin.table("microsite_locations")
        .select("microsite_id,location_name,address_text,contact_info,maps_url")
        .eq("shopkeeper_id", sk)
        .order("created_at")
    )
    rows = res.data or []
    brand_by_id: dict = {}
    ids = list({r["microsite_id"] for r in rows if r.get("microsite_id")})
    if ids:
        ms_res = await run_query(
            supabase_admin.table("microsites").select("id,brand_name").in_("id", ids)
        )
        brand_by_id = {m["id"]: m.get("brand_name") for m in (ms_res.data or [])}
    out = [{
        "brand_name": brand_by_id.get(r.get("microsite_id")),
        "location_name": r.get("location_name"),
        "address_text": r.get("address_text"),
        "contact_info": r.get("contact_info"),
        "maps_url": r.get("maps_url"),
    } for r in rows]
    await two_layer_set(key, out, redis_ttl=_PLAN_MAP_TTL, mem_ttl=_PLAN_MAP_TTL)
    return out


# ─── Cart / order-time lookups ─────────────────────────────────────────────

async def plans_for_products(product_ids: list) -> dict:
    """{product_id: {"plan": plan_or_None, "shopkeeper_id": int_or_None, "name": str}}
    for the given products, using ONE products query + the cached plan map."""
    ids = [p for p in dict.fromkeys(product_ids or []) if p]
    if not ids:
        return {}
    res = await run_query(
        supabase_admin.table("products").select("id,name,shopkeeper_id").in_("id", ids)
    )
    plan_map = await get_plan_map()
    out = {}
    for p in (res.data or []):
        sk = _norm_id(p.get("shopkeeper_id"))
        out[p["id"]] = {
            "plan": plan_map.get(sk) if sk is not None else None,
            "shopkeeper_id": p.get("shopkeeper_id"),
            "name": p.get("name"),
        }
    return out


def _valid_uuids(values) -> list:
    out = []
    for v in values or []:
        try:
            out.append(str(uuid.UUID(str(v))))
        except (ValueError, AttributeError, TypeError):
            continue
    return list(dict.fromkeys(out))


async def orderability(product_ids: list) -> dict:
    """{product_id: {"can_order": bool, "ships_itself": bool}} for the given
    product ids. Unknown / malformed ids are simply absent. Used by the public
    cart/checkout/wishlist check and by the cart sync strip."""
    ids = _valid_uuids(product_ids)
    info = await plans_for_products(ids)
    return {
        pid: {"can_order": can_order(v["plan"]), "ships_itself": shop_ships_itself(v["plan"])}
        for pid, v in info.items()
    }