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

PAYMENT MODE (second setting on a microsite, see the section near the bottom):

  payment_mode      COD allowed?
  ----------------  -------------------------------------------
  prepaid_only      NO  (online payment only)
  cod_and_prepaid   yes
  NULL              yes (legacy shops, exactly as before)

Resolved per shopkeeper through microsite_locations exactly like the plan, most
restrictive wins (prepaid_only > cod_and_prepaid), and cached in its own small
map under "microsites:payment_map" (also cleared by invalidate_microsite_cache).
The payment setting only matters for plans that can be ordered: a showcase
shop's items are refused before payment is even looked at.
"""

import logging
import uuid
from typing import Optional

from utils.db import supabase_admin, run_query
from utils.cache import two_layer_get, two_layer_set, two_layer_clear_pattern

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


# ═══════════════════════════════════════════════════════════════════════════
# Self-ship delivery fee (set by the shop itself)
# ═══════════════════════════════════════════════════════════════════════════
#
# A shop on the self_ship plan delivers its own orders, so IT decides what the
# customer pays for delivery. The value is stored in the existing `settings`
# table (key "self_ship_fee:<shopkeeper_id>") so no schema change is needed.
# No row = the shop never set one = DEFAULT_SELF_SHIP_FEE.
#
# This replaces the old "self-ship items carry no delivery fee" rule. It does
# NOT touch Clovical's own fee (base + item-count + COD surcharge), which still
# applies, unchanged, to full / legacy shops.

DEFAULT_SELF_SHIP_FEE = 50.0
MAX_SELF_SHIP_FEE = 1000.0
SELF_SHIP_FEE_PREFIX = "self_ship_fee:"
SELF_SHIP_FEE_MAP_KEY = "shipfee:map"
_SELF_SHIP_FEE_TTL = 60


def _clean_fee(value) -> Optional[float]:
    """A valid fee (0 .. MAX) rounded to 2 places, or None if unusable."""
    try:
        fee = round(float(str(value).strip()), 2)
    except (TypeError, ValueError):
        return None
    if fee != fee or fee < 0 or fee > MAX_SELF_SHIP_FEE:   # fee != fee catches NaN
        return None
    return fee


async def get_self_ship_fee_map(fresh: bool = False) -> dict:
    """{ "12": 40.0, ... } — only shops that have set a fee. Raises if the
    lookup breaks; callers decide what to do (create_order fails closed).
    fresh=True skips the cache — create_order uses it so the amount it freezes
    on an order is never a few seconds stale."""
    if not fresh:
        cached = await two_layer_get(SELF_SHIP_FEE_MAP_KEY)
        if cached is not None:
            return cached
    res = await run_query(
        supabase_admin.table("settings").select("key,value").like("key", f"{SELF_SHIP_FEE_PREFIX}%")
    )
    out: dict = {}
    for row in (res.data or []):
        sk = _norm_id(str(row.get("key", ""))[len(SELF_SHIP_FEE_PREFIX):])
        fee = _clean_fee(row.get("value"))
        if sk is not None and fee is not None:
            out[sk] = fee
    await two_layer_set(SELF_SHIP_FEE_MAP_KEY, out, redis_ttl=_SELF_SHIP_FEE_TTL, mem_ttl=_SELF_SHIP_FEE_TTL)
    return out


async def get_self_ship_fee(shopkeeper_id) -> float:
    """This shop's delivery fee, or DEFAULT_SELF_SHIP_FEE if never set."""
    sk = _norm_id(shopkeeper_id)
    if sk is None:
        return DEFAULT_SELF_SHIP_FEE
    return (await get_self_ship_fee_map()).get(sk, DEFAULT_SELF_SHIP_FEE)


async def set_self_ship_fee(shopkeeper_id, fee) -> float:
    """Saves the fee (validated) and clears the cached map. Returns the saved fee."""
    sk = _norm_id(shopkeeper_id)
    clean = _clean_fee(fee)
    if sk is None or clean is None:
        raise ValueError("invalid shopkeeper or fee")
    await run_query(
        supabase_admin.table("settings").upsert({"key": f"{SELF_SHIP_FEE_PREFIX}{sk}", "value": str(clean)})
    )
    await two_layer_clear_pattern(SELF_SHIP_FEE_MAP_KEY)
    return clean


# ═══════════════════════════════════════════════════════════════════════════
# Payment mode (prepaid-only shops)
# ═══════════════════════════════════════════════════════════════════════════

PAYMENT_PREPAID_ONLY = "prepaid_only"
PAYMENT_COD_AND_PREPAID = "cod_and_prepaid"
VALID_PAYMENT_MODES = (PAYMENT_PREPAID_ONLY, PAYMENT_COD_AND_PREPAID)

PAYMENT_LABELS = {
    PAYMENT_PREPAID_ONLY: "Prepaid only",
    PAYMENT_COD_AND_PREPAID: "COD + Prepaid",
}

