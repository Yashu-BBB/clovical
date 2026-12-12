import re
import uuid
import asyncio
import base64
import logging
from typing import Literal
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Request, HTTPException, Depends, UploadFile, File
from pydantic import BaseModel, Field
from slowapi import Limiter
from slowapi.util import get_remote_address
from utils.db import supabase_admin, run_query, run_blocking
from utils.auth_utils import require_admin, require_shopkeeper, require_customer
from utils.captcha import verify_turnstile
from utils.nimbuspost import (
    create_shipment, schedule_pickup, get_label_pdf, cancel_shipment,
    is_configured as nimbuspost_is_configured,
)
from utils.nimbuspost_status import SHIPPED_STATUSES
from utils.label_generator import build_shopkeeper_package_pdf
from utils.cache import cache_get, cache_set, cache_delete, two_layer_get, two_layer_set, mem_clear_pattern, cache_clear_pattern
from utils.notifications import notify_admins, notify_shopkeeper, notify_customer, check_out_of_stock
from utils.stock_utils import (
    uses_variant_stock, variant_count, apply_variant_delta, derive_total_from_variants,
)
from utils.sms_utils import send_order_sms
from utils.plans import (
    plans_for_products, can_order, delivery_mode_for_plan, order_is_self_ship,
    MODE_SELF_SHIP, MODE_LEGACY, get_self_ship_fee_map, DEFAULT_SELF_SHIP_FEE, _norm_id,
    payment_modes_for_info, PAYMENT_PREPAID_ONLY,
)
# Reused as-is for the Cashfree path below — create_order() must never
# reimplement Cashfree order-creation/session logic itself (see routers/
# payments.py docstring for why that file owns this end-to-end).
from routers.payments import create_payment_session, CreateSessionRequest

logger = logging.getLogger(__name__)
router = APIRouter()
limiter = Limiter(key_func=get_remote_address)


class CartItemIn(BaseModel):
    product_id: str = Field(..., max_length=36)
    size: str = Field(..., max_length=50)
    color: str = Field(..., max_length=100)
    # How many units of this exact product/size/colour combo. Defaults to 1
    # so any old/cached frontend build that still omits qty keeps working
    # exactly as it did as a single-unit line.
    qty: int = Field(1, ge=1, le=20)


class OrderRequest(BaseModel):
    customer_name: str = Field(..., max_length=200)
    customer_phone: str = Field(..., max_length=10, min_length=10)
    address_line1: str = Field(..., max_length=200)
    address_line2: str = Field("", max_length=200)
    customer_address: str = Field("", max_length=500)
    customer_city: str = Field(..., max_length=100)
    customer_pincode: str = Field(..., max_length=6, min_length=6)
    # NimbusPost cannot book a shipment without the delivery state. Declared
    # optional HERE (default "") only so an old/cached checkout page that does
    # not send it gets a clear 400 from create_order() instead of a raw 422;
    # create_order() rejects an empty or unknown value.
    customer_state: str = Field("", max_length=60)
    # The whole cart, not just one product — every distinct product/size/
    # colour line the customer had in their cart at checkout. Each line
    # becomes its own order row(s) below (see create_order()), all sharing
    # one checkout_group_id.
    items: list[CartItemIn] = Field(..., min_length=1, max_length=20)
    captcha_token: str = Field("", max_length=2000)
    # "cod" or "cashfree" only — anything else is rejected by pydantic
    # before create_order() ever runs. There is deliberately no "upi"
    # option any more: that was the old WhatsApp-screenshot flow, which
    # customers no longer place orders through (see create_order()).
    payment_method: Literal["cod", "cashfree"]


class StatusUpdate(BaseModel):
    status: str
    tracking_id: str | None = None
    courier_name: str | None = None
    payment_status: str | None = None
    refund_status: str | None = None


class SelfShipStatusUpdate(BaseModel):
    # Only for orders whose delivery_mode is self_ship (the shop delivers).
    status: Literal["shipped", "delivered"]
    tracking_note: str | None = Field(default=None, max_length=200)


class PackingStatusUpdate(BaseModel):
    # A shopkeeper-only, physical-preparation concept — deliberately separate
    # from the order lifecycle `status` field above (pending/confirmed/
    # shipped/delivered/cancelled/refunded), which only admin controls via
    # update_order(). This never touches `status`.
    packing_status: Literal["unpacked", "packed", "shipped"]


# ─── Indian states / union territories (customer_state) ────────────────────
# Canonical spellings stored on orders.customer_state and sent to NimbusPost.
# TODO: confirm NimbusPost accepts exactly these spellings (esp. "Delhi",
# "Odisha", "Jammu and Kashmir", "Dadra and Nagar Haveli and Daman and Diu").
INDIAN_STATES_AND_UTS = [
    "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh",
    "Goa", "Gujarat", "Haryana", "Himachal Pradesh", "Jharkhand", "Karnataka",
    "Kerala", "Madhya Pradesh", "Maharashtra", "Manipur", "Meghalaya", "Mizoram",
    "Nagaland", "Odisha", "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu",
    "Telangana", "Tripura", "Uttar Pradesh", "Uttarakhand", "West Bengal",
    # Union territories
    "Andaman and Nicobar Islands", "Chandigarh",
    "Dadra and Nagar Haveli and Daman and Diu", "Delhi", "Jammu and Kashmir",
    "Ladakh", "Lakshadweep", "Puducherry",
]
_STATE_LOOKUP = {" ".join(s_.lower().split()): s_ for s_ in INDIAN_STATES_AND_UTS}


def normalize_indian_state(value: str | None) -> str | None:
    """Returns the canonical state/UT name for `value` (case/space-insensitive),
    or None if it isn't a recognised Indian state or union territory."""
    key = " ".join((value or "").lower().split())
    return _STATE_LOOKUP.get(key)


# ─── NimbusPost auto-ship helpers ──────────────────────────────────────────

# Creation attempts (auto-ship / retry pass) stop after this many failures;
# the admin can still click "Create Shipment" manually after that.
NIMBUSPOST_MAX_ATTEMPTS = 5
# Extra tries allowed for the post-booking steps (pickup / label) on top of
# NIMBUSPOST_MAX_ATTEMPTS, so a permanently failing step cannot spend the
# 60-requests/minute API budget forever.
NIMBUSPOST_MAX_STEP_RETRIES = 10
# Label download is retried inline this many times before the retry pass takes over.
NIMBUSPOST_LABEL_FETCH_TRIES = 3
# The retry pass ignores shipments booked longer ago than this.
NIMBUSPOST_RETRY_WINDOW_DAYS = 14
# Max orders handled per category in a single retry pass.
NIMBUSPOST_RETRY_BATCH = 25

# NimbusPost order_status values after which pickup/label retries make no sense.
_NIMBUSPOST_DEAD_STATUSES = {
    "cancelled", "cancellation_requested", "delivered", "lost", "damaged",
    "rto_initiated", "rto_in_transit", "rto_out_for_delivery", "rto_undelivered",
    "rto_delivered", "rto_acknowledged", "rto_lost", "rto_damaged",
}

# Orders whose post-booking steps are running right now in THIS process (the
# original background task or the retry pass), so the two never overlap.
_POSTBOOKING_IN_FLIGHT: set[str] = set()


def _short_error(result: dict | None) -> str:
    """Admin-safe one-liner from a failed Part-1 result dict, with the error code."""
    result = result or {}
    code = result.get("error_code") or "UNKNOWN"
    text = result.get("error") or "NimbusPost call failed"
    return f"{code}: {text}"[:500]



async def _is_auto_ship_enabled() -> bool:
    """Reads the nimbuspost_auto_mode toggle from the settings table."""
    try:
        res = await run_query(
            supabase_admin.table("settings").select("value").eq("key", "nimbuspost_auto_mode").maybe_single()
        )
        return bool(res.data and res.data.get("value") == "true")
    except Exception as e:
        logger.warning(f"Could not read nimbuspost_auto_mode setting, defaulting to manual: {e}")
        return False


# Flat extra charged on Cash-on-Delivery orders, on top of the admin's base
# delivery fee — covers the extra handling/collection risk COD carries for
# the courier. Kept as a constant (not an admin setting) since it's a fixed
# business rule, not something that needs to change per-shop/per-season the
# way the base delivery fee does.
COD_SURCHARGE = 20.0

# ─── Item-count delivery surcharge ──────────────────────────────────────
# More items in one checkout means more courier weight, so the delivery
# fee steps up as item count grows:
#   1 item  -> +0          (base fee only)
#   2 items -> +11
#   3 items -> +21   (+10 more)
#   4 items -> +31   (+10 more)
#   ...every item after the 2nd adds another flat +10.
# "item count" = total quantity across every cart line (a qty=2 line counts
# as 2 items), matching what the customer sees as their cart count.
ITEM_SURCHARGE_FOR_SECOND_ITEM = 11.0
ITEM_SURCHARGE_PER_EXTRA_ITEM = 10.0


def calc_item_count_surcharge(item_count: int) -> float:
    """Extra delivery fee for a checkout containing `item_count` total units."""
    if item_count <= 1:
        return 0.0
    return ITEM_SURCHARGE_FOR_SECOND_ITEM + ITEM_SURCHARGE_PER_EXTRA_ITEM * (item_count - 2)


# What a single-item order "saved" by not tipping into the 2-item surcharge —
# used purely for the admin-panel display (see routers/admin.py), not stored
# on the order itself.
SINGLE_ITEM_SAVINGS = ITEM_SURCHARGE_FOR_SECOND_ITEM


async def get_delivery_fee() -> float:
    """
    Reads the admin-configured BASE delivery fee from the settings table.
    Defaults to 0 if not set or unreadable, so checkout never breaks.
    Does NOT include the COD surcharge — callers that need the final,
    payment-method-aware fee should add COD_SURCHARGE themselves when
    payment_method == "cod" (see create_order()).
    """
    try:
        res = await run_query(
            supabase_admin.table("settings").select("value").eq("key", "delivery_fee").maybe_single()
        )
        return float(res.data.get("value", 0)) if res.data and res.data.get("value") else 0.0
    except Exception as e:
        logger.warning(f"Could not read delivery_fee setting, defaulting to 0: {e}")
        return 0.0


@router.get("/delivery-fee")
async def public_delivery_fee():
    """Public (no-auth) endpoint the checkout page reads to show the delivery fee."""
    cache_key = "settings:delivery_fee"
    cached = await two_layer_get(cache_key)
    if cached is not None:
        return cached
    result = {"delivery_fee": await get_delivery_fee()}
    await two_layer_set(cache_key, result, redis_ttl=300, mem_ttl=120)
    return result


async def _restore_order_stock(order: dict) -> bool:
    """
    Reverses the per-unit stock decrement create_order() made when this
    order was placed: +1 to the product's overall stock, and +1 to the
    order's specific size/colour entry in size_stock/color_stock if that
    variant is tracked (mirrors the decrement logic in create_order()
    exactly, just in the opposite direction).

    Callers (cancel_order, update_order, admin_delete_order) are
    responsible for checking order.get("stock_restored") before calling
    this and for persisting stock_restored=True on the order row
    afterwards — this function only touches the products table, so a
    single restoration never happens twice for the same order regardless
    of which of those three paths triggers it first.
    """
    product_id = order.get("product_id")
    if not product_id:
        logger.warning(f"Order {order.get('id')} has no product_id — skipping stock restoration")
        return False

    try:
        prod_res = await run_query(supabase_admin.table("products").select("*").eq("id", product_id).single())
        prod = prod_res.data
        if not prod:
            logger.warning(f"Product {product_id} no longer exists — skipping stock restoration for order {order.get('id')}")
            return False

        order_size = order.get("size")
        order_color = order.get("color")

        if uses_variant_stock(prod):
            # Colour-first product: give the unit back to its exact colour+size
            # and re-derive the overall total from the map so the two can never
            # drift. If that colour/size pair no longer exists (e.g. the admin
            # removed it) there is nothing to restore it to.
            variant_map = prod.get("variant_stock") or {}
            if variant_count(variant_map, order_color, order_size) is None:
                logger.warning(f"Order {order.get('id')}: {order_color}/{order_size} no longer stocked on product {product_id} — nothing to restore")
                return True
            updated_variant_map = apply_variant_delta(variant_map, order_color, order_size, +1)
            stock_update = {
                "stock": derive_total_from_variants(updated_variant_map),
                "variant_stock": updated_variant_map,
            }
        else:
            stock_update = {"stock": (prod.get("stock") or 0) + 1}

            size_stock_map = prod.get("size_stock") or {}
            if order_size in size_stock_map and size_stock_map[order_size] is not None:
                updated_size_map = dict(size_stock_map)
                updated_size_map[order_size] = updated_size_map[order_size] + 1
                stock_update["size_stock"] = updated_size_map

            color_stock_map = prod.get("color_stock") or {}
            if order_color in color_stock_map and color_stock_map[order_color] is not None:
                updated_color_map = dict(color_stock_map)
                updated_color_map[order_color] = updated_color_map[order_color] + 1
                stock_update["color_stock"] = updated_color_map

        await run_query(supabase_admin.table("products").update(stock_update).eq("id", product_id))

        # Same cache invalidation as every other stock-changing path in
        # this file (create_order's decrement, etc.) so the storefront
        # doesn't keep serving a stale "out of stock" snapshot.
        mem_clear_pattern("product:")
        await cache_clear_pattern("products:*")

        logger.info(f"Stock restored for order {order.get('id')} (product {product_id}, size={order_size}, color={order_color})")
        return True
    except Exception as e:
        logger.error(f"Failed to restore stock for order {order.get('id')} (product {product_id}): {e}", exc_info=True)
        return False


