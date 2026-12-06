"""
Admin: per-shopkeeper pricing model + payout tracking.

  margin      we add `pricing_amount` on top of the shop's price when selling.
              Shop is paid  orders.shopkeeper_price.
  commission  customer pays the shop's price. Shop is paid
              orders.shopkeeper_price - pricing_amount.

Nothing is stored twice. The payout for an order is computed on the fly from
orders.shopkeeper_price + the shopkeeper's model. The only things written are
the model/amount (shopkeepers) and, when admin clicks Paid, a timestamp and the
amount actually paid (orders), so past payments never change if a commission is
edited later.
"""
import logging
from datetime import datetime, timezone
from typing import Optional, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from utils.auth_utils import require_admin
from utils.cache import two_layer_clear_pattern
from utils.db import supabase_admin, run_query

logger = logging.getLogger(__name__)
router = APIRouter()

MODEL_MARGIN = "margin"
MODEL_COMMISSION = "commission"
_EXCLUDED_STATUSES = ("cancelled", "refunded")   # never owed to the shop
_PAGE_SIZE = 200


def payout_for(shopkeeper_price, shopkeeper: dict) -> float:
    """What we pay the shop for ONE order line. Single source of truth."""
    base = float(shopkeeper_price or 0)
    if (shopkeeper or {}).get("pricing_model") == MODEL_COMMISSION:
        return round(max(base - float((shopkeeper or {}).get("pricing_amount") or 0), 0), 2)
    return round(base, 2)          # margin model, or model not set yet


def order_payout(order: dict, shopkeeper: dict) -> float:
    """Amount for ONE order row. Paid orders use the frozen amount that was
    actually paid (so a later commission edit never rewrites history); unpaid
    orders use the live payout_for(). Used by BOTH the admin page and the
    shopkeeper Analytics page so the two can never disagree."""
    if order.get("shopkeeper_paid_at") and order.get("shopkeeper_paid_amount") is not None:
        return round(float(order["shopkeeper_paid_amount"]), 2)
    return payout_for(order.get("shopkeeper_price"), shopkeeper)


def commission_taken(order: dict, shopkeeper: dict) -> Optional[float]:
    """Commission deducted from this order, for display to the SHOPKEEPER.
    Derived (price - payout), nothing extra is stored, and for a paid order it
    reflects what was really deducted when it was paid. None unless the shop is
    a commission shop and something was actually deducted, so margin shops
    never get a number that hints at a margin."""
    if (shopkeeper or {}).get("pricing_model") != MODEL_COMMISSION:
        return None
    taken = round(max(float(order.get("shopkeeper_price") or 0) - order_payout(order, shopkeeper), 0), 2)
    return taken if taken > 0 else None


async def settlement_totals(sk_id: int, shopkeeper: dict) -> dict:
    """Totals over ALL of the shop's payable orders (cancelled/refunded
    excluded). Only three small columns are read; nothing is stored."""
    res = await run_query(
        supabase_admin.table("orders")
        .select("shopkeeper_price,shopkeeper_paid_at,shopkeeper_paid_amount")
        .eq("shopkeeper_id", sk_id)
        .not_.in_("status", list(_EXCLUDED_STATUSES))
    )
    owed = paid = 0.0
    unpaid_count = paid_count = 0
    for o in (res.data or []):
        if o.get("shopkeeper_paid_at"):
            paid += order_payout(o, shopkeeper)
            paid_count += 1
        else:
            owed += order_payout(o, shopkeeper)
            unpaid_count += 1
    return {
        "owed": round(owed, 2), "unpaid_count": unpaid_count,
        "paid": round(paid, 2), "paid_count": paid_count,
    }


async def fetch_payable_orders(sk_id: int, columns: str, show: str, page: int) -> list:
    """One page (newest first) of the shop's payable orders. `columns` lets each
    caller select only what it is allowed to return."""
    q = (
        supabase_admin.table("orders")
        .select(columns)
        .eq("shopkeeper_id", sk_id)
        .not_.in_("status", list(_EXCLUDED_STATUSES))
        .order("created_at", desc=True)
        .range(page * _PAGE_SIZE, (page + 1) * _PAGE_SIZE - 1)
    )
    if show == "unpaid":
        q = q.is_("shopkeeper_paid_at", "null")
    elif show == "paid":
        q = q.not_.is_("shopkeeper_paid_at", "null")
    return (await run_query(q)).data or []


async def clear_shopkeeper_payout_cache(sk_id: int):
    """Drop the shopkeeper-side Analytics payout cache (every show/page key)."""
    await two_layer_clear_pattern(f"shopkeeper:payouts:{sk_id}:*")


def suggested_our_price(shopkeeper_price, shopkeeper: Optional[dict]) -> Optional[float]:
    """Customer-facing price to pre-fill on the Requests review screen.
    None when the shop's model has not been set (admin types it as before)."""
    if not shopkeeper or not shopkeeper.get("pricing_model"):
        return None
    base = float(shopkeeper_price or 0)
    if shopkeeper["pricing_model"] == MODEL_MARGIN:
        return round(base + float(shopkeeper.get("pricing_amount") or 0), 2)
    return round(base, 2)          # commission: customer pays the shop's own price


class PricingUpdate(BaseModel):
    pricing_model: Optional[Literal["margin", "commission"]] = None
    pricing_amount: Optional[float] = Field(None, ge=0, le=100000)


