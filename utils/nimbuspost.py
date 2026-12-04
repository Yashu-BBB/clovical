"""
NimbusPost Partner API v2 client for clovical.

Auth: two static headers on EVERY request (no login, no token, no cache):
    x-api-key:    NIMBUSPOST_API_KEY
    x-api-secret: NIMBUSPOST_API_SECRET

Env vars (all read at call time):
    NIMBUSPOST_API_KEY, NIMBUSPOST_API_SECRET   required
    NIMBUSPOST_WEBHOOK_SECRET                   required for webhooks
    NIMBUSPOST_BASE_URL                         optional (default https://api-v2.nimbuspost.com)

CONTRACT: every public function is SYNCHRONOUS (blocking `requests`; async callers
wrap them with run_blocking), returns a dict containing "ok" (bool) and NEVER
raises. On failure the dict also has "error_code" (NimbusPost error.code or a
local code: NOT_CONFIGURED, NETWORK, INVALID_INPUT, NO_WAREHOUSE, ...) and
"error" (short text, safe to store/show to the admin).

Exceptions to "dict": is_configured() / verify_webhook_signature() return bool,
track_shipment() returns dict | None (legacy shape).

Logging: method, path, HTTP status, error.code, error.detail and meta.requestId
only. Headers, keys, secrets, request bodies and signed label URLs are never
logged; every logged/returned string is also passed through _redact().
"""

import hashlib
import hmac
import logging
import os
import re
import threading
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import requests

try:  # Sentry is optional here, same as the rest of the app
    import sentry_sdk
except Exception:  # pragma: no cover
    sentry_sdk = None

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api-v2.nimbuspost.com"

# Default parcel (KILOGRAMS / centimetres). Every Clovical order is one garment.
DEFAULT_WEIGHT_KG = 0.5
DEFAULT_LENGTH_CM = 30
DEFAULT_WIDTH_CM = 25
DEFAULT_HEIGHT_CM = 5

REQUEST_TIMEOUT = 20            # seconds
MAX_ATTEMPTS = 3                # for 5xx / network errors
RATE_LIMIT_PER_MINUTE = 55      # NimbusPost allows 60/min/key; keep headroom
MAX_RETRY_AFTER = 30            # never sleep longer than this on a 429
MAX_429_RETRIES = 2
TRACK_BULK_CHUNK = 100
BODY_SNIPPET_CHARS = 300

# ─── Config helpers ─────────────────────────────────────────────────────────

def _api_key() -> str:
    return os.getenv("NIMBUSPOST_API_KEY", "").strip()


def _api_secret() -> str:
    return os.getenv("NIMBUSPOST_API_SECRET", "").strip()


def _webhook_secret() -> str:
    return os.getenv("NIMBUSPOST_WEBHOOK_SECRET", "").strip()


def _base_url() -> str:
    return (os.getenv("NIMBUSPOST_BASE_URL", "").strip() or DEFAULT_BASE_URL).rstrip("/")


def is_configured() -> bool:
    """True only if both the API key and the API secret are set."""
    return bool(_api_key() and _api_secret())


def _redact(text) -> str:
    """Strip any configured credential from a string before it is logged/returned."""
    s = "" if text is None else str(text)
    for secret in (_api_key(), _api_secret(), _webhook_secret()):
        if secret and len(secret) >= 4:
            s = s.replace(secret, "***")
    return s


def _short(text, limit: int = 300) -> str:
    s = _redact(text).strip()
    return s if len(s) <= limit else s[:limit] + "..."


def _fail(code: str, message: str, **extra) -> dict:
    out = {"ok": False, "error_code": code, "error": _short(message)}
    out.update(extra)
    return out


# ─── Rate limiter (sliding window, in-process) ──────────────────────────────

_rl_lock = threading.Lock()
_rl_calls: list = []   # monotonic timestamps of recent requests


def _acquire_slot() -> None:
    """Block until one more request fits under RATE_LIMIT_PER_MINUTE."""
    while True:
        with _rl_lock:
            now = time.monotonic()
            while _rl_calls and now - _rl_calls[0] >= 60.0:
                _rl_calls.pop(0)
            if len(_rl_calls) < RATE_LIMIT_PER_MINUTE:
                _rl_calls.append(now)
                return
            wait = 60.0 - (now - _rl_calls[0]) + 0.05
        time.sleep(max(wait, 0.05))


# ─── The one HTTP helper ────────────────────────────────────────────────────

