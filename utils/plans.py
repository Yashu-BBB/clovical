"""
Microsite subscription plans — ONE place for plan rules.

  plan       monthly   customer can order?   who delivers?            platform fee
  ---------  --------  --------------------  -----------------------  ------------
  showcase   Rs 1000   NO (details only)     -                        -
  self_ship  Rs 1500   yes                   the shop itself          Rs 50/checkout
  full       Rs 2000   yes                   Clovical (Nimbuspost)    Rs 50/checkout
  NULL       -         yes (legacy shops)    Clovical (Nimbuspost)    none, margin model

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
from typing import Optional

from utils.db import supabase_admin, run_query
from utils.cache import two_layer_get, two_layer_set

logger = logging.getLogger(__name__)

# ─── Config (the ONLY place these numbers live) ────────────────────────────
PLATFORM_FEE = 50.0          # flat, per checkout, self_ship + full only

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


def charges_platform_fee(plan: Optional[str]) -> bool:
    return plan in (PLAN_SELF_SHIP, PLAN_FULL)


def uses_shop_price(plan: Optional[str]) -> bool:
    """Customer pays the shopkeeper's price (no margin) on these plans."""
    return plan in (PLAN_SELF_SHIP, PLAN_FULL)


def shop_ships_itself(plan: Optional[str]) -> bool:
    return plan == PLAN_SELF_SHIP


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


# ─── Pricing: our_price = shopkeeper_price on self_ship / full ─────────────

async def price_for_new_or_edited_product(shopkeeper_id, our_price, shopkeeper_price):
    """Returns the our_price to STORE. On self_ship/full shops it is the
    shopkeeper's price (no margin); everywhere else it is unchanged."""
    plan = await get_shopkeeper_plan(shopkeeper_id)
    if uses_shop_price(plan) and shopkeeper_price is not None:
        return shopkeeper_price
    return our_price


async def sync_prices_for_microsite(microsite_id: str) -> int:
    """One-time-per-assignment sync, called after an admin creates/edits a
    microsite or adds/edits a location: every product of every shopkeeper linked
    to this microsite whose effective plan is self_ship/full gets
    our_price = shopkeeper_price. Returns the number of products changed.
    Must be called AFTER invalidate_microsite_cache() so the plan map is fresh."""
    loc_res = await run_query(
        supabase_admin.table("microsite_locations").select("shopkeeper_id").eq("microsite_id", microsite_id)
    )
    changed = 0
    seen = set()
    for loc in (loc_res.data or []):
        sk = _norm_id(loc.get("shopkeeper_id"))
        if sk is None or sk in seen:
            continue
        seen.add(sk)
        if not uses_shop_price(await get_shopkeeper_plan(sk)):
            continue
        prod_res = await run_query(
            supabase_admin.table("products").select("id,our_price,shopkeeper_price").eq("shopkeeper_id", int(sk))
        )
        for p in (prod_res.data or []):
            sp = p.get("shopkeeper_price")
            if sp is None or p.get("our_price") == sp:
                continue
            await run_query(supabase_admin.table("products").update({"our_price": sp}).eq("id", p["id"]))
            changed += 1
    if changed:
        logger.info(f"Plan price sync: {changed} product(s) set to shopkeeper price for microsite {microsite_id}")
    return changed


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