async def _get_shopkeeper(sk_id: int) -> dict:
    res = await run_query(
        supabase_admin.table("shopkeepers")
        .select("id,shop_name,shopkeeper_name,contact,city,pricing_model,pricing_amount")
        .eq("id", sk_id).maybe_single()
    )
    sk = res.data if res else None
    if not sk:
        raise HTTPException(status_code=404, detail="Shopkeeper not found")
    return sk


@router.get("/{sk_id}")
async def shopkeeper_payout_page_data(
    sk_id: int,
    show: str = Query("all", pattern="^(all|unpaid|paid)$"),
    page: int = Query(0, ge=0),
    admin=Depends(require_admin),
):
    """Shop details + totals + this shop's orders with the amount we owe for each."""
    try:
        sk = await _get_shopkeeper(sk_id)

        summary = await settlement_totals(sk_id, sk)

        rows = await fetch_payable_orders(
            sk_id,
            "id,product_id,product_name,product_image,size,color,shopkeeper_price,"
            "status,payment_type,created_at,shopkeeper_paid_at,shopkeeper_paid_amount",
            show, page,
        )

        orders = []
        for o in rows:
            orders.append({
                "id": o["id"],
                "product_name": o["product_name"],
                "product_image": o.get("product_image"),
                "size": o.get("size"),
                "color": o.get("color"),
                "status": o.get("status"),
                "payment_type": o.get("payment_type"),
                "created_at": o.get("created_at"),
                "shopkeeper_price": o.get("shopkeeper_price"),
                "payout": order_payout(o, sk),
                "paid": bool(o.get("shopkeeper_paid_at")),
                "paid_at": o.get("shopkeeper_paid_at"),
            })

        return {
            "shopkeeper": {**sk, "code": f"#{sk['id']:03d}"},
            "summary": summary,
            "orders": orders,
            "has_more": len(rows) == _PAGE_SIZE,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to load payout data for shopkeeper {sk_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to load shopkeeper details")


@router.put("/{sk_id}/pricing")
async def set_pricing(sk_id: int, data: PricingUpdate, admin=Depends(require_admin)):
    """Set (or clear) the model and the amount this shop agreed to."""
    if data.pricing_model and data.pricing_amount is None:
        raise HTTPException(status_code=400, detail="Enter the amount the shop agreed to (Rs per item)")
    try:
        await _get_shopkeeper(sk_id)
        update = ({"pricing_model": data.pricing_model, "pricing_amount": data.pricing_amount}
                  if data.pricing_model else {"pricing_model": None, "pricing_amount": None})
        await run_query(supabase_admin.table("shopkeepers").update(update).eq("id", sk_id))
        await two_layer_clear_pattern("shopkeepers:*")
        await clear_shopkeeper_payout_cache(sk_id)
        logger.info(f"Shopkeeper {sk_id} pricing set to {update} by admin {admin['sub']}")
        return {"success": True, **update}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to set pricing for shopkeeper {sk_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to save pricing model")


@router.post("/{sk_id}/orders/{order_id}/paid")
async def mark_paid(sk_id: int, order_id: str, admin=Depends(require_admin)):
    sk = await _get_shopkeeper(sk_id)
    if not sk.get("pricing_model"):
        raise HTTPException(status_code=400, detail="Choose Margin or Commission for this shop first")
    try:
        res = await run_query(
            supabase_admin.table("orders")
            .select("id,shopkeeper_id,shopkeeper_price,status,shopkeeper_paid_at")
            .eq("id", order_id).maybe_single()
        )
        order = res.data if res else None
        if not order or order.get("shopkeeper_id") != sk_id:
            raise HTTPException(status_code=404, detail="Order not found for this shopkeeper")
        if order.get("status") in _EXCLUDED_STATUSES:
            raise HTTPException(status_code=400, detail=f"Order is {order['status']} - nothing to pay")
        if order.get("shopkeeper_paid_at"):
            raise HTTPException(status_code=409, detail="Already marked as paid")

        amount = payout_for(order["shopkeeper_price"], sk)
        now = datetime.now(timezone.utc).isoformat()
        # the is_null guard makes a double-click / two admins race harmless
        upd = await run_query(
            supabase_admin.table("orders")
            .update({"shopkeeper_paid_at": now, "shopkeeper_paid_amount": amount})
            .eq("id", order_id).is_("shopkeeper_paid_at", "null")
        )
        if not upd.data:
            raise HTTPException(status_code=409, detail="Already marked as paid")
        await clear_shopkeeper_payout_cache(sk_id)
        logger.info(f"Order {order_id} marked paid to shopkeeper {sk_id}: Rs {amount} by admin {admin['sub']}")
        return {"success": True, "payout": amount, "paid_at": now}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to mark order {order_id} paid: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to mark as paid")


@router.post("/{sk_id}/orders/{order_id}/unpaid")
async def mark_unpaid(sk_id: int, order_id: str, admin=Depends(require_admin)):
    """Undo for a mis-click."""
    try:
        upd = await run_query(
            supabase_admin.table("orders")
            .update({"shopkeeper_paid_at": None, "shopkeeper_paid_amount": None})
            .eq("id", order_id).eq("shopkeeper_id", sk_id)
        )
        if not upd.data:
            raise HTTPException(status_code=404, detail="Order not found for this shopkeeper")
        await clear_shopkeeper_payout_cache(sk_id)
        logger.warning(f"Order {order_id} payout to shopkeeper {sk_id} UNDONE by admin {admin['sub']}")
        return {"success": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to undo payout for order {order_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to undo")