def _headers() -> dict:
    return {
        "x-api-key": _api_key(),
        "x-api-secret": _api_secret(),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _retry_after_seconds(resp) -> float:
    try:
        return min(max(float(resp.headers.get("Retry-After", "")), 0.0), MAX_RETRY_AFTER)
    except (TypeError, ValueError):
        return 5.0


def _request(method: str, path: str, *, json_body: dict | None = None, params: dict | None = None) -> dict:
    """
    Single entry point for every NimbusPost call. Never raises.

    Returns a dict:
      ok, http_status, data (dict|list|None), meta, body_snippet,
      and on failure error_code + error (+ wallet_low when relevant).
    """
    if not is_configured():
        return _fail("NOT_CONFIGURED", "NimbusPost API key/secret are not configured",
                     http_status=None, data=None, meta={}, body_snippet="")

    url = f"{_base_url()}{path}"
    attempt = 0
    retries_429 = 0
    last_failure: dict | None = None

    while attempt < MAX_ATTEMPTS:
        attempt += 1
        _acquire_slot()
        try:
            resp = requests.request(
                method, url, headers=_headers(), json=json_body, params=params,
                timeout=REQUEST_TIMEOUT,
            )
        except (requests.Timeout, requests.ConnectionError) as e:
            logger.warning(f"NimbusPost {method} {path} network error (attempt {attempt}/{MAX_ATTEMPTS}): {_short(e)}")
            last_failure = _fail("NETWORK", f"Could not reach NimbusPost: {type(e).__name__}",
                                 http_status=None, data=None, meta={}, body_snippet="")
            if attempt < MAX_ATTEMPTS:
                time.sleep(2 ** (attempt - 1))
            continue
        except Exception as e:  # defensive: the contract says we never raise
            logger.error(f"NimbusPost {method} {path} unexpected error: {_short(e)}")
            return _fail("NETWORK", f"Unexpected error calling NimbusPost: {type(e).__name__}",
                         http_status=None, data=None, meta={}, body_snippet="")

        status = resp.status_code
        text = resp.text or ""
        snippet = _short(text, BODY_SNIPPET_CHARS)
        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}
        meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
        request_id = meta.get("requestId")

        if 200 <= status < 300 and body.get("success", True) is not False:
            return {"ok": True, "http_status": status, "data": body.get("data"),
                    "meta": meta, "body_snippet": snippet}

        # ── failure ──
        err = body.get("error") if isinstance(body.get("error"), dict) else {}
        code = str(err.get("code") or f"HTTP_{status}")
        title = err.get("title") or ""
        detail = err.get("detail") or title or snippet or f"HTTP {status}"
        logger.warning(
            f"NimbusPost {method} {path} failed: http={status} code={code} "
            f"detail={_short(detail)} requestId={request_id}"
        )
        message = _short(f"{title}: {detail}" if title and detail != title else detail)
        failure = _fail(code, message, http_status=status, data=body.get("data"),
                        meta=meta, body_snippet=snippet)
        blob = f"{title} {detail}".lower()
        if "wallet" in blob or "insufficient" in blob or "balance" in blob:
            failure["wallet_low"] = True
            failure["error"] = _short(f"Wallet balance too low or wallet problem: {message}")
            logger.error(f"NimbusPost wallet problem on {method} {path}: {_short(detail)} requestId={request_id}")

        if status == 429 and retries_429 < MAX_429_RETRIES:
            retries_429 += 1
            attempt -= 1  # 429 does not consume a normal attempt
            wait = _retry_after_seconds(resp)
            logger.warning(f"NimbusPost rate limited ({path}); sleeping {wait:.0f}s (Retry-After)")
            time.sleep(wait)
            last_failure = failure
            continue

        if status >= 500:
            last_failure = failure
            if attempt < MAX_ATTEMPTS:
                time.sleep(2 ** (attempt - 1))
                continue
        if status in (401, 403) and sentry_sdk:
            try:
                sentry_sdk.capture_message(f"NimbusPost auth problem: {code} on {method} {path}", level="error")
            except Exception:
                pass
        return failure

    return last_failure or _fail("NETWORK", "NimbusPost request failed", http_status=None,
                                 data=None, meta={}, body_snippet="")


# ─── Small parsing helpers ──────────────────────────────────────────────────

def _find_key(obj, *keys, _depth: int = 0):
    """Depth-limited search for the first occurrence of any of `keys` in nested dicts/lists."""
    if _depth > 5:
        return None
    if isinstance(obj, dict):
        for k in keys:
            if k in obj and obj[k] not in (None, ""):
                return obj[k]
        for v in obj.values():
            found = _find_key(v, *keys, _depth=_depth + 1)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_key(v, *keys, _depth=_depth + 1)
            if found is not None:
                return found
    return None


def _get_path(obj, *path):
    cur = obj
    for p in path:
        if isinstance(cur, dict) and p in cur:
            cur = cur[p]
        else:
            return None
    return cur


def _first(obj, *paths):
    """First non-empty value among several candidate key paths (tuples)."""
    for path in paths:
        v = _get_path(obj, *path) if isinstance(path, tuple) else _get_path(obj, path)
        if v not in (None, ""):
            return v
    return None