async def _mark_package_pdf_status(order_id: str, status: str):
    """
    Records the shopkeeper package PDF's state on the order. `status` is one
    of:
      'ready'  — PDF built and stored; downloadable from the admin/shopkeeper
                 panel via GET .../package-pdf below
      'failed' — PDF generation itself failed
    ('sent' was a legacy value written only by the old WhatsApp pull webhook,
    which has been removed — nothing sets it any more. Older rows may still
    carry it, and 'ready'-only handling elsewhere treats that the same as
    any other non-'ready' state.)
    This is what lets admins see (and manually regenerate) orders where the
    PDF never got built, instead of that failure only existing in a log line.
    """
    try:
        await run_query(
            supabase_admin.table("orders").update({"package_pdf_status": status}).eq("id", order_id)
        )
    except Exception as e:
        logger.error(f"Failed to record package_pdf_status={status} for order {order_id}: {e}", exc_info=True)


async def _generate_shopkeeper_package_pdf(order: dict, shopkeeper: dict, nimbuspost_label_bytes: bytes | None) -> bool:
    """
    Builds the 2-page shopkeeper PDF (product photo + either NimbusPost's
    untouched label or our own fallback slip) and STORES it on the order —
    it does NOT send it anywhere.

    Why: this used to push the PDF to the shopkeeper's WhatsApp the instant
    an order was confirmed/shipped. That's a business-initiated message the
    shopkeeper never asked for in that moment, and doing it automatically on
    every single order is exactly the pattern WhatsApp's spam heuristics
    flag — which is what got the number temporarily restricted. Automatic
    pushes are gone for good now, and so is WhatsApp as a delivery channel
    entirely.

    Instead, the PDF sits here (base64, package_pdf_status='ready') until
    the admin or shopkeeper downloads it — see GET .../package-pdf on both
    the admin and shopkeeper routes below, the only places this base64 is
    ever read back out.

    Never raises — a PDF-generation failure must never block order/shipment
    processing. Building (reportlab/pypdf + an image fetch) is blocking
    work, so it runs off the event loop. Returns True if a PDF is stored
    and ready, False if the build failed.
    """
    order_id = order.get("id")
    try:
        # A fallback build (no label bytes) must never overwrite a PDF that was
        # already built from NimbusPost's real label (e.g. a slow fire-and-forget
        # fallback finishing after the real one).
        if not nimbuspost_label_bytes and order_id:
            cur = await run_query(
                supabase_admin.table("orders")
                .select("nimbuspost_label_ok,package_pdf_status").eq("id", order_id).maybe_single()
            )
            row = (cur.data if cur else None) or {}
            if row.get("nimbuspost_label_ok") and row.get("package_pdf_status") == "ready":
                logger.info(f"Order {order_id} already has a package PDF with the real label — skipping fallback build")
                return True
        pdf_bytes = await run_blocking(build_shopkeeper_package_pdf, order, shopkeeper, nimbuspost_label_bytes)
        b64 = base64.b64encode(pdf_bytes).decode()
        await run_query(
            supabase_admin.table("orders").update({
                "package_pdf_status": "ready",
                "package_pdf_base64": b64,
                "package_pdf_filename": f"order_{str(order_id)[:8]}.pdf",
                "package_pdf_generated_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", order_id)
        )
        logger.info(f"Package PDF generated & queued for shopkeeper pickup: order {order_id}")
        return True
    except Exception as e:
        logger.warning(f"Shopkeeper package PDF generation failed for order {order_id}: {e}")
        await _mark_package_pdf_status(order_id, "failed")
        return False


def _fire_and_forget(coro, description: str):
    """
    Schedules `coro` to run without the caller waiting on it. Used for the
    shopkeeper package-PDF generation, which involves an image fetch + PDF
    render and can take a few seconds — previously this was awaited inline,
    which made the admin's /ship request (and NimbusPost's own failure path)
    hang for that whole duration. _generate_shopkeeper_package_pdf already
    never raises and records its own success/failure on the order, so
    there's nothing useful for the caller to await here — but we still
    attach a done-callback to log anything unexpected instead of losing it
    silently.
    """
    task = asyncio.create_task(coro)

    def _log_if_failed(t: asyncio.Task):
        exc = t.exception() if not t.cancelled() else None
        if exc:
            logger.error(f"Background task failed ({description}): {exc}", exc_info=exc)

    task.add_done_callback(_log_if_failed)
    return task


async def _claim_shipment(order_id: str) -> bool:
    """
    Atomically claims this order for shipment creation by flipping
    shipping_status to 'creating', but only if nothing has claimed or
    completed it yet.

    This exists because `if order.get("nimbuspost_awb")` alone is a classic
    check-then-act race: two triggers landing close together (e.g. an admin
    clicking "Ship" at the same moment auto-ship also fires from a status
    update) can both pass that check before either has written anything,
    and both go on to call NimbusPost — creating two shipments (and two
    wallet debits) for one order.

    A single Postgres UPDATE is atomic at the row level, so when two
    requests race to run this at once, only one of them can match the
    WHERE clause and get shipping_status back as 'creating' in its response;
    the other gets an empty result and backs off. That makes the UPDATE
    itself the lock — no separate locking table needed.
    """
    try:
        q = (
            supabase_admin.table("orders")
            .update({"shipping_status": "creating"})
            .eq("id", order_id)
            .is_("nimbuspost_awb", "null")
            .or_("shipping_status.is.null,shipping_status.neq.creating")
        )
        res = await run_query(q)
        return bool(res.data)
    except Exception as e:
        logger.error(f"Shipment claim check failed for order {order_id}: {e}", exc_info=True)
        return False  # fail closed — don't risk a duplicate shipment on a DB error


async def _release_shipment_claim(order_id: str, status: str = "failed"):
    """Releases the 'creating' claim after an unsuccessful attempt, so a
    later retry (manual re-ship or the next auto-ship trigger) isn't
    permanently blocked behind a stuck 'creating' status."""
    try:
        await run_query(
            supabase_admin.table("orders").update({"shipping_status": status}).eq("id", order_id)
        )
    except Exception as e:
        logger.error(f"Failed to release shipment claim for order {order_id}: {e}", exc_info=True)


async def _record_shipment_failure(order_id: str, reason: str):
    """Marks the order's shipment attempt as failed: shipping_status 'failed'
    (which also releases the 'creating' claim), stores the reason for the admin
    and bumps nimbuspost_attempts. Never raises."""
    logger.warning(f"NimbusPost shipment FAILED for order {order_id}: {reason}")
    try:
        cur = await run_query(
            supabase_admin.table("orders").select("nimbuspost_attempts").eq("id", order_id).maybe_single()
        )
        attempts = int(((cur.data if cur else None) or {}).get("nimbuspost_attempts") or 0) + 1
        await run_query(
            supabase_admin.table("orders").update({
                "shipping_status": "failed",
                "nimbuspost_error": reason,
                "nimbuspost_attempts": attempts,
            }).eq("id", order_id)
        )
    except Exception as e:
        logger.error(f"Could not record shipment failure for order {order_id}: {e}", exc_info=True)
        await _release_shipment_claim(order_id, "failed")


async def _run_post_booking_steps(order: dict, shopkeeper: dict | None, do_pickup: bool, do_label: bool) -> dict:
    """
    Everything that follows a successful booking, runnable repeatedly (first
    from the booking's background task, later from the retry pass):
      1. pickup  — schedule_pickup(); sets nimbuspost_pickup_ok only if the
                   courier actually accepted it (courier_scheduled true).
      2. label   — get_label_pdf() (a couple of inline tries), then the REAL,
                   untouched NimbusPost label becomes page 2 of the package PDF
                   and nimbuspost_label_ok is set. If it can't be fetched, the
                   fallback PDF is built (once) and nimbuspost_label_ok stays
                   false so the retry pass fixes it later.
    Never raises. The expiring NimbusPost label URL is never stored.
    Returns {"pickup_ok": bool|None, "label_ok": bool|None} (None = step not run).
    """
    order_id = str(order.get("id"))
    out = {"pickup_ok": None, "label_ok": None}
    if order_id in _POSTBOOKING_IN_FLIGHT:
        logger.info(f"Post-booking steps for order {order_id} already running — skipping overlap")
        return out
    _POSTBOOKING_IN_FLIGHT.add(order_id)
    try:
        shipment_id = order.get("nimbuspost_shipment_id")
        if not shipment_id:
            logger.warning(f"Order {order_id}: no nimbuspost_shipment_id — cannot schedule pickup / fetch label")
            return out

        if do_pickup:
            try:
                pr = await run_blocking(schedule_pickup, str(shipment_id))
            except Exception as e:  # defensive: contract says it never raises
                pr = {"ok": False, "error_code": "EXCEPTION", "error": str(e)}
            if pr.get("ok") and pr.get("courier_scheduled"):
                out["pickup_ok"] = True
                await run_query(supabase_admin.table("orders").update({"nimbuspost_pickup_ok": True}).eq("id", order_id))
                logger.info(f"Pickup scheduled for order {order_id}")
            else:
                out["pickup_ok"] = False
                reason = _short_error(pr) if not pr.get("ok") else "courier declined the pickup request (courier_scheduled=false)"
                logger.warning(f"Pickup NOT scheduled for order {order_id}: {reason} — retry pass will try again")

        if do_label:
            label_bytes = None
            last_reason = ""
            for attempt in range(1, NIMBUSPOST_LABEL_FETCH_TRIES + 1):
                try:
                    lr = await run_blocking(get_label_pdf, str(shipment_id))
                except Exception as e:
                    lr = {"ok": False, "error_code": "EXCEPTION", "error": str(e)}
                pdf = lr.get("pdf_bytes") if lr.get("ok") else None
                if pdf and pdf.startswith(b"%PDF"):
                    label_bytes = pdf
                    break
                last_reason = _short_error(lr) if not lr.get("ok") else "NimbusPost returned a non-PDF label"
                logger.warning(f"Label fetch {attempt}/{NIMBUSPOST_LABEL_FETCH_TRIES} failed for order {order_id}: {last_reason}")
                if attempt < NIMBUSPOST_LABEL_FETCH_TRIES:
                    await asyncio.sleep(2 * attempt)

            if shopkeeper is None and order.get("shopkeeper_id"):
                try:
                    skr = await run_query(supabase_admin.table("shopkeepers").select("*").eq("id", order["shopkeeper_id"]).single())
                    shopkeeper = skr.data
                except Exception as e:
                    logger.warning(f"Could not load shopkeeper for order {order_id}: {e}")
            shopkeeper = shopkeeper or {}

            if label_bytes:
                built = await _generate_shopkeeper_package_pdf(order, shopkeeper, label_bytes)
                out["label_ok"] = bool(built)
                if built:
                    await run_query(supabase_admin.table("orders").update({"nimbuspost_label_ok": True}).eq("id", order_id))
                    logger.info(f"Package PDF with NimbusPost label ready for order {order_id}")
                else:
                    logger.warning(f"Order {order_id}: label fetched but package PDF build failed — retry pass will try again")
            else:
                out["label_ok"] = False
                await run_query(supabase_admin.table("orders").update({"nimbuspost_label_ok": False}).eq("id", order_id))
                # Fallback slip (photo + our own details) so the shopkeeper has
                # something to download; skipped if a PDF already exists.
                cur = await run_query(supabase_admin.table("orders").select("package_pdf_status").eq("id", order_id).maybe_single())
                if ((cur.data if cur else None) or {}).get("package_pdf_status") != "ready":
                    await _generate_shopkeeper_package_pdf(order, shopkeeper, None)
                logger.warning(f"Order {order_id}: NimbusPost label unavailable ({last_reason}) — fallback PDF used, retry pass will fix")
        return out
    except Exception as e:
        logger.error(f"Post-booking steps failed for order {order_id}: {e}", exc_info=True)
        return out
    finally:
        _POSTBOOKING_IN_FLIGHT.discard(order_id)


async def create_shipment_for_order(order: dict) -> dict | None:
    """
    Books a NimbusPost shipment (create + book in one call) for one order and
    persists the outcome. Shared by auto-ship (prepaid, via
    auto_ship_if_eligible), the admin "Create Shipment" click (routers/admin.py)
    and the retry pass.

    Returns the create_shipment() result dict on success, or None on
    failure / duplicate-skip. NEVER raises — shipment failures must never block
    the order or payment flow. On failure the reason is logged AND stored in
    orders.nimbuspost_error (shipping_status 'failed', nimbuspost_attempts + 1).

    Duplicate protection is unchanged: _claim_shipment() atomically flips
    shipping_status to 'creating' only if there is no AWB and nobody else holds
    the claim; _release_shipment_claim / _record_shipment_failure release it.

    After the booking is saved, a background task schedules pickup if the
    booking did not already, downloads NimbusPost's official label PDF and
    builds the shopkeeper package PDF (page 1 photo, page 2 the label).
    """
    order_id = order.get("id")
    try:
        # Self-shipped orders never touch Nimbuspost. delivery_mode is stamped on
        # the order at creation; if the caller's dict doesn't carry it, read it.
        mode = order.get("delivery_mode") if "delivery_mode" in order else None
        if "delivery_mode" not in order:
            mres = await run_query(supabase_admin.table("orders").select("delivery_mode").eq("id", order_id).single())
            mode = (mres.data or {}).get("delivery_mode")
        if mode == MODE_SELF_SHIP:
            logger.info(f"Order {order_id} is self-shipped by the shop — no Nimbuspost shipment")
            return None

        if order.get("nimbuspost_awb"):
            logger.info(f"Order {order_id} already has a NimbusPost shipment — skipping")
            return None

        if not await _claim_shipment(order_id):
            logger.info(f"Order {order_id} shipment already created or in progress elsewhere — skipping duplicate attempt")
            return None

        # Work from the fresh row (the caller's dict may be stale) so the
        # payload carries customer_state / payment_type / fees exactly as stored.
        try:
            fresh = await run_query(supabase_admin.table("orders").select("*").eq("id", order_id).single())
            if fresh.data:
                order = fresh.data
        except Exception as e:
            logger.warning(f"Could not re-read order {order_id} before shipping, using caller's copy: {e}")

        shopkeeper_id = order.get("shopkeeper_id")
        if not shopkeeper_id:
            await _record_shipment_failure(order_id, "NO_SHOPKEEPER: order has no shopkeeper_id")
            return None

        sk_res = await run_query(supabase_admin.table("shopkeepers").select("*").eq("id", shopkeeper_id).single())
        shopkeeper = sk_res.data
        if not shopkeeper or not shopkeeper.get("address"):
            await _record_shipment_failure(order_id, "NO_SHOPKEEPER_ADDRESS: the shop has no registered pickup address")
            # No NimbusPost label possible without an address — build the
            # fallback package PDF instead, so the shopkeeper still has the
            # photo + order details ready to download whenever they need it.
            if shopkeeper:
                _fire_and_forget(
                    _generate_shopkeeper_package_pdf(order, shopkeeper, None),
                    f"package PDF for order {order_id} (no shopkeeper address)",
                )
            return None

        if not (order.get("customer_state") or "").strip():
            await _record_shipment_failure(
                order_id,
                "INVALID_INPUT: customer state is missing on this order (it was placed before the state field existed) — add it to the order and retry",
            )
            return None

        payload = {
            "id": order["id"],
            "customer_name": order.get("customer_name"),
            "customer_phone": order.get("customer_phone"),
            "customer_address": order.get("customer_address"),
            "customer_city": order.get("customer_city"),
            "customer_state": order.get("customer_state"),
            "customer_pincode": order.get("customer_pincode"),
            "product_name": order.get("product_name"),
            "payment_type": order.get("payment_type"),
            "our_price": order.get("our_price"),
            "delivery_fee": order.get("delivery_fee") or 0,
            "shopkeeper_code": order.get("shopkeeper_code"),
        }
        if order.get("customer_email"):
            payload["customer_email"] = order["customer_email"]

        try:
            result = await run_blocking(create_shipment, payload, shopkeeper)
        except Exception as e:  # defensive: contract says it never raises
            result = {"ok": False, "error_code": "EXCEPTION", "error": str(e)}

        if not result or not result.get("ok"):
            await _record_shipment_failure(order_id, _short_error(result))
            cur_pdf = await run_query(supabase_admin.table("orders").select("package_pdf_status").eq("id", order_id).maybe_single())
            if ((cur_pdf.data if cur_pdf else None) or {}).get("package_pdf_status") != "ready":
                _fire_and_forget(
                    _generate_shopkeeper_package_pdf(order, shopkeeper, None),
                    f"package PDF for order {order_id} (NimbusPost shipment failed)",
                )
            return None

        pickup_generated = bool(result.get("pickup_generated"))
        try:
            await run_query(
                supabase_admin.table("orders").update({
                    "nimbuspost_awb": result["awb"],
                    "tracking_id": result["awb"],
                    "courier_name": result.get("courier_name"),
                    "nimbuspost_shipment_id": str(result["shipment_id"]),
                    "tracking_url": result.get("tracking_url"),
                    "nimbuspost_edd": result.get("edd"),
                    "shipping_status": "created",
                    "nimbuspost_error": None,
                    "nimbuspost_pickup_ok": pickup_generated,
                    "nimbuspost_label_ok": False,
                }).eq("id", order_id)
            )
        except Exception as e:
            # The courier already booked it (and charged the wallet). Log the AWB
            # loudly; the retry pass's next create_shipment() call gets a 409
            # CONFLICT and recovers the same AWB by order_number.
            logger.error(
                f"NimbusPost BOOKED order {order_id} (AWB {result.get('awb')}) but saving it failed: {e}",
                exc_info=True,
            )
            await _record_shipment_failure(order_id, f"SAVE_FAILED: booked AWB {result.get('awb')} but DB write failed")
            return None

        logger.info(f"NimbusPost shipment created for order {order_id}: AWB {result['awb']}")

        # Everything below is best-effort background work. The order's status is
        # NOT moved to 'shipped' here any more: it follows the courier (pickup
        # scan -> mark_order_shipped, delivery -> mark_order_delivered).
        booked = dict(order)
        booked.update({
            "nimbuspost_awb": result["awb"],
            "nimbuspost_shipment_id": str(result["shipment_id"]),
            "courier_name": result.get("courier_name"),
        })
        _fire_and_forget(
            _run_post_booking_steps(booked, shopkeeper, do_pickup=not pickup_generated, do_label=True),
            f"post-booking steps for order {order_id}",
        )
        return result
    except Exception as e:
        logger.error(f"create_shipment_for_order failed for order {order_id}: {e}", exc_info=True)
        await _record_shipment_failure(order_id, f"EXCEPTION: {e}")
        return None


async def auto_ship_if_eligible(order_id: str) -> dict | None:
    """
    Auto-ship trigger for PREPAID orders (called from the Cashfree webhook once
    payment is recorded). Creates a shipment only if ALL are true: not
    self-ship, no AWB yet, payment_type is not 'cod', payment is verified,
    the order is not cancelled/refunded, NimbusPost is configured and the
    nimbuspost_auto_mode setting is 'true'. Otherwise logs ONE line naming the
    check that failed. COD orders are never auto-created — the admin's "Create
    Shipment" click does those. Never raises.
    """
    try:
        res = await run_query(supabase_admin.table("orders").select("*").eq("id", order_id).maybe_single())
        order = res.data if res else None
        if not order:
            logger.info(f"auto-ship skipped for {order_id}: order not found")
            return None
        if order_is_self_ship(order):
            logger.info(f"auto-ship skipped for {order_id}: self-ship order")
            return None
        if order.get("nimbuspost_awb"):
            logger.info(f"auto-ship skipped for {order_id}: already has an AWB")
            return None
        if order.get("payment_type") == "cod":
            logger.info(f"auto-ship skipped for {order_id}: COD orders are shipped by the admin click only")
            return None
        if order.get("payment_status") != "verified":
            logger.info(f"auto-ship skipped for {order_id}: payment not verified (payment_status={order.get('payment_status')})")
            return None
        if order.get("status") in ("cancelled", "refunded"):
            logger.info(f"auto-ship skipped for {order_id}: order is {order.get('status')}")
            return None
        if not nimbuspost_is_configured():
            logger.info(f"auto-ship skipped for {order_id}: NimbusPost API credentials not configured")
            return None
        if not await _is_auto_ship_enabled():
            logger.info(f"auto-ship skipped for {order_id}: nimbuspost_auto_mode is off")
            return None
        return await create_shipment_for_order(order)
    except Exception as e:
        logger.error(f"auto_ship_if_eligible failed for order {order_id}: {e}", exc_info=True)
        return None


@router.post("/create")
@limiter.limit("5/minute")
async def create_order(order: OrderRequest, request: Request, customer=Depends(require_customer)):
    client_ip = request.headers.get("CF-Connecting-IP") or request.client.host

    # Verify captcha — hard block, never create an order without it.
    # Missing/empty token and a failed Turnstile check are surfaced with
    # distinct messages so the frontend can tell the customer what to do.
    if not order.captcha_token:
        raise HTTPException(status_code=400, detail="Human verification required. Please refresh and try again.")
    if not verify_turnstile(order.captcha_token, client_ip):
        raise HTTPException(status_code=400, detail="Human verification failed. Please try again.")

    # Address Line 1 is required; Address Line 2 is optional. Combine them
    # into the single customer_address field the rest of the order flow
    # already expects. Re-derived here rather than trusting the frontend's
    # combined value, since frontend validation can be bypassed.
    address_line1 = order.address_line1.strip()
    address_line2 = order.address_line2.strip()
    if not address_line1:
        raise HTTPException(status_code=400, detail="Address Line 1 is required")
    order.address_line1 = address_line1
    order.address_line2 = address_line2
    order.customer_address = f"{address_line1}, {address_line2}".strip(", ")

    # Phone number validation (frontend validation can be bypassed)
    phone = order.customer_phone.strip().replace(" ", "").replace("-", "")
    if not re.match(r'^\d{10}$', phone):
        raise HTTPException(
            status_code=400,
            detail="Invalid phone number. Must be 10 digits."
        )
    order.customer_phone = phone  # use cleaned version

    # Pincode validation (frontend validation can be bypassed)
    if not re.match(r'^[1-9][0-9]{5}$', order.customer_pincode):
        raise HTTPException(
            status_code=400,
            detail="Invalid pincode. Must be a valid 6-digit Indian pincode."
        )

    # State / union territory (NimbusPost requires it; frontend validation can
    # be bypassed). Stored in its canonical spelling.
    state = normalize_indian_state(order.customer_state)
    if not state:
        raise HTTPException(
            status_code=400,
            detail="Please select your state / union territory." if not (order.customer_state or "").strip()
                   else "Invalid state. Please choose your state from the list.",
        )
    order.customer_state = state

    # Total units across every cart line — this is what the item-count
    # delivery surcharge scales on, and also a sane cap so one checkout
    # can't blow up into hundreds of order rows.
    total_item_count = sum(line.qty for line in order.items)
    if total_item_count > 30:
        raise HTTPException(
            status_code=400,
            detail="Too many items for a single order. Please split into more than one order."
        )

    # Delivery fee is frozen at order-creation time (from the admin's base
    # setting) so later changes to the setting never alter an existing
    # order's total. Two things are layered on top of the base fee, both
    # computed server-side — never trusted from the client:
    #   - the item-count surcharge (more items -> more courier weight)
    #   - the flat COD surcharge, from order.payment_method (validated by
    #     pydantic above)

    # ── Subscription plans (microsite shops) ─────────────────────────────
    # Resolve every cart product's shop plan BEFORE creating anything, so a
    # showcase item is rejected without touching stock. This fails CLOSED: if
    # the plan can't be determined, no order is created.
    #   showcase  -> rejected here (details-only shop)
    #   self_ship -> the shop ships it: charged the shop's OWN delivery fee
    #                (default Rs 50), no COD surcharge, no Nimbuspost;
    #                stamped on the row as delivery_mode
    #   full / no plan (legacy) -> exactly as before
    try:
        item_pids = [str(uuid.UUID(str(i.product_id))) for i in order.items]
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=404, detail="One of the products in your cart could not be found.")
    try:
        plan_by_pid = await plans_for_products(item_pids)
    except Exception as e:
        logger.error(f"Plan lookup failed during create_order: {e}", exc_info=True)
        raise HTTPException(status_code=503, detail="We couldn't verify your cart right now. Please try again in a moment.")

    blocked_names = []
    for pid, line in zip(item_pids, order.items):
        info = plan_by_pid.get(pid)
        if info and not can_order(info["plan"]):
            if info["name"] not in blocked_names:
                blocked_names.append(info["name"])
    if blocked_names:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{', '.join(blocked_names)} can't be ordered online — this shop's products "
                "can only be bought by visiting the shop. Please remove "
                f"{'it' if len(blocked_names) == 1 else 'them'} from your cart and try again."
            ),
        )

    # ── Payment mode (prepaid-only shops) ────────────────────────────────
    # Payment is chosen once per checkout, so ONE prepaid-only item anywhere in
    # the cart makes COD unavailable for the whole checkout (no order splitting).
    # Checked here — after the showcase rejection, before ANY row is inserted or
    # ANY stock is touched. Only COD needs the lookup; online payment is never
    # affected. Fails CLOSED: if the payment mode of any item can't be
    # determined, no COD order is created.
    if order.payment_method == "cod":
        if any(pid not in plan_by_pid for pid in item_pids):
            # A product we can't resolve has no known shop, so its payment mode
            # can't be known either. (It would be rejected below anyway.)
            raise HTTPException(status_code=404, detail="One of the products in your cart could not be found.")
        try:
            payment_by_pid = await payment_modes_for_info(plan_by_pid)
        except Exception as e:
            logger.error(f"Payment mode lookup failed during create_order: {e}", exc_info=True)
            raise HTTPException(
                status_code=503,
                detail="We couldn't verify the payment options for your cart right now. Please try again in a moment, or choose online payment.",
            )
        prepaid_names = []
        for pid in item_pids:
            if payment_by_pid.get(pid) == PAYMENT_PREPAID_ONLY:
                name = plan_by_pid[pid]["name"]
                if name not in prepaid_names:
                    prepaid_names.append(name)
        if prepaid_names:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Cash on delivery isn't available for {', '.join(prepaid_names)} — "
                    "this shop accepts online payment only. Please choose Pay Online to place your order."
                ),
            )

    mode_by_pid = {
        pid: delivery_mode_for_plan(plan_by_pid[pid]["plan"]) if pid in plan_by_pid else MODE_LEGACY
        for pid in item_pids
    }
    # Only units from full / legacy shops are delivered by Clovical, so only
    # they carry Clovical's delivery fee (base + item surcharge + COD). Self-ship
    # items are charged their shop's own fee separately, below.
    chargeable_units = sum(
        line.qty for pid, line in zip(item_pids, order.items) if mode_by_pid[pid] != MODE_SELF_SHIP
    )
    if chargeable_units > 0:
        base_delivery_fee = await get_delivery_fee()
        item_surcharge = calc_item_count_surcharge(chargeable_units)
        cod_extra = COD_SURCHARGE if order.payment_method == "cod" else 0.0
        clovical_delivery_fee = base_delivery_fee + item_surcharge + cod_extra
    else:
        clovical_delivery_fee = 0.0

    # Self-ship shops set their OWN delivery fee (default Rs 50). It is charged
    # once per shop in the cart, independent of Clovical's fee above (no item
    # surcharge, no COD surcharge: the shop collects its own cash). Read fresh
    # from the DB so the frozen amount is never stale, and fail CLOSED so a
    # broken lookup can't silently under- or over-charge.
    self_ship_fee_by_shop: dict = {}
    self_ship_shop_by_pid: dict = {}
    for pid in item_pids:
        if mode_by_pid[pid] == MODE_SELF_SHIP:
            sk = _norm_id((plan_by_pid.get(pid) or {}).get("shopkeeper_id"))
            if sk is not None:
                self_ship_shop_by_pid[pid] = sk
    if self_ship_shop_by_pid:
        try:
            fee_map = await get_self_ship_fee_map(fresh=True)
        except Exception as e:
            logger.error(f"Self-ship fee lookup failed during create_order: {e}", exc_info=True)
            raise HTTPException(status_code=503, detail="We couldn't work out the delivery fee for your cart right now. Please try again in a moment.")
        for sk in set(self_ship_shop_by_pid.values()):
            self_ship_fee_by_shop[sk] = fee_map.get(sk, DEFAULT_SELF_SHIP_FEE)

    total_delivery_fee = clovical_delivery_fee + sum(self_ship_fee_by_shop.values())

    # checkout_group_id ties every order row created from this one checkout
    # together — one per distinct product/size/colour/qty-unit in the cart.
    # Used by "my orders", the admin panel, and payments.py (which sums
    # our_price + delivery_fee across the whole group for Cashfree).
    checkout_group_id = str(uuid.uuid4())

    # payment_type/payment_status branch on the now-required payment_method.
    # "upi" (the old WhatsApp-screenshot flow) is no longer a valid value
    # here at all — OrderRequest.payment_method only accepts "cod"/"cashfree".
    if order.payment_method == "cod":
        payment_type = "cod"
        payment_status = "pending"        # unchanged from today's COD behaviour
    else:
        payment_type = "cashfree"
        payment_status = "awaiting_payment"

    # ── Create one order row per unit, across every cart line ───────────
    # Each cart line (product/size/colour/qty) is validated and inserted
    # independently, in the order the customer had them in their cart. If
    # ANY line fails — out of stock, a stock race, a DB error — everything
    # already committed for THIS checkout is rolled back (rows deleted,
    # stock restored) before the error reaches the customer, so a failed
    # checkout never leaves a partial order behind.
    created_lines: list[dict] = []   # for rollback + notifications
    main_image_url_for_response = None
    delivery_fee_remaining = clovical_delivery_fee  # assigned to the first row that Clovical delivers
    self_ship_fee_remaining = dict(self_ship_fee_by_shop)  # each shop's fee goes on that shop's first row

    async def _rollback_created_lines():
        for line in reversed(created_lines):
            try:
                await run_query(
                    supabase_admin.table("orders").delete().in_("id", line["order_ids"])
                )
            except Exception as e:
                logger.error(f"Rollback delete failed for order_ids={line['order_ids']}: {e}", exc_info=True)
            for _ in range(line["qty"]):
                await _restore_order_stock({
                    "id": line["order_ids"][0],
                    "product_id": line["product_id"],
                    "size": line["size"],
                    "color": line["color"],
                })

    try:
        for cart_item in order.items:
            # Fetch fresh every iteration (never reused across lines) so a
            # duplicate product/size/colour line in the same request checks
            # stock against the value THIS loop already decremented, not a
            # stale snapshot from before that decrement.
            try:
                prod_res = await run_query(
                    supabase_admin.table("products").select("*").eq("id", cart_item.product_id).single()
                )
            except Exception as e:
                logger.error(f"Order save failed - product fetch for {cart_item.product_id}: {e}", exc_info=True)
                await _rollback_created_lines()
                raise HTTPException(status_code=404, detail="One of the products in your cart could not be found.")

            prod = prod_res.data
            if not prod or prod["stock"] < cart_item.qty:
                await _rollback_created_lines()
                raise HTTPException(
                    status_code=400,
                    detail=f"'{prod['name'] if prod else cart_item.product_id}' doesn't have enough stock for the quantity in your cart."
                )

            size_stock_map = prod.get("size_stock") or {}
            color_stock_map = prod.get("color_stock") or {}
            variant_mode = uses_variant_stock(prod)
            variant_map = prod.get("variant_stock") or {}
            if variant_mode:
                # Colour-first product: stock is checked for this exact colour + size.
                have = variant_count(variant_map, cart_item.color, cart_item.size)
                if have is None:
                    await _rollback_created_lines()
                    raise HTTPException(status_code=400, detail=f"'{prod['name']}' isn't available in {cart_item.color} / size {cart_item.size}.")
                if have < cart_item.qty:
                    await _rollback_created_lines()
                    raise HTTPException(status_code=400, detail=f"{cart_item.color} / size {cart_item.size} doesn't have enough stock for {prod['name']}")
            else:
                if cart_item.size in size_stock_map and size_stock_map[cart_item.size] is not None \
                        and size_stock_map[cart_item.size] < cart_item.qty:
                    await _rollback_created_lines()
                    raise HTTPException(status_code=400, detail=f"Size '{cart_item.size}' doesn't have enough stock for {prod['name']}")
                if cart_item.color in color_stock_map and color_stock_map[cart_item.color] is not None \
                        and color_stock_map[cart_item.color] < cart_item.qty:
                    await _rollback_created_lines()
                    raise HTTPException(status_code=400, detail=f"Colour '{cart_item.color}' doesn't have enough stock for {prod['name']}")

            # Main product photo, denormalized onto the order so it stays
            # correct even if the product is later edited or removed.
            main_image_url = None
            if prod.get("images"):
                main_image_url = prod["images"][0]
            elif prod.get("image"):
                main_image_url = prod["image"]
            if main_image_url_for_response is None:
                main_image_url_for_response = main_image_url

            # Clovical's delivery fee lands entirely on the first order row
            # Clovical delivers; each self-ship shop's own fee lands on that
            # shop's first row — every other row gets 0. This keeps "sum(delivery_fee) across the group" the
            # correct total (used by payments.py for Cashfree, and by the
            # admin panel) without splitting one indivisible shipping fee
            # awkwardly across several product rows.
            row_mode = mode_by_pid.get(str(uuid.UUID(str(cart_item.product_id))), MODE_LEGACY)
            row_template = {
                "delivery_mode": row_mode,
                "customer_name": order.customer_name,
                "customer_phone": order.customer_phone,
                "customer_address": order.customer_address,
                "customer_city": order.customer_city,
                "customer_state": order.customer_state,
                "customer_pincode": order.customer_pincode,
                "product_id": cart_item.product_id,
                "product_name": prod["name"],
                "product_image": main_image_url,
                "size": cart_item.size,
                "color": cart_item.color,
                "our_price": prod["our_price"],
                "shopkeeper_price": prod["shopkeeper_price"],
                "shopkeeper_id": prod["shopkeeper_id"],
                "shopkeeper_code": prod["shopkeeper_code"],
                "payment_type": payment_type,
                "payment_status": payment_status,
                # Never trust a user_id supplied by the frontend — always
                # the logged-in customer's own id from their session.
                "user_id": customer["sub"],
                "checkout_group_id": checkout_group_id,
                "agent_state": {},
            }

            rows_for_this_line = []
            for _ in range(cart_item.qty):
                row = dict(row_template)
                if row_mode == MODE_SELF_SHIP:
                    # the shop delivers: it carries ITS OWN fee, once per shop
                    shop_sk = self_ship_shop_by_pid.get(str(uuid.UUID(str(cart_item.product_id))))
                    row["delivery_fee"] = self_ship_fee_remaining.pop(shop_sk, 0.0) if shop_sk is not None else 0.0
                else:
                    row["delivery_fee"] = delivery_fee_remaining
                    delivery_fee_remaining = 0.0
                rows_for_this_line.append(row)

            try:
                res = await run_query(supabase_admin.table("orders").insert(rows_for_this_line))
                inserted = res.data
            except Exception as e:
                logger.error(f"Order save failed for product {cart_item.product_id}: {e}", exc_info=True)
                await _rollback_created_lines()
                raise HTTPException(status_code=500, detail="Failed to create order")

            order_ids = [row["id"] for row in inserted]

            # Decrement stock atomically — only succeeds if stock hasn't
            # changed since we read it above. If it has (a concurrent order
            # beat us to it), roll back everything from this checkout.
            if variant_mode:
                updated_variant_map = apply_variant_delta(variant_map, cart_item.color, cart_item.size, -cart_item.qty)
                stock_update = {
                    "stock": derive_total_from_variants(updated_variant_map),
                    "variant_stock": updated_variant_map,
                }
            else:
                stock_update = {"stock": prod["stock"] - cart_item.qty}
                if cart_item.size in size_stock_map and size_stock_map[cart_item.size] is not None:
                    updated_size_map = dict(size_stock_map)
                    updated_size_map[cart_item.size] = max(0, updated_size_map[cart_item.size] - cart_item.qty)
                    stock_update["size_stock"] = updated_size_map
                if cart_item.color in color_stock_map and color_stock_map[cart_item.color] is not None:
                    updated_color_map = dict(color_stock_map)
                    updated_color_map[cart_item.color] = max(0, updated_color_map[cart_item.color] - cart_item.qty)
                    stock_update["color_stock"] = updated_color_map

            stock_result = await run_query(
                supabase_admin.table("products")
                .update(stock_update)
                .eq("id", cart_item.product_id)
                .eq("stock", prod["stock"])
            )

            if not stock_result.data:
                await run_query(supabase_admin.table("orders").delete().in_("id", order_ids))
                logger.warning(f"Stock race condition detected for {cart_item.product_id} — rolling back whole checkout")
                await _rollback_created_lines()
                raise HTTPException(
                    status_code=409,
                    detail=f"'{prod['name']}' just went out of stock. Please review your cart and try again."
                )

            mem_clear_pattern("product:")
            await cache_clear_pattern("products:*")

            _fire_and_forget(
                check_out_of_stock(cart_item.product_id, prod["name"], prod, stock_update),
                f"out-of-stock check for {cart_item.product_id}",
            )

            created_lines.append({
                "order_ids": order_ids,
                "product_id": cart_item.product_id,
                "product_name": prod["name"],
                "size": cart_item.size,
                "color": cart_item.color,
                "qty": cart_item.qty,
                "our_price": prod["our_price"],
                "shopkeeper_id": prod.get("shopkeeper_id"),
            })
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Order save failed unexpectedly: {e}", exc_info=True)
        await _rollback_created_lines()
        raise HTTPException(status_code=500, detail="Failed to create order")

    all_order_ids = [oid for line in created_lines for oid in line["order_ids"]]
    first_order_id = all_order_ids[0]

    await cache_delete("orders:recent")
    await cache_delete("admin:dashboard")
    await cache_delete("analytics:overview")

    logger.info(
        f"Order group created: {checkout_group_id} ({len(all_order_ids)} rows), "
        f"customer: {order.customer_phone}, payment_method: {order.payment_method}"
    )

    # ── Notifications ─────────────────────────────────────────────────
    # Admin + customer notifications are ONE aggregated message per
    # checkout (not per row) so a 4-item cart doesn't spam either of them
    # with 4 separate pings. Shopkeeper notifications stay per-line, since
    # each is genuinely "your specific product was ordered" — grouped by
    # shopkeeper so a shop with two different items in the same cart still
    # only gets one notification.
    item_summary = ", ".join(f"{line['product_name']} ({line['size']}/{line['color']}) x{line['qty']}" for line in created_lines)
    order_total_value = sum(line["our_price"] * line["qty"] for line in created_lines) + total_delivery_fee

    _fire_and_forget(
        notify_admins(
            "new_order",
            f"New order — {len(created_lines)} item{'s' if len(created_lines) != 1 else ''}",
            f"{order.customer_name} ordered {item_summary}. Total ₹{order_total_value:.2f}.",
            link="/admin/orders",
            order_id=first_order_id,
        ),
        f"admin new_order notification for group {checkout_group_id}",
    )

    shopkeepers_notified = set()
    for line in created_lines:
        sk_id = line["shopkeeper_id"]
        if not sk_id or sk_id in shopkeepers_notified:
            continue
        shopkeepers_notified.add(sk_id)
        _fire_and_forget(
            notify_shopkeeper(
                sk_id,
                "product_ordered",
                "Your product was ordered! 🎉",
                f"{line['product_name']} ({line['size']} / {line['color']}) was just ordered.",
                link="/shopkeeper/orders",
                order_id=line["order_ids"][0],
                product_id=line["product_id"],
            ),
            f"shopkeeper product_ordered notification for {line['order_ids'][0]}",
        )

    _fire_and_forget(
        notify_customer(
            customer["sub"],
            "order_created",
            "Order placed ✅",
            f"Your order for {item_summary} has been placed.",
            link="/my-orders",
            order_id=first_order_id,
        ),
        f"customer order_created notification for group {checkout_group_id}",
    )
    _fire_and_forget(
        send_order_sms(
            order.customer_phone, "order_created",
            {"var1": order.customer_name, "var2": created_lines[0]["product_name"], "var3": first_order_id[:8]},
        ),
        f"order_created SMS for group {checkout_group_id}",
    )

    # No WhatsApp redirect for either payment method any more — the
    # customer's order is placed and confirmed entirely through this API
    # response (COD) or the Cashfree Checkout flow (below). WhatsApp has
    # since been removed from the app entirely — the shopkeeper's package
    # PDF is generated and stored for download from the admin/shopkeeper
    # panel instead (see _generate_shopkeeper_package_pdf).
    if order.payment_method == "cod":
        return {
            "success": True,
            "order_id": first_order_id,
            "order_ids": all_order_ids,
            "checkout_group_id": checkout_group_id,
            "payment_method": "cod",
            "product_image": main_image_url_for_response,
        }

    # ── Cashfree: hand off to the existing payments router ──────────────
    # This endpoint does no Cashfree API calls, no payment_records writes,
    # and no order-status transitions of its own beyond what was already
    # written above (payment_status="awaiting_payment"). It only calls the
    # already-built, already-tested create_payment_session() from
    # routers/payments.py, which sums our_price + delivery_fee across every
    # row sharing this checkout_group_id — already correct for a multi-row
    # group with no changes needed there.
    session_result = await create_payment_session(
        CreateSessionRequest(checkout_group_id=checkout_group_id),
        request,
        customer,
    )

    return {
        "success": True,
        "order_id": first_order_id,
        "order_ids": all_order_ids,
        "payment_method": "cashfree",
        "checkout_group_id": checkout_group_id,
        "payment_session_id": session_result["payment_session_id"],
        "cashfree_order_id": session_result["cashfree_order_id"],
        "amount": session_result["amount"],
        "cashfree_env": session_result["cashfree_env"],
        "product_image": main_image_url_for_response,
    }


