import logging
from datetime import datetime, timedelta, timezone
from collections import Counter
from pydantic import BaseModel
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from utils.db import supabase_admin, run_query
from utils.auth_utils import require_shopkeeper
from utils.cache import (
    two_layer_get, two_layer_set, two_layer_clear_pattern,
    cache_clear_pattern, mem_clear_pattern,
)
from utils.notifications import check_out_of_stock
from routers.shopkeeper_payouts import (
    order_payout, commission_taken, settlement_totals, fetch_payable_orders, _PAGE_SIZE,
)
from utils.plans import (
    get_shopkeeper_plan, shop_ships_itself, get_self_ship_fee_map, set_self_ship_fee,
    DEFAULT_SELF_SHIP_FEE, MAX_SELF_SHIP_FEE, _norm_id,
)
from utils.stock_utils import uses_variant_stock, merge_variant_stock_update, derive_total_from_variants

logger = logging.getLogger(__name__)
router = APIRouter()

# Fields shown to the shopkeeper for their own live products. Deliberately
# excludes our_price/mrp/profit — the shopkeeper only ever sees the price
# they get paid (shopkeeper_price), never the margin on top of it.
SHOPKEEPER_PRODUCT_FIELDS = "id,name,category,gender,shopkeeper_price,sizes,colors,size_stock,color_stock,variant_stock,stock,image,created_at"

# Same fields, plus what's needed to render per-size/per-colour stock
# controls on the shopkeeper's own Stock page.
SHOPKEEPER_STOCK_FIELDS = "id,name,category,image,sizes,colors,stock,size_stock,color_stock,variant_stock"


@router.get("/me")
async def me(shopkeeper=Depends(require_shopkeeper)):
    cache_key = f"shopkeeper:me:{shopkeeper['shopkeeper_id']}"
    try:
        cached = await two_layer_get(cache_key)
        if cached is not None:
            return cached
        res = await run_query(
            supabase_admin.table("shopkeepers").select("id,shop_name,shopkeeper_name,contact")
            .eq("id", shopkeeper["shopkeeper_id"]).single()
        )
        if not res.data:
            raise HTTPException(status_code=404, detail="Shopkeeper not found")
        data = {**res.data, "code": f"#{res.data['id']:03d}"}
        await two_layer_set(cache_key, data, redis_ttl=900, mem_ttl=120)
        return data
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to fetch shopkeeper profile: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch profile")


@router.get("/products")
async def my_products(shopkeeper=Depends(require_shopkeeper)):
    cache_key = f"shopkeeper:products:{shopkeeper['shopkeeper_id']}"
    try:
        cached = await two_layer_get(cache_key)
        if cached is not None:
            return cached
        res = await run_query(
            supabase_admin.table("products").select(SHOPKEEPER_PRODUCT_FIELDS)
            .eq("shopkeeper_id", shopkeeper["shopkeeper_id"])
            .order("created_at", desc=True)
        )
        data = res.data or []
        await two_layer_set(cache_key, data, redis_ttl=300, mem_ttl=60)
        return data
    except Exception as e:
        logger.error(f"Failed to fetch shopkeeper products: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch your products")


# ─── STOCK MANAGEMENT (shopkeeper's own live products only) ────────────────
# Mirrors the admin stock-list / stock-update endpoints in routers/products.py,
# but scoped to the requesting shopkeeper's own products only — a shopkeeper
# can never see or touch another shopkeeper's stock. Text/number only, no
# image handling, so this stays lightweight even on a phone connection.

@router.get("/stock-list")
async def my_stock_list(shopkeeper=Depends(require_shopkeeper)):
    cache_key = f"shopkeeper:stock-list:{shopkeeper['shopkeeper_id']}"
    try:
        cached = await two_layer_get(cache_key)
        if cached is not None:
            return cached
        res = await run_query(
            supabase_admin.table("products").select(SHOPKEEPER_STOCK_FIELDS)
            .eq("shopkeeper_id", shopkeeper["shopkeeper_id"])
            .order("name")
        )
        data = res.data or []
        await two_layer_set(cache_key, data, redis_ttl=300, mem_ttl=30)
        return data
    except Exception as e:
        logger.error(f"Failed to fetch shopkeeper stock list: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch your stock")