def _items_of(data) -> list:
    """Normalise 'a list, or a dict wrapping a list' into a list of dicts."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("items", "results", "data", "webhooks", "warehouses", "orders", "subscriptions", "list"):
            v = data.get(key)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]
    return []


def _money(value) -> Decimal:
    d = Decimal(str(value).strip())
    if not d.is_finite():
        raise InvalidOperation("not finite")
    return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _num(d: Decimal) -> float:
    return float(d)


def _normalize_phone(raw) -> str | None:
    """Return a 10-digit Indian mobile number (no +91 / 0 / spaces / dashes) or None."""
    digits = re.sub(r"\D", "", "" if raw is None else str(raw))
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    elif len(digits) == 13 and digits.startswith("091"):
        digits = digits[3:]
    return digits if len(digits) == 10 else None


def _normalize_pincode(raw) -> str | None:
    digits = re.sub(r"\D", "", "" if raw is None else str(raw))
    return digits if len(digits) == 6 and not digits.startswith("0") else None


def _clean_text(value) -> str:
    return re.sub(r"\s+", " ", "" if value is None else str(value)).strip()


def _valid_email(value) -> str | None:
    v = _clean_text(value)
    return v if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v) else None


# ─── Shipments ──────────────────────────────────────────────────────────────

def _build_shipment_body(order: dict, shopkeeper: dict) -> tuple[dict | None, dict | None]:
    """Returns (body, None) or (None, failure_dict). Makes NO network call."""
    warehouse_id = _clean_text((shopkeeper or {}).get("nimbuspost_pickup_id"))
    has_status = "nimbuspost_warehouse_status" in (shopkeeper or {})
    wstatus = _clean_text((shopkeeper or {}).get("nimbuspost_warehouse_status")).lower()
    if wstatus == "needs_registration":
        return None, _fail("NO_WAREHOUSE", "Shop's address changed: register its NimbusPost pickup again "
                                           "(Admin > Shopkeepers) before this order can be shipped")
    if not warehouse_id:
        return None, _fail("NO_WAREHOUSE", "Shopkeeper has no NimbusPost pickup warehouse registered yet "
                                           "(Admin > Shopkeepers > Register NimbusPost pickup)")
    # Only when the caller supplies the status column: legacy v1 pickup ids (status NULL)
    # and incomplete/inactive warehouses are not bookable on v2.
    if has_status and wstatus != "active":
        return None, _fail("NO_WAREHOUSE",
                           "Shopkeeper's NimbusPost warehouse is not registered/active "
                           f"(status: {wstatus or 'not registered'})")

    order = order or {}
    name = _clean_text(order.get("customer_name"))
    if not name:
        return None, _fail("INVALID_INPUT", "customer_name is missing")
    phone = _normalize_phone(order.get("customer_phone"))
    if not phone:
        return None, _fail("INVALID_INPUT", "customer_phone must be a 10-digit Indian mobile number "
                                            f"(got: {_clean_text(order.get('customer_phone')) or 'empty'})")
    address = _clean_text(order.get("customer_address"))
    if not address:
        return None, _fail("INVALID_INPUT", "customer_address is missing")
    city = _clean_text(order.get("customer_city"))
    if not city:
        return None, _fail("INVALID_INPUT", "customer_city is missing")
    state = _clean_text(order.get("customer_state"))
    if not state:
        return None, _fail("INVALID_INPUT", "customer_state is missing")
    pincode = _normalize_pincode(order.get("customer_pincode"))
    if not pincode:
        return None, _fail("INVALID_INPUT", "customer_pincode must be a 6-digit pincode "
                                            f"(got: {_clean_text(order.get('customer_pincode')) or 'empty'})")
    product_name = _clean_text(order.get("product_name"))
    if not product_name:
        return None, _fail("INVALID_INPUT", "product_name is missing")
    order_ref = re.sub(r"[^A-Za-z0-9#-]", "", str(order.get("id") or ""))[:50]
    if not order_ref:
        return None, _fail("INVALID_INPUT", "order id is missing")

    try:
        our_price = _money(order.get("our_price"))
        delivery_fee = _money(order.get("delivery_fee") if order.get("delivery_fee") is not None else 0)
    except (InvalidOperation, ValueError, TypeError):
        return None, _fail("INVALID_INPUT", "our_price / delivery_fee are not valid numbers")
    if our_price <= 0:
        return None, _fail("INVALID_INPUT", "our_price must be greater than 0")
    if delivery_fee < 0:
        return None, _fail("INVALID_INPUT", "delivery_fee cannot be negative")

    # NimbusPost total = items(price * qty) + shipping_charges. delivery_fee already contains
    # the item-count and COD surcharges, so it goes in shipping_charges in full.
    order_total = our_price + delivery_fee
    is_cod = _clean_text(order.get("payment_type")).lower() == "cod"

    body: dict = {
        "order_number": order_ref,
        "order_type": "b2c",
        "payment_mode": "cod" if is_cod else "prepaid",
        "warehouse_id": warehouse_id,
        "shipping_address": {
            "name": name,
            "phone": int(phone),
            "address": address,
            "city": city,
            "state": state,
            "pincode": int(pincode),
        },
        "items": [{
            "name": product_name,
            "qty": 1,
            "price": _num(our_price),
            "sku": _clean_text(order.get("shopkeeper_code")) or "CLOVICAL",
        }],
        "package": {
            "weight": DEFAULT_WEIGHT_KG,
            "length": DEFAULT_LENGTH_CM,
            "width": DEFAULT_WIDTH_CM,
            "height": DEFAULT_HEIGHT_CM,
        },
        "org_charges": {"shipping_charges": _num(delivery_fee)},
    }
    email = _valid_email(order.get("customer_email"))
    if email:
        body["shipping_address"]["email"] = email
    if is_cod:
        # Same Decimal sum NimbusPost computes (items + shipping_charges): can never exceed it.
        body["order_collectable_amount"] = _num(order_total)
    return body, None


def _lookup_order_by_number(order_number: str) -> dict:
    """GET /v2/orders?order_number=... -> {'ok', 'order': {...}} (best effort parse)."""
    res = _request("GET", "/v2/orders", params={"order_number": order_number})
    if not res["ok"]:
        return res
    data = res.get("data")
    candidates = _items_of(data) or ([data] if isinstance(data, dict) else [])
    for cand in candidates:
        if str(_first(cand, "order_number", ("order", "order_number")) or "") in ("", order_number):
            return {"ok": True, "order": cand}
    return _fail("NOT_FOUND", f"Order {order_number} not found at NimbusPost")


def _parse_booking(data: dict) -> dict:
    data = data if isinstance(data, dict) else {}
    order_part = data.get("order") if isinstance(data.get("order"), dict) else {}
    booking = data.get("booking") if isinstance(data.get("booking"), dict) else {}
    price = booking.get("price") if isinstance(booking.get("price"), dict) else {}
    try:
        price_total = float(price.get("total") or 0)
    except (TypeError, ValueError):
        price_total = 0.0
    shipment_id = order_part.get("order_id") or booking.get("order_id")
    return {
        "awb": _clean_text(booking.get("awb")),
        "courier_name": _clean_text(booking.get("courier_name")),
        "shipment_id": str(shipment_id) if shipment_id not in (None, "") else "",
        "tracking_url": _clean_text(booking.get("tracking_url") or booking.get("tracking_short_url")),
        "edd": _clean_text(booking.get("edd")),
        "pickup_generated": booking.get("pickup_generated") is True,
        "price_total": price_total,
    }


def create_shipment(order: dict, shopkeeper: dict) -> dict:
    """
    Create + book in one call (POST /v2/shipments). Charges the NimbusPost wallet and
    requests a courier pickup. Never raises.
    Success: {"ok": True, awb, courier_name, shipment_id, tracking_url, edd,
              pickup_generated, price_total}
    """
    try:
        body, failure = _build_shipment_body(order, shopkeeper)
        if failure:
            logger.warning(f"NimbusPost create_shipment rejected locally for order {(order or {}).get('id')}: "
                           f"{failure['error_code']} - {failure['error']}")
            return failure

        res = _request("POST", "/v2/shipments", json_body=body)
        if res["ok"]:
            parsed = _parse_booking(res.get("data"))
            if not parsed["awb"] or not parsed["shipment_id"]:
                return _fail("NO_AWB", "NimbusPost accepted the order but returned no AWB / order_id",
                             shipment_id=parsed["shipment_id"])
            logger.info(f"NimbusPost shipment booked for order {body['order_number']}: AWB {parsed['awb']} "
                        f"via {parsed['courier_name'] or '?'}")
            return {"ok": True, **parsed}

        if res.get("error_code") == "CONFLICT":
            return _recover_existing_booking(body["order_number"])
        return _fail(res["error_code"], res["error"], http_status=res.get("http_status"),
                     **({"wallet_low": True} if res.get("wallet_low") else {}))
    except Exception as e:  # never raise
        logger.error(f"NimbusPost create_shipment crashed: {_short(e)}", exc_info=True)
        return _fail("INTERNAL", f"Unexpected error creating shipment: {type(e).__name__}")


def _recover_existing_booking(order_number: str) -> dict:
    logger.info(f"NimbusPost 409 for order_number {order_number}: already booked, recovering AWB")
    found = _lookup_order_by_number(order_number)
    if not found["ok"]:
        return _fail("CONFLICT", "Order already booked at NimbusPost but could not be looked up: "
                                 f"{found.get('error')}")
    cand = found["order"]
    awb = _clean_text(_find_key(cand, "awb", "awb_number", "awbNumber"))
    shipment_id = _clean_text(_first(cand, "order_id", ("order", "order_id"), "id"))
    if not awb or not shipment_id:
        return _fail("CONFLICT", "Order already booked at NimbusPost but its AWB could not be read "
                                 "(TODO: confirm GET /v2/orders response field names)")
    order_status = _clean_text(_find_key(cand, "order_status", "orderStatus")).lower()
    return {
        "ok": True,
        "awb": awb,
        "courier_name": _clean_text(_find_key(cand, "courier_name", "courierName")),
        "shipment_id": shipment_id,
        "tracking_url": _clean_text(_find_key(cand, "tracking_url", "trackingUrl", "tracking_short_url")),
        "edd": _clean_text(_find_key(cand, "edd")),
        "pickup_generated": order_status not in ("", "created", "booked"),
        "price_total": 0.0,
        "recovered": True,
    }


def schedule_pickup(shipment_id: str) -> dict:
    """POST /v2/shipments/pickup. {'ok', 'courier_scheduled'}; courier_scheduled False = declined."""
    try:
        sid = _clean_text(shipment_id)
        if not sid:
            return _fail("INVALID_INPUT", "shipment_id is required")
        res = _request("POST", "/v2/shipments/pickup", json_body={"order_id": sid})
        if not res["ok"]:
            return _fail(res["error_code"], res["error"])
        data = res.get("data")
        scheduled = _find_key(data, "courier_scheduled")
        internal = _find_key(data, "internal_pickup_id")
        if scheduled is False:
            logger.warning(f"NimbusPost pickup declined for order_id {sid} (internal_pickup_id={internal}); retry later")
        return {"ok": True, "courier_scheduled": scheduled is not False}
    except Exception as e:
        logger.error(f"NimbusPost schedule_pickup crashed: {_short(e)}", exc_info=True)
        return _fail("INTERNAL", f"Unexpected error scheduling pickup: {type(e).__name__}")


def get_label_pdf(shipment_id: str) -> dict:
    """POST /v2/shipments/labels then download the PDF at once (the link expires)."""
    try:
        sid = _clean_text(shipment_id)
        if not sid:
            return _fail("INVALID_INPUT", "shipment_id is required")
        res = _request("POST", "/v2/shipments/labels", json_body={"order_id": sid})
        if not res["ok"]:
            return _fail(res["error_code"], res["error"])
        url = _clean_text(_find_key(res.get("data"), "url"))
        if not url:
            return _fail("NO_LABEL_URL", "NimbusPost returned no label URL")

        last_err = "unknown"
        for attempt in range(1, 4):
            try:
                # Signed URL: plain GET, deliberately WITHOUT our API headers; URL never logged.
                r = requests.get(url, timeout=REQUEST_TIMEOUT)
                if r.status_code == 200 and (r.content or b"").startswith(b"%PDF"):
                    return {"ok": True, "pdf_bytes": r.content}
                if r.status_code == 200:
                    last_err = "downloaded file is not a PDF"
                else:
                    last_err = f"HTTP {r.status_code}"
            except requests.RequestException as e:
                last_err = type(e).__name__
            logger.warning(f"NimbusPost label download attempt {attempt}/3 failed for order_id {sid}: {last_err}")
            if attempt < 3:
                time.sleep(attempt)
        return _fail("LABEL_DOWNLOAD_FAILED", f"Could not download the label PDF: {last_err}")
    except Exception as e:
        logger.error(f"NimbusPost get_label_pdf crashed: {_short(e)}", exc_info=True)
        return _fail("INTERNAL", f"Unexpected error fetching label: {type(e).__name__}")


def cancel_shipment(awb: str, reason: str = "") -> dict:
    """POST /v2/shipments/cancel. Only possible before courier pickup; refunds the wallet."""
    try:
        a = _clean_text(awb)
        if not a:
            return _fail("INVALID_INPUT", "awb is required")
        res = _request("POST", "/v2/shipments/cancel",
                       json_body={"awb": a, "reason": _clean_text(reason) or "Cancelled by Clovical"})
        if not res["ok"]:
            return _fail(res["error_code"], res["error"])
        return {"ok": True}
    except Exception as e:
        logger.error(f"NimbusPost cancel_shipment crashed: {_short(e)}", exc_info=True)
        return _fail("INTERNAL", f"Unexpected error cancelling shipment: {type(e).__name__}")


# ─── Tracking ───────────────────────────────────────────────────────────────

def _parse_tracking_item(item: dict) -> dict:
    # Documented: orderStatus, latest.shipStatus, latest.statusCode, shipment.awb.
    # order_id / order_number / edd / location paths are not in the condensed reference, so
    # several plausible camelCase locations are tried. TODO: confirm against a real response.
    return {
        "awb": _clean_text(_first(item, ("shipment", "awb"), "awb", "awbNumber")),
        "order_id": _clean_text(_first(item, "orderId", ("order", "orderId"), ("shipment", "orderId"), "order_id")),
        "order_number": _clean_text(_first(item, "orderNumber", ("order", "orderNumber"),
                                           ("shipment", "orderNumber"), "order_number")),
        "order_status": _clean_text(_first(item, "orderStatus", "order_status")),
        "ship_status": _clean_text(_first(item, ("latest", "shipStatus"), "shipStatus")),
        "status_code": _clean_text(_first(item, ("latest", "statusCode"), "statusCode")),
        "edd": _clean_text(_first(item, "edd", ("shipment", "edd"), ("latest", "edd"))),
        "location": _clean_text(_first(item, ("latest", "location"))),
        "event_time": _clean_text(_first(item, ("latest", "eventTime"), ("latest", "event_time"))),
    }


def track_bulk(awbs: list) -> dict:
    """POST /v2/tracking/bulk in chunks of 100. {'ok', 'found': [...], 'not_found': [awb]}."""
    try:
        clean: list = []
        seen = set()
        for a in awbs or []:
            s = _clean_text(a)
            if s and s not in seen:
                seen.add(s)
                clean.append(s)
        found: list = []
        not_found: list = []
        for i in range(0, len(clean), TRACK_BULK_CHUNK):
            chunk = clean[i:i + TRACK_BULK_CHUNK]
            res = _request("POST", "/v2/tracking/bulk", json_body={"awbs": chunk})
            if not res["ok"]:
                return _fail(res["error_code"], res["error"], found=found, not_found=not_found)
            data = res.get("data") if isinstance(res.get("data"), dict) else {}
            for item in data.get("found") or []:
                if isinstance(item, dict):
                    found.append(_parse_tracking_item(item))
            for nf in data.get("notFound") or []:
                not_found.append(_clean_text(nf.get("awb") if isinstance(nf, dict) else nf))
        return {"ok": True, "found": found, "not_found": not_found}
    except Exception as e:
        logger.error(f"NimbusPost track_bulk crashed: {_short(e)}", exc_info=True)
        return _fail("INTERNAL", f"Unexpected error tracking shipments: {type(e).__name__}",
                     found=[], not_found=[])


def track_shipment(awb: str) -> dict | None:
    """Backward-compatible wrapper (old shape {status, location, timestamp} or None)."""
    res = track_bulk([awb])
    if not res.get("ok") or not res.get("found"):
        return None
    item = res["found"][0]
    return {
        "status": item.get("ship_status") or item.get("order_status") or "",
        "location": item.get("location") or "",
        "timestamp": item.get("event_time") or "",
    }


# ─── Wallet ─────────────────────────────────────────────────────────────────

def get_wallet_balance() -> dict:
    """GET /v2/wallet/balance. The API reports paise; this returns rupees."""
    try:
        res = _request("GET", "/v2/wallet/balance")
        if not res["ok"]:
            return _fail(res["error_code"], res["error"])
        raw = _find_key(res.get("data"), "usable_balance", "usableBalance")
        try:
            rupees = round(float(raw) / 100.0, 2)
        except (TypeError, ValueError):
            return _fail("BAD_RESPONSE", "Wallet response had no usable_balance")
        return {"ok": True, "usable_balance_rupees": rupees}
    except Exception as e:
        logger.error(f"NimbusPost get_wallet_balance crashed: {_short(e)}", exc_info=True)
        return _fail("INTERNAL", f"Unexpected error reading wallet: {type(e).__name__}")


# ─── Webhooks ───────────────────────────────────────────────────────────────

def list_webhooks() -> dict:
    """GET /v2/webhooks -> {'ok', 'webhooks': [...]}."""
    try:
        res = _request("GET", "/v2/webhooks")
        if not res["ok"]:
            return _fail(res["error_code"], res["error"])
        return {"ok": True, "webhooks": _items_of(res.get("data"))}
    except Exception as e:
        logger.error(f"NimbusPost list_webhooks crashed: {_short(e)}", exc_info=True)
        return _fail("INTERNAL", f"Unexpected error listing webhooks: {type(e).__name__}")


def register_webhook(url: str, secret: str) -> dict:
    """Find-or-create a webhook subscription for `url`. {'ok', 'created', 'id'}."""
    try:
        target = _clean_text(url)
        if not target.lower().startswith("https://"):
            return _fail("INVALID_INPUT", "Webhook url must be a public https URL")
        if not (16 <= len(secret or "") <= 128):
            return _fail("INVALID_INPUT", "Webhook secret must be 16-128 characters")

        existing = list_webhooks()
        if not existing["ok"]:
            return existing
        for hook in existing["webhooks"]:
            if _clean_text(hook.get("url")).rstrip("/") == target.rstrip("/"):
                return {"ok": True, "created": False,
                        "id": _clean_text(_first(hook, "id", "webhook_id", "webhookId", "_id"))}

        res = _request("POST", "/v2/webhooks", json_body={
            "name": "Clovical shipment updates",
            "url": target,
            "events": ["tracking.updated", "order.updated"],
            "secret": secret,
            "payloadFormat": "v2",
        })
        if not res["ok"]:
            return _fail(res["error_code"], res["error"])
        data = res.get("data")
        new_id = _first(data if isinstance(data, dict) else {}, "id", "webhook_id", "webhookId", "_id") \
            or _find_key(data, "id")
        return {"ok": True, "created": True, "id": _clean_text(new_id)}
    except Exception as e:
        logger.error(f"NimbusPost register_webhook crashed: {_short(e)}", exc_info=True)
        return _fail("INTERNAL", f"Unexpected error registering webhook: {type(e).__name__}")


def verify_webhook_signature(raw_body: bytes, signature_header: str) -> bool:
    """
    Header is "sha256=<lowercase hex>": HMAC-SHA256 of the RAW body keyed with
    NIMBUSPOST_WEBHOOK_SECRET. Returns False (never raises) on any problem.
    """
    try:
        secret = _webhook_secret()
        header = (signature_header or "").strip()
        if not secret or not header or raw_body is None:
            return False
        if isinstance(raw_body, str):
            raw_body = raw_body.encode("utf-8")
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected.encode("utf-8"), header.lower().encode("utf-8"))
    except Exception:
        return False


# ─── Warehouses ─────────────────────────────────────────────────────────────

def send_warehouse_otp(phone, purpose: str = "pickup") -> dict:
    try:
        p = _normalize_phone(phone)
        if not p:
            return _fail("INVALID_INPUT", "Contact phone must be a 10-digit mobile number")
        if purpose not in ("pickup", "rto"):
            return _fail("INVALID_INPUT", "purpose must be 'pickup' or 'rto'")
        res = _request("POST", "/v2/warehouses/otp/send", json_body={"phone": int(p), "purpose": purpose})
        if not res["ok"]:
            return _fail(res["error_code"], res["error"])
        return {"ok": True}
    except Exception as e:
        logger.error(f"NimbusPost send_warehouse_otp crashed: {_short(e)}", exc_info=True)
        return _fail("INTERNAL", f"Unexpected error sending OTP: {type(e).__name__}")


def verify_warehouse_otp(phone, otp, purpose: str = "pickup") -> dict:
    try:
        p = _normalize_phone(phone)
        if not p:
            return _fail("INVALID_INPUT", "Contact phone must be a 10-digit mobile number")
        code = re.sub(r"\s", "", "" if otp is None else str(otp))
        if not code:
            return _fail("INVALID_INPUT", "OTP is required")
        if purpose not in ("pickup", "rto"):
            return _fail("INVALID_INPUT", "purpose must be 'pickup' or 'rto'")
        res = _request("POST", "/v2/warehouses/otp/verify",
                       json_body={"phone": int(p), "otp": code, "purpose": purpose})
        if not res["ok"]:
            return _fail(res["error_code"], res["error"])
        data = res.get("data")
        verified = _find_key(data, "verified")
        vid = _clean_text(_find_key(data, "verification_id", "verificationId"))
        if verified is False or not vid:
            return _fail("OTP_INVALID", "OTP was not accepted by NimbusPost")
        return {"ok": True, "verification_id": vid}
    except Exception as e:
        logger.error(f"NimbusPost verify_warehouse_otp crashed: {_short(e)}", exc_info=True)
        return _fail("INTERNAL", f"Unexpected error verifying OTP: {type(e).__name__}")


def warehouse_name(shopkeeper: dict) -> str:
    """
    cl-<shopkeeper id>-<shop_name>-<6 hex of md5(lowercased address+pincode+city)>, max 50 chars.
    NimbusPost find-or-creates warehouses BY NAME, so the address hash makes a changed
    address produce a NEW name (and therefore a new warehouse) instead of silently
    returning the old address. When trimming, only the shop name is shortened; the id
    and hash parts stay intact.
    """
    sk = shopkeeper or {}
    addr_key = "".join(_clean_text(sk.get(k)) for k in ("address", "pincode", "city")).lower()
    digest = hashlib.md5(addr_key.encode("utf-8")).hexdigest()[:6]  # naming only, not security
    head = f"cl-{_clean_text(sk.get('id'))}-"
    tail = f"-{digest}"
    room = max(50 - len(head) - len(tail), 0)
    shop = _clean_text(sk.get("shop_name"))[:room].rstrip()
    return f"{head}{shop}{tail}"


RTO_OTP_REQUIRED_MESSAGE = (
    "A return (RTO) OTP is required: NimbusPost needs the return contact's phone verified "
    "with purpose 'rto' as well as 'pickup'. Send the OTPs again and enter both codes."
)


def create_warehouse(shopkeeper: dict, verification_id: str, rto_verification_id: str | None = None) -> dict:
    """
    Find-or-create (by name) the shopkeeper's pickup warehouse. Returns
    {'ok', 'warehouse_id', 'created', 'status'}.

    RTO (return) rule from the spec: a warehouse needs EITHER rto_warehouse_id (reuse an
    existing warehouse) OR rto_name + rto_address + rto_contact_person whose phone is
    OTP-verified with purpose "rto". This business has NO central warehouse (every shop is
    its own pickup location), so reusing a warehouse id is not an option: returns go back
    to the SAME address with the SAME contact, which the spec allows only when that contact
    is verified a second time with purpose "rto" (`rto_verification_id`). Without it,
    creation fails with RTO_OTP_REQUIRED instead of guessing.
    TODO: this costs the admin one extra code per shop (two SMS to the same phone). Confirm
    on the first real registration that NimbusPost accepts rto_name equal to the warehouse
    name (assumed: it then points the return at the same warehouse).
    """
    try:
        sk = shopkeeper or {}
        vid = _clean_text(verification_id)
        if not vid:
            return _fail("INVALID_INPUT", "verification_id is required (verify the OTP first)")
        phone = _normalize_phone(sk.get("contact"))
        if not phone:
            return _fail("INVALID_INPUT", "Shopkeeper contact must be a 10-digit mobile number")
        person = _clean_text(sk.get("shopkeeper_name"))
        address = _clean_text(sk.get("address"))
        city = _clean_text(sk.get("city"))
        state = _clean_text(sk.get("state"))
        pincode = _normalize_pincode(sk.get("pincode"))
        missing = [label for label, ok in (("shopkeeper name", person), ("address", address), ("city", city),
                                           ("state", state), ("6-digit pincode", pincode)) if not ok]
        if missing:
            return _fail("INVALID_INPUT", "Shopkeeper is missing: " + ", ".join(missing))
        rto_vid = _clean_text(rto_verification_id)
        if not rto_vid:
            return _fail("RTO_OTP_REQUIRED", RTO_OTP_REQUIRED_MESSAGE)

        name = warehouse_name(sk)
        addr = {"address": address, "pincode": int(pincode), "city": city, "state": state}
        res = _request("POST", "/v2/warehouses", json_body={
            "name": name,
            "address": dict(addr),
            "contact_person": {"name": person, "phone": int(phone), "phone_verified": True,
                               "verification_id": vid},
            "rto_name": name,
            "rto_address": dict(addr),
            "rto_contact_person": {"name": person, "phone": int(phone), "phone_verified": True,
                                   "verification_id": rto_vid},
        })
        if not res["ok"]:
            return _fail(res["error_code"], res["error"])

        data = res.get("data")
        wh = data.get("warehouse") if isinstance(data, dict) and isinstance(data.get("warehouse"), dict) else data
        wh = wh if isinstance(wh, dict) else {}
        created = _find_key(data, "created")
        wid = _clean_text(wh.get("warehouse_id") or _find_key(data, "warehouse_id"))
        status = _clean_text(wh.get("status") or _find_key(data, "status")).lower()
        if not wid or not status:
            # Response shape is not fully specified in the reference: fall back to the list.
            listed = _find_warehouse_by_name(name)
            if listed:
                wid = wid or _clean_text(listed.get("warehouse_id"))
                status = status or _clean_text(listed.get("status")).lower()
        if not wid:
            return _fail("BAD_RESPONSE", "NimbusPost created the warehouse but returned no warehouse_id")
        return {"ok": True, "warehouse_id": wid, "created": True if created is None else bool(created),
                "status": status or "unknown"}
    except Exception as e:
        logger.error(f"NimbusPost create_warehouse crashed: {_short(e)}", exc_info=True)
        return _fail("INTERNAL", f"Unexpected error creating warehouse: {type(e).__name__}")


def _find_warehouse_by_name(name: str) -> dict | None:
    res = _request("GET", "/v2/warehouses")
    if not res["ok"]:
        return None
    for wh in _items_of(res.get("data")):
        if _clean_text(wh.get("name")).lower() == name.lower():
            return wh
    return None


# ─── Diagnostics ────────────────────────────────────────────────────────────

def diagnose() -> dict:
    """Step-by-step health check. Never contains secrets."""
    out: dict = {
        "config": {
            "api_key_set": bool(_api_key()),
            "api_secret_set": bool(_api_secret()),
            "webhook_secret_set": bool(_webhook_secret()),
            "base_url": _base_url(),
        },
        "ok": False,
    }
    if not is_configured():
        out["error_code"] = "NOT_CONFIGURED"
        out["error"] = "NIMBUSPOST_API_KEY and/or NIMBUSPOST_API_SECRET are not set"
        return out
    try:
        for key, path in (("couriers", "/v2/couriers"), ("wallet", "/v2/wallet/balance"),
                          ("warehouses", "/v2/warehouses")):
            res = _request("GET", path)
            out[key] = {
                "ok": res["ok"],
                "http_status": res.get("http_status"),
                "error_code": res.get("error_code"),
                "body": _short(res.get("body_snippet"), BODY_SNIPPET_CHARS),
            }
        out["ok"] = all(out[k]["ok"] for k in ("couriers", "wallet", "warehouses"))
    except Exception as e:
        out["error_code"] = "INTERNAL"
        out["error"] = f"Diagnose crashed: {type(e).__name__}"
    return out


# ─── Backward-compatible wrappers ───────────────────────────────────────────

def get_couriers() -> dict:
    """Old-style diagnostic used by routers/admin.py's test-connection endpoint."""
    res = _request("GET", "/v2/couriers")
    out = {"ok": res["ok"], "http_status": res.get("http_status")}
    if res["ok"]:
        out["courier_count"] = len(_items_of(res.get("data")))
    else:
        out["error_code"] = res.get("error_code")
        out["error"] = res.get("error")
    return out