# ─── CUSTOMER ENDPOINTS ────────────────────────────────────────────────────

class ReviewRequest(BaseModel):
    rating: int = Field(..., ge=1, le=5)
    review_text: str = Field("", max_length=2000)


# Statuses past which an order can no longer be cancelled by the customer.
NON_CANCELLABLE_STATUSES = {"shipped", "delivered", "cancelled", "refunded"}

# Courier fields a customer must not see on a self-shipped order: no courier is
# involved, so there is nothing to track through one.
_COURIER_FIELDS = ("courier_name", "tracking_id", "shipping_status", "nimbuspost_awb")


def _customer_view(order: dict) -> dict:
    """Customer-facing shape of an order row. delivery_mode is internal; for a
    self-shipped order the courier tracking fields are blanked and `self_ship`
    tells the page not to show any tracking UI."""
    out = {k: v for k, v in order.items() if k != "delivery_mode"}
    if order_is_self_ship(order):
        for f in _COURIER_FIELDS:
            if f in out:
                out[f] = None
        out["self_ship"] = True
    else:
        out["self_ship"] = False
    return out


def _shop_may_see_customer(order: dict) -> bool:
    """The ONE place that decides whether a shopkeeper sees a customer's name,
    phone and address. Only on that shop's own self-shipped orders (the caller
    has already filtered to the shop's own rows), and not for orders that are
    cancelled/refunded or an online payment that never completed."""
    if not order_is_self_ship(order):
        return False
    if order.get("status") in ("cancelled", "refunded"):
        return False
    if order.get("payment_type") == "cashfree" and order.get("payment_status") != "verified":
        return False
    return True