# lower = more restrictive
_PAYMENT_RESTRICTIVENESS = {PAYMENT_PREPAID_ONLY: 0, PAYMENT_COD_AND_PREPAID: 1}

PAYMENT_MAP_KEY = "microsites:payment_map"      # "microsites:" prefix => cleared by admin writes
_PAYMENT_MAP_TTL = 60


def allows_cod(payment_mode: Optional[str]) -> bool:
    """NULL (legacy / no microsite) and cod_and_prepaid allow COD."""
    return payment_mode != PAYMENT_PREPAID_ONLY


async def _build_payment_map() -> dict:
    ms_res = await run_query(
        supabase_admin.table("microsites").select("id,payment_mode").not_.is_("payment_mode", "null")
    )
    mode_by_microsite = {
        row["id"]: row["payment_mode"] for row in (ms_res.data or [])
        if row.get("payment_mode") in VALID_PAYMENT_MODES
    }
    if not mode_by_microsite:
        return {}
    loc_res = await run_query(
        supabase_admin.table("microsite_locations").select("microsite_id,shopkeeper_id")
    )
    out: dict = {}
    for loc in (loc_res.data or []):
        mode = mode_by_microsite.get(loc.get("microsite_id"))
        sk = _norm_id(loc.get("shopkeeper_id"))
        if not mode or sk is None:
            continue
        current = out.get(sk)
        if current is None or _PAYMENT_RESTRICTIVENESS[mode] < _PAYMENT_RESTRICTIVENESS[current]:
            out[sk] = mode
    return out


async def get_payment_map() -> dict:
    """{ "12": "prepaid_only", "7": "cod_and_prepaid", ... } — shopkeepers whose
    microsite(s) have no payment mode are absent (= legacy, COD allowed).
    Raises if the lookup breaks; callers decide whether to fail closed."""
    cached = await two_layer_get(PAYMENT_MAP_KEY)
    if cached is not None:
        return cached
    try:
        data = await _build_payment_map()
    except Exception as e:
        logger.error(f"Could not build payment map: {e}", exc_info=True)
        raise
    await two_layer_set(PAYMENT_MAP_KEY, data, redis_ttl=_PAYMENT_MAP_TTL, mem_ttl=_PAYMENT_MAP_TTL)
    return data


async def get_shopkeeper_payment_mode(shopkeeper_id) -> Optional[str]:
    """'prepaid_only' | 'cod_and_prepaid' | None (no payment mode = legacy)."""
    sk = _norm_id(shopkeeper_id)
    if sk is None:
        return None
    return (await get_payment_map()).get(sk)


async def payment_modes_for_info(info_by_product: dict) -> dict:
    """{product_id: payment_mode_or_None}, given the result of
    plans_for_products(). Adds NO products query — it only reads the cached
    payment map (which is why create_order passes in what it already fetched)."""
    payment_map = await get_payment_map()
    out = {}
    for pid, v in (info_by_product or {}).items():
        sk = _norm_id((v or {}).get("shopkeeper_id"))
        out[pid] = payment_map.get(sk) if sk is not None else None
    return out


async def orderability_with_payment(product_ids: list) -> dict:
    """Same as orderability(), plus `prepaid_only`:
        {product_id: {"can_order": bool, "ships_itself": bool, "prepaid_only": bool}}
    One products query + the two cached maps. Used by POST /api/products/orderability.

    prepaid_only is only ever True for items that can be ordered (a showcase
    item is refused before payment matters). Display only: create_order
    enforces the rule itself. If the payment lookup breaks, prepaid_only is
    reported True for every item so the page hides COD — the same direction
    create_order fails in (it refuses COD when it cannot verify)."""
    ids = _valid_uuids(product_ids)
    info = await plans_for_products(ids)
    try:
        modes = await payment_modes_for_info(info)
        lookup_ok = True
    except Exception as e:
        logger.error(f"Payment lookup failed for orderability: {e}", exc_info=True)
        modes, lookup_ok = {}, False
    try:
        fee_map = await get_self_ship_fee_map()
    except Exception as e:
        logger.error(f"Self-ship fee lookup failed for orderability: {e}", exc_info=True)
        fee_map = {}   # display only: create_order recomputes the real fee itself
    out = {}
    for pid, v in info.items():
        orderable = can_order(v["plan"])
        prepaid = (not lookup_ok) or (modes.get(pid) == PAYMENT_PREPAID_ONLY)
        ships = shop_ships_itself(v["plan"])
        sk = _norm_id(v.get("shopkeeper_id"))
        entry = {
            "can_order": orderable,
            "ships_itself": ships,
            "prepaid_only": bool(orderable and prepaid),
        }
        if ships and sk is not None:
            # One delivery per shop: the page groups self-ship items by shop_key
            # and charges each shop's fee once.
            entry["shop_key"] = sk
            entry["shop_delivery_fee"] = fee_map.get(sk, DEFAULT_SELF_SHIP_FEE)
        out[pid] = entry
    return out