class ShopkeeperStockUpdate(BaseModel):
    stock: Optional[int] = None
    size_stock: Optional[dict] = None
    color_stock: Optional[dict] = None
    # Colour-first products: {"White": {"S": 3, "M": 5}}; overall total is derived.
    variant_stock: Optional[dict] = None


async def _clear_shopkeeper_and_public_caches(shopkeeper_id: int):
    await two_layer_clear_pattern(f"shopkeeper:stock-list:{shopkeeper_id}")
    await two_layer_clear_pattern(f"shopkeeper:products:{shopkeeper_id}")
    # A stock edit changes the Stock Health section of /analytics — clear it
    # too so that page doesn't show a stale low/out-of-stock list for up to
    # 5 minutes. (Earnings/Sales sections of the same cached payload get
    # recomputed as a side effect, which is harmless.)
    await two_layer_clear_pattern(f"shopkeeper:analytics:{shopkeeper_id}")
    await cache_clear_pattern("products:*")
    await two_layer_clear_pattern("products:filter-options:*")
    mem_clear_pattern("product:")


@router.put("/stock/{product_id}")
async def update_my_stock(product_id: str, data: ShopkeeperStockUpdate, shopkeeper=Depends(require_shopkeeper)):
    """Add/reduce stock (overall and/or per size/colour) on one of the
    shopkeeper's own live products. Ownership is verified before any write —
    a shopkeeper can never modify a product that isn't theirs."""
    try:
        owner_check = await run_query(
            supabase_admin.table("products").select("id,name,shopkeeper_id,stock,size_stock,color_stock,variant_stock").eq("id", product_id).single()
        )
        if not owner_check.data:
            raise HTTPException(status_code=404, detail="Product not found")
        if owner_check.data.get("shopkeeper_id") != shopkeeper["shopkeeper_id"]:
            raise HTTPException(status_code=403, detail="You can only manage stock for your own products")
        before_stock = owner_check.data

        updates = {}
        if uses_variant_stock(before_stock):
            if data.stock is not None or data.size_stock is not None or data.color_stock is not None:
                raise HTTPException(status_code=400, detail="This product tracks stock per colour and size — change those counts instead.")
            if data.variant_stock is not None:
                try:
                    new_vs = merge_variant_stock_update(before_stock.get("variant_stock") or {}, data.variant_stock)
                except ValueError as e:
                    raise HTTPException(status_code=400, detail=str(e))
                updates["variant_stock"] = new_vs
                updates["stock"] = derive_total_from_variants(new_vs)
        else:
            if data.variant_stock is not None:
                raise HTTPException(status_code=400, detail="This product doesn't track stock per colour and size.")
            if data.stock is not None:
                updates["stock"] = max(0, data.stock)
            if data.size_stock is not None:
                updates["size_stock"] = {k: max(0, v) for k, v in data.size_stock.items()}
            if data.color_stock is not None:
                updates["color_stock"] = {k: max(0, v) for k, v in data.color_stock.items()}
        if not updates:
            raise HTTPException(status_code=400, detail="No fields to update")

        res = await run_query(supabase_admin.table("products").update(updates).eq("id", product_id))
        await _clear_shopkeeper_and_public_caches(shopkeeper["shopkeeper_id"])
        logger.info(f"Shopkeeper {shopkeeper['shopkeeper_id']} updated stock for product {product_id}: {updates}")
        updated = res.data[0] if res.data else {}
        await check_out_of_stock(
            product_id, before_stock.get("name") or "Product",
            before_stock,
            {"stock": updated.get("stock"), "size_stock": updated.get("size_stock"), "color_stock": updated.get("color_stock"), "variant_stock": updated.get("variant_stock")},
        )
        return updated
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update stock for {product_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update stock")


# ─── ANALYTICS (shopkeeper's own earnings / sales / stock health) ──────────
# A NEW, read-only page — separate from the admin panel's own cross-shop
# /api/analytics/overview, and separate from what's already shown on this
# shopkeeper's own Products/Orders/Stock pages. Everything below is scoped
# to shopkeeper["shopkeeper_id"] and built only from shopkeeper_price — the
# fields selected from `orders` never include our_price/profit, and no
# other shopkeeper's or customer's data is ever touched.

# product/status/payment fields only — no our_price, no profit, no customer
# name/phone/address. Mirrors the field list already used by GET
# /api/orders/shopkeeper/mine.
SHOPKEEPER_ORDER_ANALYTICS_FIELDS = "id,product_id,product_name,size,color,shopkeeper_price,payment_status,status,created_at"

# "Sold"/"active" for sales-performance purposes mirrors the admin
# analytics overview's own definition of an active order.
_INACTIVE_ORDER_STATUSES = ("cancelled", "refunded")


def _start_of_week(dt: datetime) -> datetime:
    return (dt - timedelta(days=dt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def _start_of_month(dt: datetime) -> datetime:
    return dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _start_of_prev_month(dt: datetime) -> datetime:
    last_month_end = _start_of_month(dt) - timedelta(days=1)
    return _start_of_month(last_month_end)


def _pct_change(current: int, prev: int) -> float:
    if prev:
        return round((current - prev) / prev * 100, 1)
    return 100.0 if current else 0.0


def _price(o: dict) -> float:
    return float(o.get("shopkeeper_price") or 0)


@router.get("/analytics")
async def my_analytics(shopkeeper=Depends(require_shopkeeper)):
    sk_id = shopkeeper["shopkeeper_id"]
    cache_key = f"shopkeeper:analytics:{sk_id}"
    try:
        cached = await two_layer_get(cache_key)
        if cached is not None:
            return cached

        # All of this shopkeeper's orders. Paginated the same way as the
        # admin analytics overview (routers/analytics.py) — scoped to one
        # shopkeeper this is normally small, but stays correct at any
        # volume without pulling more columns than needed.
        all_orders = []
        page, page_size = 0, 1000
        while True:
            batch_res = await run_query(
                supabase_admin.table("orders").select(SHOPKEEPER_ORDER_ANALYTICS_FIELDS)
                .eq("shopkeeper_id", sk_id)
                .range(page * page_size, (page + 1) * page_size - 1)
            )
            batch = batch_res.data or []
            all_orders.extend(batch)
            if len(batch) < page_size:
                break
            page += 1

        now = datetime.now(timezone.utc)
        start_week = _start_of_week(now)
        start_prev_week = start_week - timedelta(days=7)
        start_month = _start_of_month(now)
        start_prev_month = _start_of_prev_month(now)

        def created(o):
            return o.get("created_at") or ""

        active = [o for o in all_orders if o.get("status") not in _INACTIVE_ORDER_STATUSES]
        # Earnings only ever count DELIVERED orders, per the brief — a
        # shipped-but-not-delivered order isn't "earned" yet.
        delivered = [o for o in all_orders if o.get("status") == "delivered"]

        # ── 1. EARNINGS ─────────────────────────────────────────────────
        total_earned = sum(_price(o) for o in delivered)
        month_earned = sum(_price(o) for o in delivered if created(o) >= start_month.isoformat())


        # ── 2. SALES PERFORMANCE ────────────────────────────────────────
        product_units = Counter()
        product_names = {}
        size_counts = Counter()
        color_counts = Counter()
        for o in active:
            key = o.get("product_id") or o.get("product_name")
            product_units[key] += 1
            product_names[key] = o.get("product_name") or "Unnamed product"
            if o.get("size"):
                size_counts[o["size"]] += 1
            if o.get("color"):
                color_counts[o["color"]] += 1

        units_by_product = [
            {"product_name": product_names[k], "units": v}
            for k, v in product_units.most_common()
        ]
        best_sizes = [{"size": s, "count": c} for s, c in size_counts.most_common()]
        best_colors = [{"color": col, "count": c} for col, c in color_counts.most_common()]

        week_orders = [o for o in active if created(o) >= start_week.isoformat()]
        prev_week_orders = [o for o in active if start_prev_week.isoformat() <= created(o) < start_week.isoformat()]
        month_orders = [o for o in active if created(o) >= start_month.isoformat()]
        prev_month_orders = [o for o in active if start_prev_month.isoformat() <= created(o) < start_month.isoformat()]

        # ── 3. STOCK HEALTH ─────────────────────────────────────────────
        # Same low-stock threshold as the admin panel's own dashboard
        # (routers/admin.py: 0 < stock <= 2 is "low", 0 is "out").
        prod_res = await run_query(
            supabase_admin.table("products").select("id,name,image,stock")
            .eq("shopkeeper_id", sk_id)
        )
        products = prod_res.data or []
        low_stock = [p for p in products if 0 < (p.get("stock") or 0) <= 2]
        out_of_stock = [p for p in products if (p.get("stock") or 0) == 0]

        pending_req_res = await run_query(
            supabase_admin.table("product_requests").select("id", count="exact")
            .eq("shopkeeper_id", sk_id).eq("status", "pending")
        )
        pending_requests_count = pending_req_res.count or 0

        result = {
            "earnings": {
                "total_earned": round(total_earned, 2),
                "this_month_earned": round(month_earned, 2),
            },
            "sales": {
                "units_by_product": units_by_product,
                "best_sizes": best_sizes,
                "best_colors": best_colors,
                "orders_this_week": {
                    "count": len(week_orders), "prev_count": len(prev_week_orders),
                    "change_pct": _pct_change(len(week_orders), len(prev_week_orders)),
                },
                "orders_this_month": {
                    "count": len(month_orders), "prev_count": len(prev_month_orders),
                    "change_pct": _pct_change(len(month_orders), len(prev_month_orders)),
                },
            },
            "stock": {
                "low_stock": [{"id": p["id"], "name": p["name"], "image": p.get("image"), "stock": p.get("stock")} for p in low_stock],
                "out_of_stock": [{"id": p["id"], "name": p["name"], "image": p.get("image"), "stock": p.get("stock")} for p in out_of_stock],
                "pending_requests_count": pending_requests_count,
            },
        }
        await two_layer_set(cache_key, result, redis_ttl=300, mem_ttl=60)
        return result
    except Exception as e:
        logger.error(f"Failed to fetch shopkeeper analytics for {sk_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch analytics")


# ─── SETTLEMENTS + ORDERED ITEMS (Analytics page, strictly READ-ONLY) ──────
# What we have paid this shop / still owe it, and the shop's own ordered
# items with the amount it receives for each. The numbers come from the SAME
# helpers the admin shopkeeper-detail page uses (routers/shopkeeper_payouts.py),
# so the two can never disagree. There is deliberately no write endpoint for a
# shopkeeper: only admin can mark an order paid / unpaid.
#
# Security: the shop id comes ONLY from the logged-in session. The response is
# built from an explicit whitelist: no our_price, profit, pricing model name,
# pricing amount or customer details are ever selected or returned.
SHOPKEEPER_PAYOUT_ORDER_FIELDS = (
    "id,product_name,product_image,size,color,shopkeeper_price,"
    "status,created_at,shopkeeper_paid_at,shopkeeper_paid_amount"
)


@router.get("/payouts")
async def my_payouts(
    show: str = Query("all", pattern="^(all|unpaid|paid)$"),
    page: int = Query(0, ge=0),
    shopkeeper=Depends(require_shopkeeper),
):
    sk_id = shopkeeper["shopkeeper_id"]
    # Very short TTL: admin Paid / Undo / pricing changes clear it explicitly
    # (clear_shopkeeper_payout_cache); the short TTL only covers changes made
    # elsewhere, e.g. an order being cancelled.
    cache_key = f"shopkeeper:payouts:{sk_id}:{show}:{page}"
    try:
        cached = await two_layer_get(cache_key)
        if cached is not None:
            return cached

        sk_res = await run_query(
            supabase_admin.table("shopkeepers").select("id,pricing_model,pricing_amount")
            .eq("id", sk_id).maybe_single()
        )
        sk = sk_res.data if sk_res else None
        if not sk:
            raise HTTPException(status_code=404, detail="Shopkeeper not found")

        totals = await settlement_totals(sk_id, sk)
        rows = await fetch_payable_orders(sk_id, SHOPKEEPER_PAYOUT_ORDER_FIELDS, show, page)

        orders = [{
            "id": o["id"],
            "product_name": o.get("product_name"),
            "product_image": o.get("product_image"),
            "size": o.get("size"),
            "color": o.get("color"),
            "status": o.get("status"),
            "created_at": o.get("created_at"),
            "shopkeeper_price": o.get("shopkeeper_price"),
            "commission": commission_taken(o, sk),     # None for margin / unset shops
            "payout": order_payout(o, sk),
            "paid": bool(o.get("shopkeeper_paid_at")),
            "paid_at": o.get("shopkeeper_paid_at"),
        } for o in rows]

        result = {
            "summary": {
                "settled": totals["paid"], "settled_count": totals["paid_count"],
                "pending": totals["owed"], "pending_count": totals["unpaid_count"],
            },
            "orders": orders,
            "has_more": len(rows) == _PAGE_SIZE,
        }
        await two_layer_set(cache_key, result, redis_ttl=30, mem_ttl=15)
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to fetch shopkeeper payouts for {sk_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch your payments")


# ─── SELF-SHIP DELIVERY FEE (Analytics page) ────────────────────────────────
# Only shops on the self_ship plan deliver their own orders, so only they get to
# set what customers pay for delivery (default Rs 50 until they change it).
# The shop id comes ONLY from the logged-in session, and the plan is re-checked
# on every write, so a shop can never set or read another shop's fee, and a
# full / legacy shop (Clovical delivers) can't set one at all.

class DeliveryFeeUpdate(BaseModel):
    fee: float


@router.get("/delivery-fee")
async def my_delivery_fee(shopkeeper=Depends(require_shopkeeper)):
    sk_id = shopkeeper["shopkeeper_id"]
    try:
        plan = await get_shopkeeper_plan(sk_id)
        if not shop_ships_itself(plan):
            return {"applicable": False}
        fee_map = await get_self_ship_fee_map(fresh=True)
        key = _norm_id(sk_id)
        return {
            "applicable": True,
            "fee": fee_map.get(key, DEFAULT_SELF_SHIP_FEE),
            "default": DEFAULT_SELF_SHIP_FEE,
            "max": MAX_SELF_SHIP_FEE,
            "is_default": key not in fee_map,
        }
    except Exception as e:
        logger.error(f"Failed to fetch delivery fee for shopkeeper {sk_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to load your delivery fee")


@router.put("/delivery-fee")
async def update_my_delivery_fee(data: DeliveryFeeUpdate, shopkeeper=Depends(require_shopkeeper)):
    sk_id = shopkeeper["shopkeeper_id"]
    if not (0 <= data.fee <= MAX_SELF_SHIP_FEE):   # also rejects NaN
        raise HTTPException(status_code=400, detail=f"Delivery fee must be between ₹0 and ₹{int(MAX_SELF_SHIP_FEE)}.")
    try:
        plan = await get_shopkeeper_plan(sk_id)
    except Exception as e:
        logger.error(f"Plan lookup failed on delivery fee update for {sk_id}: {e}", exc_info=True)
        raise HTTPException(status_code=503, detail="Couldn't verify your plan right now. Please try again.")
    if not shop_ships_itself(plan):
        raise HTTPException(status_code=403, detail="Only shops on the self-ship plan can set their own delivery fee.")
    try:
        saved = await set_self_ship_fee(sk_id, data.fee)
        logger.info(f"Shopkeeper {sk_id} set self-ship delivery fee to {saved}")
        return {"success": True, "fee": saved}
    except Exception as e:
        logger.error(f"Failed to save delivery fee for shopkeeper {sk_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to save your delivery fee")