@router.get("/mine")
async def my_orders(checkout_group_id: str | None = None, customer=Depends(require_customer)):
    """
    Read-only order lookup for the logged-in customer. Originally built
    narrow (for the post-Cashfree confirmation page's order summary), now
    also backs the full "My Orders" history page — same query, same
    ownership scoping, just more fields (shipment/tracking status) and a
    higher limit. Always scoped to the requesting customer's own user_id;
    checkout_group_id further narrows to a single checkout when provided
    (used by the confirmation page — the history page omits it to get
    everything).

    Shipment status here is whatever NimbusPost last told us at shipment-
    creation time (courier_name/tracking_id/shipping_status/nimbuspost_awb),
    not a live courier lookup — live tracking is a separate, admin-only call
    (see /admin/orders/{id}/track in routers/admin.py) that would need its
    own customer-safe wrapper to expose here; out of scope for now.

    NOTE: registered before GET /{order_id} below — both are single-segment
    GET routes under this router, and FastAPI matches in registration order,
    so /mine must come first or it would itself get swallowed by /{order_id}
    (order_id="mine").
    """
    try:
        query = (
            supabase_admin.table("orders")
            .select("id,product_name,product_image,size,color,our_price,delivery_fee,"
                    "payment_type,payment_status,status,checkout_group_id,created_at,"
                    "courier_name,tracking_id,shipping_status,nimbuspost_awb,delivery_mode")
            .eq("user_id", customer["sub"])
        )
        if checkout_group_id:
            query = query.eq("checkout_group_id", checkout_group_id)
        res = await run_query(query.order("created_at", desc=True).limit(200))
    except Exception as e:
        logger.error(f"Failed to fetch orders for customer {customer['sub']}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch orders")

    out = []
    for o in (res.data or []):
        v = _customer_view(o)
        v["cancellable"] = o.get("status") not in NON_CANCELLABLE_STATUSES
        out.append(v)
    return {"orders": out}


