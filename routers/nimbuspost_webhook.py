"""
NimbusPost webhook + automatic order-status updates (Part 3).

* POST /api/nimbuspost/webhook            PUBLIC, signature-verified (router)
* POST /api/admin/nimbuspost/register-webhook   admin (admin_router)
* GET  /api/admin/nimbuspost/wallet             admin (admin_router)
* poll_nimbuspost_once()                  safety-net poller, called from main.py

Both the webhook and the poller feed ONE function, apply_nimbuspost_status(),
which applies the forward-only rules from utils/nimbuspost_status.py and then
calls routers.orders.mark_order_shipped / mark_order_delivered.
NimbusPost failures never raise out of here into the order/payment flow.
"""
import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from utils.db import supabase_admin, run_query, run_blocking
from utils.auth_utils import require_admin
from utils import nimbuspost as np_client
from utils.nimbuspost_status import (
    FINAL_STATUSES, normalize_status, plan_update,
)

logger = logging.getLogger(__name__)

# Public webhook router carries its own prefix; the admin router gets its
# prefix (/api/admin/nimbuspost) from main.py like the other admin routers.
router = APIRouter(prefix="/api/nimbuspost")
admin_router = APIRouter()

LOW_WALLET_RUPEES = 100

POLL_BATCH_SIZE = 100          # awbs per track_bulk call (NimbusPost max)
POLL_MAX_ORDERS = 1000         # per pass -> at most 10 requests
POLL_PAUSE_SECONDS = 1.5       # between batches: <= 40 req/min, under the 60/min key limit
POLL_LOOKBACK_DAYS = 60        # never poll shipments older than this

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

# Strong references so fire-and-forget tasks are not garbage-collected mid-run.
_background_tasks: set = set()

_ORDER_COLUMNS = (
    "id,status,delivery_mode,shipping_status,nimbuspost_awb,"
    "nimbuspost_status,nimbuspost_ndr_reason"
)