@router.get("/{order_id}")
async def my_order_detail(order_id: str, customer=Depends(require_customer)):
    """
    Full single-order detail for the "My Orders" click-through view.
    Ownership scoped to the logged-in customer via .eq(user_id) — never
    returns another customer's order, 404s instead of leaking existence.
    """
    try:
        res = await run_query(
            supabase_admin.table("orders").select(
                "id,product_id,product_name,product_image,size,color,our_price,delivery_fee,"
                "payment_type,payment_status,status,refund_status,checkout_group_id,created_at,"
                "customer_name,customer_phone,customer_address,customer_city,customer_pincode,"
                "courier_name,tracking_id,shipping_status,nimbuspost_awb,delivery_mode"
            )
            .eq("id", order_id).eq("user_id", customer["sub"]).single()
        )
        order = res.data
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        order = _customer_view(order)

        # Whether "Write a Review" should be offered, and whether this order
        # already has one — checked here so the page doesn't need a second
        # round trip just to know whether to show the form or the existing review.
        review_res = await run_query(
            supabase_admin.table("reviews").select("id,rating,review_text,created_at")
            .eq("order_id", order_id).maybe_single()
        )
        order["review"] = review_res.data if review_res and review_res.data else None
        order["cancellable"] = order.get("status") not in NON_CANCELLABLE_STATUSES

        return order
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to fetch order detail {order_id} for customer {customer['sub']}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch order")


@router.post("/{order_id}/cancel")
@limiter.limit("10/minute")
async def cancel_order(order_id: str, request: Request, customer=Depends(require_customer)):
    """
    Customer-initiated cancellation. Only allowed before the order has
    shipped (NON_CANCELLABLE_STATUSES), and never once the courier has the
    parcel (nimbuspost_status in SHIPPED_STATUSES, which can run slightly
    ahead of orders.status while the webhook/poller catches up).

    Order of work (fails CLOSED on the courier step):
      1. NimbusPost shipment is cancelled first, if one exists. If NimbusPost
         refuses (e.g. already picked up) or is unreachable, the order is NOT
         cancelled and the customer is told, so we never end up with a
         cancelled order whose parcel is still going out.
      2. Order row -> cancelled, with a status guard so a concurrent
         "shipped" update can't be overwritten.
      3. Stock restore, then admin + shopkeeper notifications.

    No automatic refund logic here: if a Cashfree payment was already
    captured the order is flagged refund_status="pending" for manual review.
    """
    try:
        current = await run_query(
            supabase_admin.table("orders").select("*")
            .eq("id", order_id).eq("user_id", customer["sub"]).maybe_single()
        )
        order = current.data if current else None
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        if order.get("status") in NON_CANCELLABLE_STATUSES:
            raise HTTPException(status_code=400, detail=f"This order can no longer be cancelled (status: {order.get('status')}).")

        np_status = (order.get("nimbuspost_status") or "").lower()
        if np_status in SHIPPED_STATUSES:
            raise HTTPException(status_code=400, detail="This order has already been picked up by the courier and can no longer be cancelled.")

        # ── 1. Cancel the courier shipment (full / legacy orders only) ──
        shipment_cancelled = False
        if not order_is_self_ship(order):
            awb = order.get("nimbuspost_awb")
            if not awb and order.get("shipping_status") == "creating":
                raise HTTPException(status_code=409, detail="Your order is being prepared for shipping right now. Please try again in a minute.")
            if awb and order.get("shipping_status") != "cancelled" and np_status != "cancelled":
                if not nimbuspost_is_configured():
                    raise HTTPException(status_code=503, detail="We couldn't cancel the shipment right now. Please try again shortly.")
                result = await run_blocking(cancel_shipment, str(awb), "Cancelled by customer")
                if not result.get("ok"):
                    logger.warning(
                        f"Customer cancel of order {order_id} blocked: NimbusPost refused AWB {awb} "
                        f"({result.get('error_code')}: {result.get('error')})"
                    )
                    raise HTTPException(
                        status_code=409,
                        detail="We couldn't cancel the shipment. If the courier has already picked it up, the order can't be cancelled; otherwise please try again in a few minutes.",
                    )
                shipment_cancelled = True

        # ── 2. Mark the order cancelled (guarded) ──
        updates = {"status": "cancelled"}
        if shipment_cancelled:
            updates["shipping_status"] = "cancelled"
        payment_captured = order.get("payment_type") == "cashfree" and order.get("payment_status") == "verified"
        if payment_captured:
            updates["refund_status"] = "pending"

        upd = await run_query(
            supabase_admin.table("orders").update(updates)
            .eq("id", order_id).not_.in_("status", list(NON_CANCELLABLE_STATUSES))
        )
        if not upd.data:
            raise HTTPException(status_code=409, detail="This order was just updated and can no longer be cancelled.")

        # ── 3. Restore stock (guarded by stock_restored, never double-credits) ──
        if not order.get("stock_restored") and await _restore_order_stock(order):
            await run_query(supabase_admin.table("orders").update({"stock_restored": True}).eq("id", order_id))

        logger.info(
            f"Order {order_id} cancelled by customer {customer['sub']} "
            f"(refund_pending={payment_captured}, shipment_cancelled={shipment_cancelled})"
        )

        await cache_delete("admin:dashboard")
        await cache_delete("analytics:overview")
        await cache_delete("orders:recent")
        sk_id = order.get("shopkeeper_id")
        if sk_id:
            from routers.shopkeeper_payouts import clear_shopkeeper_payout_cache  # lazy: avoids import cycles
            await clear_shopkeeper_payout_cache(sk_id)

        _fire_and_forget(
            notify_admins(
                "order_cancelled",
                "Order cancelled by customer",
                f"{order.get('customer_name')} cancelled their order for {order.get('product_name')}."
                + (" Courier shipment was cancelled automatically." if shipment_cancelled else "")
                + (" Payment was already captured — refund needs review." if payment_captured else ""),
                link="/admin/orders",
                order_id=order_id,
                product_id=order.get("product_id"),
            ),
            f"admin order_cancelled notification for {order_id}",
        )
        # No customer name/phone/address here: the shop only gets the item.
        if sk_id:
            _fire_and_forget(
                notify_shopkeeper(
                    sk_id,
                    "order_cancelled",
                    "Order cancelled by customer",
                    f"The order for {order.get('product_name')} ({order.get('size')} / {order.get('color')}) was cancelled. Please do not ship it.",
                    link="/shopkeeper/orders",
                    order_id=order_id,
                    product_id=order.get("product_id"),
                ),
                f"shopkeeper order_cancelled notification for {order_id}",
            )

        return {"success": True, "status": "cancelled", "refund_status": updates.get("refund_status", order.get("refund_status"))}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to cancel order {order_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to cancel order")


@router.post("/{order_id}/review")
@limiter.limit("10/minute")
async def submit_review(order_id: str, review: ReviewRequest, request: Request, customer=Depends(require_customer)):
    """
    Minimal review: rating + text, tied to the order (and denormalized
    product_id so the product page can query without joining orders).
    Only allowed once the order is delivered. One review per order,
    enforced by the DB's unique(order_id) constraint — a second attempt
    is rejected with a clear message rather than a raw DB error.
    """
    try:
        current = await run_query(
            supabase_admin.table("orders").select("id,status,product_id,customer_name")
            .eq("id", order_id).eq("user_id", customer["sub"]).single()
        )
        order = current.data
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        if order.get("status") != "delivered":
            raise HTTPException(status_code=400, detail="You can review this order once it has been delivered.")

        existing = await run_query(supabase_admin.table("reviews").select("id").eq("order_id", order_id).maybe_single())
        if existing and existing.data:
            raise HTTPException(status_code=400, detail="You've already reviewed this order.")

        row = {
            "order_id": order_id,
            "product_id": order.get("product_id"),
            "customer_phone": customer.get("phone") or "",
            "customer_name": order.get("customer_name"),
            "rating": review.rating,
            "review_text": review.review_text.strip(),
        }
        res = await run_query(supabase_admin.table("reviews").insert(row))
        await cache_clear_pattern("products:*")
        mem_clear_pattern("product:")
        await cache_delete(f"product:{order.get('product_id')}:reviews")
        logger.info(f"Review submitted for order {order_id} by customer {customer['sub']}")
        return res.data[0] if res.data else {"success": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to submit review for order {order_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to submit review")


# ─── ADMIN ENDPOINTS ──────────────────────────────────────────────────────

@router.get("/admin/all")
async def admin_list_orders(
    status: str | None = None,
    admin=Depends(require_admin)
):
    try:
        q = supabase_admin.table("orders").select("*").order("created_at", desc=True)
        if status:
            q = q.eq("status", status)
        res = await run_query(q)
        orders = res.data or []

        # Denormalize shop_name/city from the shopkeepers table for the
        # admin table's "Shop" column. orders.shopkeeper_id has no FK
        # relationship defined in the schema, so this is a manual bulk
        # lookup + merge rather than a PostgREST embed — one extra query
        # for the whole page, not one per order.
        shopkeeper_ids = {o["shopkeeper_id"] for o in orders if o.get("shopkeeper_id")}
        shop_by_id = {}
        if shopkeeper_ids:
            sk_res = await run_query(
                supabase_admin.table("shopkeepers").select("id,shop_name,city").in_("id", list(shopkeeper_ids))
            )
            shop_by_id = {s["id"]: s for s in (sk_res.data or [])}

        for o in orders:
            shop = shop_by_id.get(o.get("shopkeeper_id"))
            o["shop_name"] = shop.get("shop_name") if shop else None
            o["shop_city"] = shop.get("city") if shop else None
            # packing_status already comes back from select("*") once the
            # column exists — defaulted here only for rows created before
            # the migration ran.
            o.setdefault("packing_status", "unpacked")
            # Drives the "Self-shipped" tag and hides the pickup / label prompts.
            o["self_ship"] = order_is_self_ship(o)

        return orders
    except Exception as e:
        logger.error(f"Admin: list orders failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch orders")


@router.get("/admin/{order_id}/package-pdf")
async def admin_package_pdf(order_id: str, admin=Depends(require_admin)):
    """
    Admin-side equivalent of GET /shopkeeper/{order_id}/package-pdf below —
    same stored PDF, no shopkeeper_id ownership filter since admins can see
    every order.
    """
    try:
        res = await run_query(
            supabase_admin.table("orders")
            .select("id,package_pdf_status,package_pdf_base64,package_pdf_filename")
            .eq("id", order_id).single()
        )
        order = res.data
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        if order.get("package_pdf_status") != "ready" or not order.get("package_pdf_base64"):
            raise HTTPException(status_code=404, detail="Package PDF is not ready for this order yet")

        return {
            "filename": order.get("package_pdf_filename") or f"order_{order_id[:8]}.pdf",
            "content_base64": order["package_pdf_base64"],
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Admin package PDF fetch failed for order {order_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch order data")


# Courier labels are single-page A6-ish PDFs — a few hundred KB at most.
# 5MB is the same ceiling used for product image uploads, and is far more
# headroom than a real label ever needs.
MAX_LABEL_PDF_SIZE = 5 * 1024 * 1024


@router.post("/admin/{order_id}/attach-label")
async def admin_attach_label(
    order_id: str,
    label: UploadFile = File(...),
    admin=Depends(require_admin),
):
    """
    MANUAL fallback for the automatic NimbusPost label path.

    When NimbusPost's API doesn't reliably fire on order confirmation, the
    admin downloads the label PDF from NimbusPost's own dashboard and
    uploads it here. Those raw bytes are handed straight to the SAME
    _generate_shopkeeper_package_pdf() the automatic path uses — this is
    only a second input into that one pipeline, never a parallel one. So
    the resulting PDF is identical in structure (product photo page +
    NimbusPost's untouched label page, barcode never redrawn) and lands on
    the same package_pdf_* columns the shopkeeper's "📦 Package PDF"
    button already reads.

    Deliberately independent of nimbuspost_awb / shipping_status: the exact
    scenario this covers is an order where the API never created a shipment,
    so requiring an AWB here would lock out the only case it's for. Nothing
    about the automatic integration (claim, AWB, label_url, shipping_status)
    is read or written by this endpoint.

    Unlike the automatic path, the PDF build is awaited rather than
    fire-and-forget — the admin is waiting on the response and needs to be
    told whether the attach actually worked.
    """
    try:
        res = await run_query(supabase_admin.table("orders").select("*").eq("id", order_id).single())
        order = res.data
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")

        label_bytes = await label.read()
        if not label_bytes:
            raise HTTPException(status_code=400, detail="The uploaded file is empty.")
        if len(label_bytes) > MAX_LABEL_PDF_SIZE:
            raise HTTPException(status_code=400, detail="Label PDF exceeds the 5MB limit.")
        # Check the actual file header rather than trusting the filename or
        # the browser's Content-Type — a non-PDF would otherwise only fail
        # later inside pypdf, surfacing as a vague "generation failed".
        if not label_bytes.startswith(b"%PDF"):
            raise HTTPException(status_code=400, detail="That file isn't a PDF. Upload the label PDF from NimbusPost.")

        # Only used by the fallback packing-slip page, which is never drawn
        # when real label bytes are supplied — so a missing shopkeeper row
        # can't break this path, and shouldn't block the attach.
        shopkeeper = None
        shopkeeper_id = order.get("shopkeeper_id")
        if shopkeeper_id:
            try:
                sk_res = await run_query(
                    supabase_admin.table("shopkeepers").select("*").eq("id", shopkeeper_id).single()
                )
                shopkeeper = sk_res.data
            except Exception as e:
                logger.warning(f"Could not load shopkeeper {shopkeeper_id} for manual label attach on order {order_id}: {e}")
        if not shopkeeper:
            logger.warning(f"Order {order_id} has no resolvable shopkeeper — attaching label with order details only")

        # The one and only build call — same function, same arguments, the
        # manually-downloaded bytes simply taking the place of the ones the
        # API would have supplied. It writes package_pdf_status='ready',
        # package_pdf_base64, package_pdf_filename and
        # package_pdf_generated_at itself, and never raises.
        await _generate_shopkeeper_package_pdf(order, shopkeeper or {}, label_bytes)

        # _generate_shopkeeper_package_pdf swallows its own failures and
        # records them as package_pdf_status='failed', so read the row back
        # to find out which happened instead of reporting a false success.
        check = await run_query(
            supabase_admin.table("orders")
            .select("id,package_pdf_status,package_pdf_filename,package_pdf_generated_at")
            .eq("id", order_id).single()
        )
        updated = check.data or {}
        if updated.get("package_pdf_status") != "ready":
            raise HTTPException(
                status_code=500,
                detail="Label uploaded but the package PDF could not be built. Check the file and try again.",
            )

        if order.get("nimbuspost_awb"):
            # Real label is now in the PDF — stop the retry pass from redoing it.
            await run_query(supabase_admin.table("orders").update({"nimbuspost_label_ok": True}).eq("id", order_id))

        logger.info(f"Manual NimbusPost label attached for order {order_id} by admin — package PDF ready")
        return {
            "success": True,
            "order_id": order_id,
            "package_pdf_status": updated.get("package_pdf_status"),
            "package_pdf_filename": updated.get("package_pdf_filename"),
            "package_pdf_generated_at": updated.get("package_pdf_generated_at"),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Manual label attach failed for order {order_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to attach label")


async def _invalidate_order_caches():
    await cache_delete("admin:dashboard")
    await cache_delete("analytics:overview")
    await cache_delete("orders:recent")


_STATUS_COPY = {
    "confirmed": ("Order confirmed ✅", "Your order for {product} has been confirmed and is being prepared."),
    "shipped":   ("Order shipped 🚚", "Your order for {product} has shipped{tracking}."),
    "delivered": ("Order delivered 📦", "Your order for {product} has been delivered. We hope you love it!"),
}


def _send_customer_status_notifications(order: dict, new_status: str, tracking_id: str | None = None):
    """Customer push/in-app notification + SMS for a confirmed/shipped/delivered
    transition. The ONE place these are fired for admin and courier-driven
    changes alike. `order` must carry user_id, product_id, product_name,
    customer_name, customer_phone."""
    order_id = str(order.get("id"))
    title, msg_template = _STATUS_COPY[new_status]
    tracking_note = f" (tracking: {tracking_id})" if new_status == "shipped" and tracking_id else ""
    message = msg_template.format(product=order.get("product_name") or "your item", tracking=tracking_note)
    _fire_and_forget(
        notify_customer(
            order.get("user_id"), f"order_{new_status}", title, message,
            link="/my-orders", order_id=order_id, product_id=order.get("product_id"),
        ),
        f"customer order_{new_status} notification for {order_id}",
    )
    if order.get("customer_phone"):
        _fire_and_forget(
            send_order_sms(
                order["customer_phone"], f"order_{new_status}",
                {"var1": order.get("customer_name", "") or "", "var2": order.get("product_name", "") or "",
                 "var3": tracking_id or order_id[:8]},
            ),
            f"order_{new_status} SMS for {order_id}",
        )


async def mark_order_shipped(order_id: str, source: str) -> bool:
    """
    Idempotent. Moves an order to 'shipped' ONLY if it is currently pending or
    confirmed (so never from shipped/delivered/cancelled/refunded), via a
    conditional UPDATE — the side effects (customer notification + SMS, cache
    invalidation) fire only when that UPDATE actually changed a row, so repeated
    or concurrent calls do nothing extra. Returns True if it changed anything.
    `source` is a short tag for the logs ("admin", "nimbuspost_webhook", ...).
    Never raises.
    """
    try:
        res = await run_query(
            supabase_admin.table("orders").update({"status": "shipped"})
            .eq("id", order_id).in_("status", ["pending", "confirmed"])
        )
        rows = res.data or []
        if not rows:
            logger.info(f"mark_order_shipped({order_id}, source={source}): no change (already shipped/final or not found)")
            return False
        order = rows[0]
        logger.info(f"Order {order_id} marked shipped (source={source})")
        await _invalidate_order_caches()
        _send_customer_status_notifications(order, "shipped", order.get("tracking_id"))
        return True
    except Exception as e:
        logger.error(f"mark_order_shipped({order_id}, source={source}) failed: {e}", exc_info=True)
        return False


async def mark_order_delivered(order_id: str, source: str) -> bool:
    """
    Idempotent. Moves an order to 'delivered' from pending/confirmed/shipped
    (a missed intermediate scan must not block delivery), via a conditional
    UPDATE that only matches while the order is not already delivered or
    cancelled/refunded. Side effects — customer notification + SMS and cache
    invalidation, which also makes the shopkeeper's earnings (counted from
    status == 'delivered') and the customer's review eligibility (reviews need
    status == 'delivered') take effect — fire only when that UPDATE changed a
    row, so a repeated or concurrent call does nothing. Returns True if it
    changed anything. Never raises.
    """
    try:
        res = await run_query(
            supabase_admin.table("orders").update({"status": "delivered"})
            .eq("id", order_id).in_("status", ["pending", "confirmed", "shipped"])
        )
        rows = res.data or []
        if not rows:
            logger.info(f"mark_order_delivered({order_id}, source={source}): no change (already delivered/final or not found)")
            return False
        order = rows[0]
        logger.info(f"Order {order_id} marked delivered (source={source})")
        await _invalidate_order_caches()
        await cache_clear_pattern("analytics:*")
        _send_customer_status_notifications(order, "delivered", order.get("tracking_id"))
        return True
    except Exception as e:
        logger.error(f"mark_order_delivered({order_id}, source={source}) failed: {e}", exc_info=True)
        return False


async def _fallback_package_pdf_if_needed(order_id: str, order: dict, label: str):
    """Builds the fallback package PDF (no NimbusPost label) in the background
    for an order whose shipment won't be created right now."""
    try:
        shopkeeper_id = order.get("shopkeeper_id")
        if not shopkeeper_id:
            logger.warning(f"Order {order_id} has no shopkeeper_id — skipping package PDF")
            return
        sk_res = await run_query(supabase_admin.table("shopkeepers").select("*").eq("id", shopkeeper_id).single())
        shopkeeper = sk_res.data
        if not shopkeeper:
            logger.warning(f"Shopkeeper {shopkeeper_id} not found — skipping package PDF")
            return
        _fire_and_forget(
            _generate_shopkeeper_package_pdf(order, shopkeeper, None),
            f"package PDF for order {order_id} ({label})",
        )
    except Exception as e:
        logger.warning(f"Shopkeeper package PDF failed for order {order_id}: {e}")


async def apply_admin_order_update(order_id: str, update: StatusUpdate, build_fallback_pdf: bool = True, source: str = "admin") -> dict:
    """
    The admin status/field update, shared by PUT /admin/{order_id} below and by
    POST /api/admin/orders/{id}/ship (routers/admin.py), which uses it to
    confirm a pending order with exactly the same logic and side effects.
    Raises HTTPException (404 if the order is missing). `build_fallback_pdf`
    False skips the fallback package PDF on confirm — the /ship click passes it
    because the real shipment (with NimbusPost's label) is created right after.
    Never marks a payment verified unless update.payment_status says so.
    """
    current = await run_query(supabase_admin.table("orders").select("*").eq("id", order_id).single())
    if not current.data:
        raise HTTPException(status_code=404, detail="Order not found")
    order = current.data

    updates = {}
    # shipped/delivered go through the shared idempotent functions below so
    # there is ONE implementation of their side effects.
    status_via_shared_fn = update.status in ("shipped", "delivered")
    if update.status and not status_via_shared_fn:
        updates["status"] = update.status
    if update.tracking_id:
        updates["tracking_id"] = update.tracking_id
    if update.courier_name:
        updates["courier_name"] = update.courier_name
    if update.payment_status:
        updates["payment_status"] = update.payment_status
    if update.refund_status:
        updates["refund_status"] = update.refund_status

    # Admin setting the status to "cancelled" here is functionally the
    # same reversal as the customer's own cancel_order() — restore the
    # stock decremented at order creation, guarded by stock_restored so
    # an order already cancelled (whether via this endpoint or the
    # customer-facing one) never has its stock restored a second time.
    if update.status == "cancelled" and order.get("status") != "cancelled" and not order.get("stock_restored"):
        if await _restore_order_stock(order):
            updates["stock_restored"] = True

    if updates:
        await run_query(supabase_admin.table("orders").update(updates).eq("id", order_id))
    logger.info(f"Order status updated ({source}): {order_id}, {order['status']} → {update.status}")
    await _invalidate_order_caches()

    # ── shipped / delivered: shared idempotent functions (fresh tracking_id
    #    was written just above, so the notification can quote it) ──
    if status_via_shared_fn and update.status != order.get("status"):
        fn = mark_order_shipped if update.status == "shipped" else mark_order_delivered
        changed = await fn(order_id, source)
        if not changed:
            # The shared functions refuse to move an order out of a final/later
            # state. The admin keeps full manual control, though: apply the
            # change as a plain override, WITHOUT customer notifications.
            await run_query(supabase_admin.table("orders").update({"status": update.status}).eq("id", order_id))
            logger.warning(
                f"Admin override on order {order_id}: {order.get('status')} → {update.status} "
                f"(shared transition refused it; no customer notification sent)"
            )
            await _invalidate_order_caches()

    # ── Customer notification on "confirmed" — created is already sent from
    #    create_order(); shipped/delivered are sent by the shared functions
    #    above, and only when the status actually changed (never re-notify on
    #    an unrelated field edit). ──
    if update.status == "confirmed" and update.status != order.get("status"):
        _send_customer_status_notifications(order, "confirmed", update.tracking_id)

    payment_type = order.get("payment_type")

    if update.status == "confirmed" and payment_type == "upi" and update.payment_status == "verified":
        # Build the shopkeeper's package PDF now only if auto-ship won't (it
        # generates the PDF itself once the shipment exists).
        if build_fallback_pdf and not await _is_auto_ship_enabled():
            await _fallback_package_pdf_if_needed(order_id, order, "manual confirm, auto-ship off")

    # COD orders are never auto-confirmed — they sit in "pending" until
    # an admin confirms them here (or via the one-click /ship).
    if update.status == "confirmed" and payment_type == "cod" and order.get("status") != "confirmed":
        if build_fallback_pdf and not await _is_auto_ship_enabled():
            await _fallback_package_pdf_if_needed(order_id, order, "manual confirm, COD, auto-ship off")

    # NimbusPost auto-ship on the admin confirm path: only when payment is
    # being verified on a confirmed order, auto-mode is on, and the order is
    # NOT cash-on-delivery (COD is only ever shipped by the admin's click).
    # auto_ship_if_eligible re-checks all of that against the saved row.
    if (update.status == "confirmed"
            and update.payment_status == "verified"
            and payment_type != "cod"):
        await auto_ship_if_eligible(order_id)

    return {"success": True}


@router.put("/admin/{order_id}")
async def update_order(order_id: str, update: StatusUpdate, admin=Depends(require_admin)):
    try:
        return await apply_admin_order_update(order_id, update, source="admin")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Order update failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update order")


@router.delete("/admin/{order_id}")
async def admin_delete_order(order_id: str, admin=Depends(require_admin)):
    """
    Permanently removes an order row — distinct from cancellation (which
    just changes status and keeps the record). Admin-only, full delete
    from the admin's own management view.
    """
    try:
        existing = await run_query(supabase_admin.table("orders").select("*").eq("id", order_id).single())
        if not existing.data:
            raise HTTPException(status_code=404, detail="Order not found")
        order = existing.data

        # An order being permanently deleted here may never have gone
        # through cancel_order()/update_order()'s "cancelled" path (e.g. an
        # admin deleting a stray/duplicate order outright), so its stock was
        # never restored — restore it now. stock_restored guards the case
        # this fix explicitly needs to avoid: an order cancelled first
        # (which already restored stock) and then deleted, which must not
        # restore it a second time.
        if not order.get("stock_restored"):
            await _restore_order_stock(order)

        await run_query(supabase_admin.table("orders").delete().eq("id", order_id))
        await cache_delete("admin:dashboard")
        await cache_delete("analytics:overview")
        await cache_delete("orders:recent")
        logger.info(f"Order {order_id} permanently deleted by admin {admin['sub']}")
        return {"success": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to delete order {order_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete order")


@router.get("/admin/recent")
async def recent_orders(admin=Depends(require_admin)):
    cache_key = "orders:recent"
    try:
        cached = await cache_get(cache_key)
        if cached is not None:
            return cached
        res = await run_query(supabase_admin.table("orders").select("*").order("created_at", desc=True).limit(10))
        data = res.data or []
        await cache_set(cache_key, data, ttl=60)
        return data
    except Exception as e:
        logger.error(f"Recent orders fetch failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch recent orders")


# ─── SHOPKEEPER-FACING ──────────────────────────────────────────────────────
# Minimal, PII-light view: shopkeepers see their own orders' product/status
# info and what they get paid (shopkeeper_price), never the customer's
# contact/address (fulfillment is handled centrally by the Clovical team)
# and never our_price/profit. The product image is the SAME URL already
# stored on the order (product_image, denormalized at order-creation time)
# — no second copy is made for the shopkeeper view.

@router.get("/shopkeeper/mine")
async def shopkeeper_list_orders(status: str | None = None, shopkeeper=Depends(require_shopkeeper)):
    try:
        q = (
            supabase_admin.table("orders")
            .select("id,product_name,product_image,size,color,shopkeeper_price,payment_type,payment_status,status,tracking_id,courier_name,package_pdf_status,packing_status,created_at,"
                    "nimbuspost_awb,tracking_url,shipping_status,nimbuspost_label_ok,"
                    "delivery_mode,customer_name,customer_phone,customer_address,customer_city,customer_pincode")
            .eq("shopkeeper_id", shopkeeper["shopkeeper_id"])
            .order("created_at", desc=True)
        )
        if status:
            q = q.eq("status", status)
        res = await run_query(q)

        # Customer details are a deliberate, narrow exception: only this shop's
        # OWN self-shipped orders (see _shop_may_see_customer). On every other
        # order those columns are removed here, before anything leaves the server.
        rows = []
        for o in (res.data or []):
            row = {k: v for k, v in o.items() if not k.startswith("customer_") and k != "delivery_mode"}
            row["self_ship"] = order_is_self_ship(o)
            if _shop_may_see_customer(o):
                row["customer"] = {
                    "name": o.get("customer_name"),
                    "phone": o.get("customer_phone"),
                    "address": o.get("customer_address"),
                    "city": o.get("customer_city"),
                    "pincode": o.get("customer_pincode"),
                }
            row["can_ship"] = bool(row["self_ship"] and o.get("status") in ("confirmed", "shipped"))
            rows.append(row)
        return rows
    except Exception as e:
        logger.error(f"Shopkeeper: list orders failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch orders")


@router.put("/shopkeeper/{order_id}/self-ship-status")
async def shopkeeper_self_ship_status(order_id: str, update: SelfShipStatusUpdate, shopkeeper=Depends(require_shopkeeper)):
    """
    Lets a shop update the delivery status of ITS OWN self-shipped orders
    (shipped / delivered + a tracking note). Refused for any order that is not
    this shop's own, or whose delivery_mode is not self_ship (Clovical delivers
    those). The order must already be confirmed (COD orders are confirmed by
    admin; online-paid orders confirm automatically on payment), so an unpaid
    or unconfirmed order can never be shipped from here.
    """
    try:
        cur = await run_query(
            supabase_admin.table("orders")
            .select("id,status,payment_type,payment_status,delivery_mode,user_id,product_id,product_name,customer_name,customer_phone,tracking_id")
            .eq("id", order_id).eq("shopkeeper_id", shopkeeper["shopkeeper_id"]).single()
        )
        order = cur.data
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        if not order_is_self_ship(order):
            raise HTTPException(status_code=403, detail="Clovical delivers this order, so its status is managed by Clovical.")

        current = order.get("status")
        if current == "pending":
            raise HTTPException(status_code=400, detail="This order is waiting for Clovical to confirm it. You can ship it once it is confirmed.")
        if current not in ("confirmed", "shipped"):
            raise HTTPException(status_code=400, detail=f"This order is {current}, so its status can't be changed.")
        if current == "shipped" and update.status == "shipped" and update.tracking_note is None:
            return {"success": True, "status": current}

        updates = {"status": update.status}
        note = (update.tracking_note or "").strip()
        if update.tracking_note is not None:
            updates["tracking_id"] = note or None

        await run_query(supabase_admin.table("orders").update(updates).eq("id", order_id))
        logger.info(f"Self-ship order {order_id}: {current} -> {update.status} by shopkeeper {shopkeeper['shopkeeper_id']}")

        await cache_delete("admin:dashboard")
        await cache_delete("analytics:overview")
        await cache_delete("orders:recent")

        # Same customer notifications the admin flow sends on a real status change.
        if update.status != current:
            copy = {
                "shipped":   ("Order shipped 🚚", "Your order for {product} has shipped{note}."),
                "delivered": ("Order delivered 📦", "Your order for {product} has been delivered. We hope you love it!"),
            }
            title, tmpl = copy[update.status]
            message = tmpl.format(
                product=order.get("product_name") or "your item",
                note=f" ({note})" if update.status == "shipped" and note else "",
            )
            _fire_and_forget(
                notify_customer(order.get("user_id"), f"order_{update.status}", title, message,
                                link="/my-orders", order_id=order_id, product_id=order.get("product_id")),
                f"customer order_{update.status} notification for {order_id}",
            )
            _fire_and_forget(
                send_order_sms(order["customer_phone"], f"order_{update.status}",
                               {"var1": order.get("customer_name", ""), "var2": order.get("product_name", ""),
                                "var3": note or order_id[:8]}),
                f"order_{update.status} SMS for {order_id}",
            )
        return {"success": True, "status": update.status, "tracking_note": updates.get("tracking_id", order.get("tracking_id"))}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Self-ship status update failed for order {order_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update order")


@router.put("/shopkeeper/{order_id}/packing-status")
async def update_packing_status(order_id: str, update: PackingStatusUpdate, shopkeeper=Depends(require_shopkeeper)):
    """
    Lets a shopkeeper mark their own order's physical packing state
    (Unpacked/Packed/Shipped) — a separate, shopkeeper-only concept from
    the order lifecycle `status` field, which only admin controls via
    PUT /admin/{order_id} above. This endpoint only ever writes
    packing_status, never `status`.

    Ownership: same pattern as cancel_order()/every other owner-scoped
    endpoint here — fetch filtered by .eq(shopkeeper_id) first (404 if it
    doesn't match this shopkeeper's own order), then update by id alone.
    """
    try:
        current = await run_query(
            supabase_admin.table("orders").select("id")
            .eq("id", order_id).eq("shopkeeper_id", shopkeeper["shopkeeper_id"]).single()
        )
        if not current.data:
            raise HTTPException(status_code=404, detail="Order not found")

        await run_query(
            supabase_admin.table("orders").update({"packing_status": update.packing_status}).eq("id", order_id)
        )
        logger.info(f"Order {order_id} packing_status set to {update.packing_status} by shopkeeper {shopkeeper['shopkeeper_id']}")

        await cache_delete("admin:dashboard")

        return {"success": True, "packing_status": update.packing_status}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update packing_status for order {order_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update packing status")


@router.get("/shopkeeper/{order_id}/pdf-data")
async def shopkeeper_order_pdf_data(order_id: str, shopkeeper=Depends(require_shopkeeper)):
    """
    Same shape/format as the admin's /api/admin/orders/{id}/pdf-data (used
    by the identical client-side jsPDF renderer), scoped to the requesting
    shopkeeper's own order and stripped of customer PII and our_price/profit.
    """
    try:
        res = await run_query(
            supabase_admin.table("orders").select("*")
            .eq("id", order_id).eq("shopkeeper_id", shopkeeper["shopkeeper_id"]).single()
        )
        order = res.data
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")

        return {
            "order": {
                "id": order["id"],
                "created_at": order.get("created_at"),
                "status": order.get("status"),
            },
            "product": {
                "image": order.get("product_image"),
                "name": order.get("product_name"),
                "size": order.get("size"),
                "color": order.get("color"),
                "shopkeeper_code": order.get("shopkeeper_code"),
                "shopkeeper_price": order.get("shopkeeper_price"),
            },
            "payment": {
                "type": order.get("payment_type"),
                "status": order.get("payment_status"),
            },
            "shipping": {
                "courier_name": order.get("courier_name"),
                "tracking_id": order.get("tracking_id"),
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Shopkeeper PDF data fetch failed for order {order_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch PDF data")


@router.get("/shopkeeper/{order_id}/package-pdf")
async def shopkeeper_package_pdf(order_id: str, shopkeeper=Depends(require_shopkeeper)):
    """
    Downloads the stored package PDF (product photo + NimbusPost's official
    label, built by _generate_shopkeeper_package_pdf) for one of this
    shopkeeper's own orders. This is the replacement for the old WhatsApp
    pull — the only way this PDF ever reaches anyone now.

    Ownership: scoped by .eq(shopkeeper_id) same as every other shopkeeper
    endpoint here — a shopkeeper can never fetch another shopkeeper's PDF.
    """
    try:
        res = await run_query(
            supabase_admin.table("orders")
            .select("id,package_pdf_status,package_pdf_base64,package_pdf_filename")
            .eq("id", order_id).eq("shopkeeper_id", shopkeeper["shopkeeper_id"]).single()
        )
        order = res.data
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        if order.get("package_pdf_status") != "ready" or not order.get("package_pdf_base64"):
            raise HTTPException(status_code=404, detail="Package PDF is not ready for this order yet")

        return {
            "filename": order.get("package_pdf_filename") or f"order_{order_id[:8]}.pdf",
            "content_base64": order["package_pdf_base64"],
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Shopkeeper package PDF fetch failed for order {order_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch order data")

# ─── NimbusPost retry pass ──────────────────────────────────────────────────

async def retry_failed_shipments_once() -> int:
    """
    One pass of the NimbusPost retry logic; Part 3's background loop calls it
    every 5 minutes (nothing here starts a loop). Returns how many orders were
    retried.

    A) Shipment creation — only when nimbuspost_auto_mode is on: PREPAID orders
       with verified payment, not self-ship, no AWB yet, shipping_status null or
       'failed' and nimbuspost_attempts below NIMBUSPOST_MAX_ATTEMPTS. COD orders
       are NEVER picked up here: without an AWB they are only ever shipped by
       the admin's click.
    B) Missing follow-up steps on already-booked shipments (COD included, since
       they have an AWB): pickup not confirmed (nimbuspost_pickup_ok false) and/or
       label not obtained (nimbuspost_label_ok false). Only the missing step is
       retried; when the label finally arrives the package PDF is rebuilt with it.
       Bounded by NIMBUSPOST_MAX_STEP_RETRIES, a 14-day window, and skipped for
       shipments NimbusPost reports as cancelled/delivered/RTO/lost.
    The shipment claim (_claim_shipment) is respected for A, so a retry can never
    double-book. Never raises.
    """
    retried = 0
    handled_in_a: set[str] = set()   # booked in step A: their own background task does pickup/label
    try:
        if not nimbuspost_is_configured():
            logger.info("NimbusPost retry pass skipped: API credentials not configured")
            return 0

        # ── A) creation retries (prepaid only, auto mode on) ──────────────
        if await _is_auto_ship_enabled():
            res = await run_query(
                supabase_admin.table("orders").select("*")
                .is_("nimbuspost_awb", "null")
                .neq("payment_type", "cod")
                .eq("payment_status", "verified")
                .in_("status", ["pending", "confirmed"])
                .order("created_at")
                .limit(200)
            )
            todo = [
                o for o in (res.data or [])
                if o.get("shipping_status") in (None, "failed")
                and not order_is_self_ship(o)
                and int(o.get("nimbuspost_attempts") or 0) < NIMBUSPOST_MAX_ATTEMPTS
            ][:NIMBUSPOST_RETRY_BATCH]
            for o in todo:
                logger.info(f"Retrying shipment creation for order {o['id']} (attempt {int(o.get('nimbuspost_attempts') or 0) + 1}/{NIMBUSPOST_MAX_ATTEMPTS})")
                await create_shipment_for_order(o)   # claim-protected; never raises
                handled_in_a.add(str(o["id"]))
                retried += 1

        # ── B) missing pickup / label on booked shipments ─────────────────
        cutoff = (datetime.now(timezone.utc) - timedelta(days=NIMBUSPOST_RETRY_WINDOW_DAYS)).isoformat()
        res = await run_query(
            supabase_admin.table("orders").select("*")
            .not_.is_("nimbuspost_awb", "null")
            .eq("shipping_status", "created")
            .gte("created_at", cutoff)
            .order("created_at")
            .limit(200)
        )
        step_cap = NIMBUSPOST_MAX_ATTEMPTS + NIMBUSPOST_MAX_STEP_RETRIES
        booked = []
        for o in (res.data or []):
            if o.get("status") in ("delivered", "cancelled", "refunded"):
                continue
            if (o.get("nimbuspost_status") or "") in _NIMBUSPOST_DEAD_STATUSES:
                continue
            if str(o["id"]) in handled_in_a or str(o["id"]) in _POSTBOOKING_IN_FLIGHT:
                continue   # just booked / steps already running — don't overlap
            if order_is_self_ship(o) or not o.get("nimbuspost_shipment_id"):
                continue
            need_pickup = not o.get("nimbuspost_pickup_ok")
            need_label = not o.get("nimbuspost_label_ok")
            if not (need_pickup or need_label):
                continue
            if int(o.get("nimbuspost_attempts") or 0) >= step_cap:
                continue
            booked.append((o, need_pickup, need_label))
        for o, need_pickup, need_label in booked[:NIMBUSPOST_RETRY_BATCH]:
            oid = str(o["id"])
            logger.info(f"Retrying post-booking steps for order {oid} (pickup={need_pickup}, label={need_label})")
            # Count this try so a permanently failing step eventually stops.
            try:
                await run_query(
                    supabase_admin.table("orders")
                    .update({"nimbuspost_attempts": int(o.get("nimbuspost_attempts") or 0) + 1}).eq("id", oid)
                )
            except Exception as e:
                logger.warning(f"Could not bump nimbuspost_attempts for order {oid}: {e}")
            await _run_post_booking_steps(o, None, do_pickup=need_pickup, do_label=need_label)
            retried += 1
    except Exception as e:
        logger.error(f"retry_failed_shipments_once failed: {e}", exc_info=True)
    return retried