def _spawn(coro, description: str) -> asyncio.Task:
    """asyncio.create_task + error logging (same idea as orders._fire_and_forget)."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)

    def _done(t: asyncio.Task):
        _background_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc:
            logger.error(f"Background task failed ({description}): {exc}", exc_info=exc)

    task.add_done_callback(_done)
    return task


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _s(value) -> str:
    return str(value).strip() if value is not None else ""


# ─── Finding the order ─────────────────────────────────────────────────────

async def _find_order(awb: str, order_number: str) -> dict | None:
    """By orders.nimbuspost_awb first; fallback orders.id == order_number."""
    try:
        if awb:
            res = await run_query(
                supabase_admin.table("orders").select(_ORDER_COLUMNS)
                .eq("nimbuspost_awb", awb).limit(1)
            )
            if res.data:
                return res.data[0]
        # orders.id is a UUID column: querying it with anything else is a DB
        # error, so only try when order_number actually looks like a UUID.
        if order_number and _UUID_RE.match(order_number):
            res = await run_query(
                supabase_admin.table("orders").select(_ORDER_COLUMNS)
                .eq("id", order_number).limit(1)
            )
            if res.data:
                return res.data[0]
    except Exception as e:
        logger.error(f"NimbusPost: order lookup failed (awb={awb}, order_number={order_number}): {e}", exc_info=True)
    return None


# ─── The ONE apply function (webhook + poller) ─────────────────────────────

async def apply_nimbuspost_status(order: dict, new_status: str, *, source: str,
                                  message: str | None = None) -> dict:
    """
    Applies one normalised NimbusPost status to one order row.

    1. forward-only decision against orders.nimbuspost_status
    2. UPDATE nimbuspost_status / nimbuspost_status_updated_at
       (+ nimbuspost_ndr_reason, + shipping_status "cancelled" when mapped)
    3. the mapped action: mark_order_shipped / mark_order_delivered

    Never raises. Returns {"stored": bool, "action": str|None, "changed": bool}.
    """
    out = {"stored": False, "action": None, "changed": False}
    order_id = order.get("id")
    try:
        if order.get("delivery_mode") == "self_ship":
            logger.info(f"NimbusPost[{source}]: ignoring status for self-ship order {order_id}")
            return out

        current = order.get("nimbuspost_status")
        plan = plan_update(current, new_status, message)

        # Optimistic concurrency: the webhook and the poller can hit the same
        # order at once. The UPDATE only matches while the stored status is
        # still what we decided against; on a miss, re-read once and re-decide.
        for attempt in range(2):
            if not plan.store:
                break
            fields = {
                "nimbuspost_status": plan.new_status,
                "nimbuspost_status_updated_at": _now_iso(),
            }
            if plan.ndr_reason:
                fields["nimbuspost_ndr_reason"] = plan.ndr_reason
            if plan.set_shipping_cancelled:
                fields["shipping_status"] = "cancelled"

            q = supabase_admin.table("orders").update(fields).eq("id", order_id)
            q = q.is_("nimbuspost_status", "null") if not current else q.eq("nimbuspost_status", current)
            res = await run_query(q)
            if res.data:
                out["stored"] = True
                out["changed"] = True
                order = {**order, **res.data[0]}
                logger.info(
                    f"NimbusPost[{source}]: order {order_id} {current or '-'} -> {plan.new_status} ({plan.reason})"
                )
                break
            # Someone else changed it first: re-read and decide again.
            fresh = await run_query(
                supabase_admin.table("orders").select(_ORDER_COLUMNS).eq("id", order_id).limit(1)
            )
            if not fresh.data:
                return out
            order = fresh.data[0]
            current = order.get("nimbuspost_status")
            plan = plan_update(current, new_status, message)
        else:
            logger.warning(f"NimbusPost[{source}]: order {order_id} kept changing under us; gave up for now (poller will retry)")

        if not out["stored"] and not plan.store:
            logger.info(f"NimbusPost[{source}]: order {order_id} no status change ({plan.reason}; incoming {plan.new_status})")

        # Mapped action. mark_order_* are idempotent and only touch orders in
        # the right state, so we pre-check the order's own status just to
        # avoid pointless calls.
        if plan.action:
            our_status = (order.get("status") or "").lower()
            if plan.action == "shipped" and our_status in ("pending", "confirmed"):
                from routers.orders import mark_order_shipped  # lazy: avoids circular import
                out["action"] = "shipped"
                if await mark_order_shipped(str(order_id), source):
                    out["changed"] = True
            elif plan.action == "delivered" and our_status in ("pending", "confirmed", "shipped"):
                from routers.orders import mark_order_delivered  # lazy: avoids circular import
                out["action"] = "delivered"
                if await mark_order_delivered(str(order_id), source):
                    out["changed"] = True
        return out
    except Exception as e:
        logger.error(f"NimbusPost[{source}]: applying {new_status} to order {order_id} failed: {e}", exc_info=True)
        return out


# ─── Webhook payload handling ──────────────────────────────────────────────

async def _handle_tracking_updated(payload: dict, delivery_id: str):
    awb = _s(payload.get("awb_number"))
    order_number = _s(payload.get("order_number"))
    status_word = payload.get("status")
    status_code = payload.get("status_code")
    new_status = normalize_status(status_word, status_code)

    if new_status == "unknown":
        logger.info(
            f"NimbusPost webhook {delivery_id}: unmapped status (status={status_word!r}, code={status_code!r}) "
            f"for awb={awb} order_number={order_number}; nothing changed"
        )
        return

    order = await _find_order(awb, order_number)
    if not order:
        logger.warning(f"NimbusPost webhook {delivery_id}: no order for awb={awb} order_number={order_number}; ignoring")
        return

    await apply_nimbuspost_status(order, new_status, source="nimbuspost_webhook",
                                  message=_s(payload.get("message")) or None)


def _pick(payload: dict, *keys):
    """First non-empty value for any of `keys`, in the payload or one level down."""
    containers = [payload] + [v for v in (payload.get("data"), payload.get("order")) if isinstance(v, dict)]
    for c in containers:
        for k in keys:
            if _s(c.get(k)):
                return _s(c.get(k))
    return ""


async def _handle_order_updated(payload: dict, delivery_id: str):
    # TODO: the order.updated payload shape is not in the condensed API
    # reference. We look for awb / order_number at the top level and one level
    # down. Confirm with a real delivery (use the dashboard / POST /v2/webhooks/{id}/test).
    awb = _pick(payload, "awb_number", "awb")
    order_number = _pick(payload, "order_number", "orderNumber")
    logger.info(f"NimbusPost webhook {delivery_id}: order.updated order_number={order_number} awb={awb or '-'}")
    if not awb or not order_number:
        return

    order = await _find_order("", order_number)
    if not order:
        logger.info(f"NimbusPost webhook {delivery_id}: order.updated for unknown order_number={order_number}")
        return
    if order.get("delivery_mode") == "self_ship":
        return
    if _s(order.get("nimbuspost_awb")) == awb:
        return

    # A new AWB (cancelled + rebooked): record it and start the shipment
    # status over, otherwise the old (possibly final) status would block
    # every event for the new AWB.
    await run_query(
        supabase_admin.table("orders").update({
            "nimbuspost_awb": awb,
            "nimbuspost_status": None,
            "nimbuspost_status_updated_at": _now_iso(),
            "nimbuspost_ndr_reason": None,
        }).eq("id", order["id"])
    )
    logger.info(f"NimbusPost webhook {delivery_id}: order {order['id']} AWB changed {order.get('nimbuspost_awb') or '-'} -> {awb}")


async def _process_event(event: str, payload: dict, delivery_id: str):
    """Background worker. On failure the dedupe row is removed so a replay is accepted."""
    try:
        if event == "tracking.updated":
            await _handle_tracking_updated(payload, delivery_id)
        elif event == "order.updated":
            await _handle_order_updated(payload, delivery_id)
        else:
            logger.info(f"NimbusPost webhook {delivery_id}: ignoring event {event!r}")
    except Exception as e:
        logger.error(f"NimbusPost webhook {delivery_id} ({event}) processing failed: {e}", exc_info=True)
        try:
            await run_query(supabase_admin.table("nimbuspost_webhook_events").delete().eq("delivery_id", delivery_id))
        except Exception:
            pass  # the poller is the safety net


def _is_duplicate_error(exc: Exception) -> bool:
    text = f"{getattr(exc, 'code', '')} {exc}".lower()
    return "23505" in text or "duplicate key" in text or "already exists" in text


@router.post("/webhook")
async def nimbuspost_webhook(request: Request):
    raw = await request.body()

    # 1. Signature over the RAW bytes, before any parsing.
    signature = request.headers.get("x-nimbus-signature", "")
    if not np_client.verify_webhook_signature(raw, signature):
        if not os.getenv("NIMBUSPOST_WEBHOOK_SECRET"):
            logger.warning("NimbusPost webhook rejected: NIMBUSPOST_WEBHOOK_SECRET is not set")
        else:
            logger.warning("NimbusPost webhook rejected: bad or missing signature")
        return JSONResponse({"detail": "Invalid signature"}, status_code=401)

    event = _s(request.headers.get("x-nimbus-event"))
    delivery_id = _s(request.headers.get("x-nimbus-delivery"))

    try:
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("payload is not a JSON object")
    except Exception as e:
        logger.warning(f"NimbusPost webhook {delivery_id}: signed but unparseable body: {e}")
        return JSONResponse({"detail": "Invalid JSON"}, status_code=400)

    # 2. Test deliveries: acknowledge + log, never touch orders.
    if delivery_id.startswith("test_"):
        logger.info(f"NimbusPost webhook TEST delivery {delivery_id} (event={event or '-'}) acknowledged")
        return {"status": "ok", "test": True}

    # 3. Dedupe on x-nimbus-delivery (the same id is reused on retries).
    if delivery_id:
        try:
            await run_query(
                supabase_admin.table("nimbuspost_webhook_events").insert({
                    "delivery_id": delivery_id,
                    "event": event or None,
                })
            )
        except Exception as e:
            if _is_duplicate_error(e):
                logger.info(f"NimbusPost webhook {delivery_id}: duplicate delivery, ignored")
                return {"status": "duplicate"}
            logger.error(f"NimbusPost webhook {delivery_id}: dedupe insert failed, processing anyway: {e}")
    else:
        logger.warning("NimbusPost webhook without x-nimbus-delivery header: cannot dedupe, processing anyway")

    # 4. Answer 200 now, work in the background.
    _spawn(_process_event(event, payload, delivery_id or "-"), f"nimbuspost webhook {delivery_id} {event}")
    return {"status": "ok"}


# ─── Admin endpoints ───────────────────────────────────────────────────────

@admin_router.post("/register-webhook")
async def register_nimbuspost_webhook(admin=Depends(require_admin)):
    secret = os.getenv("NIMBUSPOST_WEBHOOK_SECRET", "")
    base = os.getenv("BASE_URL", "").strip().rstrip("/")
    if not secret:
        raise HTTPException(status_code=400, detail="NIMBUSPOST_WEBHOOK_SECRET is not set on the server")
    if not base.lower().startswith("https://"):
        raise HTTPException(status_code=400, detail="BASE_URL must be the public https URL of the site")
    if not np_client.is_configured():
        raise HTTPException(status_code=400, detail="NimbusPost not configured (API key/secret missing)")

    url = f"{base}/api/nimbuspost/webhook"
    result = await run_blocking(np_client.register_webhook, url, secret)
    if result.get("ok"):
        logger.info(f"NimbusPost webhook registered by admin {admin.get('sub')}: created={result.get('created')} url={url}")
    else:
        logger.warning(f"NimbusPost webhook registration failed: {result.get('error_code')} {result.get('error')}")
    return {**result, "url": url}


@admin_router.get("/wallet")
async def nimbuspost_wallet(admin=Depends(require_admin)):
    if not np_client.is_configured():
        return {"ok": False, "error_code": "NOT_CONFIGURED", "error": "NimbusPost API key/secret not set",
                "low": False, "low_threshold": LOW_WALLET_RUPEES}
    result = await run_blocking(np_client.get_wallet_balance)
    if not result.get("ok"):
        logger.warning(f"NimbusPost wallet check failed: {result.get('error_code')} {result.get('error')}")
        return {"ok": False, "error_code": result.get("error_code"), "error": result.get("error"),
                "low": False, "low_threshold": LOW_WALLET_RUPEES}
    balance = float(result.get("usable_balance_rupees") or 0)
    return {"ok": True, "usable_balance_rupees": balance,
            "low": balance < LOW_WALLET_RUPEES, "low_threshold": LOW_WALLET_RUPEES}


# ─── Safety-net poller ─────────────────────────────────────────────────────

async def poll_nimbuspost_once() -> int:
    """
    One pass: track every active shipment in bulk and apply the result through
    the same apply function as the webhook. Returns the number of orders
    whose stored status or order status changed. Never raises.
    """
    if not np_client.is_configured():
        return 0
    changed = 0
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=POLL_LOOKBACK_DAYS)).isoformat()
        finals = ",".join(sorted(FINAL_STATUSES))
        res = await run_query(
            supabase_admin.table("orders").select(_ORDER_COLUMNS)
            .not_.is_("nimbuspost_awb", "null")
            .or_(f"nimbuspost_status.is.null,nimbuspost_status.not.in.({finals})")
            .or_("delivery_mode.is.null,delivery_mode.neq.self_ship")
            .not_.in_("status", ["cancelled", "refunded"])
            .gte("created_at", since)
            .order("nimbuspost_status_updated_at", desc=False, nullsfirst=True)
            .limit(POLL_MAX_ORDERS)
        )
        rows = [r for r in (res.data or []) if _s(r.get("nimbuspost_awb"))]
        if not rows:
            return 0
        by_awb = {_s(r["nimbuspost_awb"]): r for r in rows}
        awbs = list(by_awb.keys())

        for i in range(0, len(awbs), POLL_BATCH_SIZE):
            batch = awbs[i:i + POLL_BATCH_SIZE]
            if i:
                await asyncio.sleep(POLL_PAUSE_SECONDS)
            tr = await run_blocking(np_client.track_bulk, batch)
            if not tr.get("ok"):
                logger.warning(f"NimbusPost poller: track_bulk failed: {tr.get('error_code')} {tr.get('error')}")
                if tr.get("error_code") in ("UNAUTHORIZED", "FORBIDDEN", "RATE_LIMITED", "NOT_CONFIGURED"):
                    break  # no point hammering with the next batches
                continue
            for nf in tr.get("not_found") or []:
                logger.info(f"NimbusPost poller: AWB {nf} not found at NimbusPost")
            for item in tr.get("found") or []:
                order = by_awb.get(_s(item.get("awb")))
                if not order:
                    continue
                # Tracking API form: orderStatus words first; fall back to the
                # latest scan (shipStatus + statusCode) if that is unusable.
                new_status = normalize_status(item.get("order_status"))
                if new_status == "unknown":
                    new_status = normalize_status(item.get("ship_status"), item.get("status_code"))
                if new_status == "unknown":
                    continue
                r = await apply_nimbuspost_status(order, new_status, source="nimbuspost_poller")
                if r.get("changed"):
                    changed += 1
        if changed:
            logger.info(f"NimbusPost poller: {changed} order(s) updated out of {len(rows)} tracked")
    except Exception as e:
        logger.error(f"NimbusPost poller failed: {e}", exc_info=True)
    return changed