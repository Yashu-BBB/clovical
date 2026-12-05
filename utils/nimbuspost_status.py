"""
NimbusPost status mapping + forward-only rules. PURE functions: no I/O, no
imports from the rest of the app, so everything here is unit-testable
(tests/test_nimbuspost_status.py).

Vocabulary
----------
* order_status  - NimbusPost's order lifecycle words (created, booked,
                  in_transit, ndr, delivered, rto_initiated, ...). This is
                  what we store in orders.nimbuspost_status.
* scan status   - the words in a tracking.updated webhook "status"
                  ("picked", "in transit", "rad", "exception", ...).
* status_code   - the short scan code in the webhook (PKD, IT, RAD, OFD, DL,
                  EX, RT, RT-IT, ...).

We ALWAYS map on status / status_code, NEVER on courier remark text
(the webhook "message" is only used as the NDR reason to show the admin).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

UNKNOWN = "unknown"

# Final NimbusPost statuses: they never change again for that AWB.
FINAL_STATUSES = frozenset({
    "delivered",
    "rto_delivered", "rto_acknowledged", "rto_lost", "rto_damaged",
    "cancelled", "lost", "damaged",
})

# Statuses a cancelled-then-rebooked order can legitimately go through again
# (cancel -> book again gives the order a fresh AWB and it starts over).
REBOOK_STATUSES = frozenset({"created", "booked", "pickup_scheduled"})

# ─── Normalisation tables ───────────────────────────────────────────────────

# status_code (webhook / tracking latest.statusCode) -> order_status.
# UNK is deliberately absent: it carries no information.
CODE_TO_STATUS = {
    "PP": "pickup_pending",
    "PKD": "pickup_completed",
    "PF": "pickup_failed",
    "PEX": "pickup_exception",
    "IT": "in_transit",
    "RAD": "reached_at_destination",
    "OFD": "out_for_delivery",
    "DL": "delivered",
    "EX": "ndr",
    "RT": "rto_initiated",
    "RT-IT": "rto_in_transit",
    "RT-OFD": "rto_out_for_delivery",
    "RT-UD": "rto_undelivered",
    "RT-DL": "rto_delivered",
    "CAN": "cancelled",
    "DG": "damaged",
    "LT": "lost",
}

# Scan-status words (webhook "status") -> order_status. Keys are the
# canonical lowercase, space-separated form (see _word_key).
SCAN_WORD_TO_STATUS = {
    "pending pickup": "pickup_pending",
    "picked": "pickup_completed",
    "pickup failed": "pickup_failed",
    "pickup exception": "pickup_exception",
    "in transit": "in_transit",
    "rad": "reached_at_destination",
    "out for delivery": "out_for_delivery",
    "delivered": "delivered",
    # A failed delivery attempt. (NimbusPost also has an *order* status called
    # "exception"; both are store-only for us, so we treat them the same.)
    "exception": "ndr",
    "rto initiated": "rto_initiated",
    "rto in transit": "rto_in_transit",
    "rto out for delivery": "rto_out_for_delivery",
    "rto ud": "rto_undelivered",
    "rto delivered": "rto_delivered",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "damaged": "damaged",
    "lost": "lost",
}

# Every order_status value NimbusPost documents (tracking API "orderStatus").
ORDER_STATUSES = frozenset({
    "created", "booked", "pickup_scheduled", "pickup_rescheduled",
    "out_for_pickup", "pickup_pending", "pickup_failed", "pickup_exception",
    "pickup_completed", "in_transit", "reached_at_destination",
    "out_for_delivery", "ndr", "exception", "delivered",
    "rto_initiated", "rto_in_transit", "rto_out_for_delivery",
    "rto_undelivered", "rto_delivered", "rto_acknowledged", "rto_lost",
    "rto_damaged", "cancelled", "cancellation_requested", "lost", "damaged",
})

# order_status values that need an extra alias in the word table (the order
# vocabulary word differs from the scan vocabulary word).
_ORDER_STATUS_ALIASES = {
    "exception": "ndr",
    "reached at destination": "reached_at_destination",
}


def _word_key(value) -> str:
    """'In_Transit' / 'in-transit' / ' in  transit ' -> 'in transit'."""
    return re.sub(r"[\s_\-]+", " ", str(value or "").strip().lower())


def _code_key(value) -> str:
    """'rt_it' / 'RT IT' / 'rt-it' -> 'RT-IT'."""
    return re.sub(r"[\s_]+", "-", str(value or "").strip().upper())


# Word key -> order_status for the vocabulary words too ("in transit" and
# "in_transit" normalise to the same key).
_WORD_TABLE = {**{_word_key(s): s for s in ORDER_STATUSES}, **SCAN_WORD_TO_STATUS}
_WORD_TABLE.update({_word_key(k): v for k, v in _ORDER_STATUS_ALIASES.items()})


def normalize_status(status=None, status_code=None) -> str:
    """
    Turns EITHER form into the order_status vocabulary. Returns UNKNOWN when
    nothing recognisable is given (callers must then change nothing).

    * Webhook form:      normalize_status("delivered", "DL"), ("exception", "EX")
    * Tracking-API form: normalize_status("in_transit")  (orderStatus words)

    status_code wins when it is a known code (it is the least ambiguous);
    otherwise the words are used. "UNK" / unrecognised input -> UNKNOWN.
    """
    code = CODE_TO_STATUS.get(_code_key(status_code))
    if code:
        return code
    word = _WORD_TABLE.get(_word_key(status))
    if word:
        return word
    return UNKNOWN


# ─── Ranking (forward-only) ────────────────────────────────────────────────

# Higher = further along. Equal ranks may replace each other (e.g.
# pickup_failed -> pickup_pending, ndr <-> out_for_delivery on a re-attempt).
STATUS_RANK = {
    "created": 0,
    "booked": 1,
    "pickup_scheduled": 2,
    "pickup_rescheduled": 3,
    "out_for_pickup": 3,
    "pickup_pending": 3,
    "pickup_failed": 3,
    "pickup_exception": 3,
    "pickup_completed": 4,
    "in_transit": 5,
    "reached_at_destination": 6,
    "out_for_delivery": 7,
    "ndr": 7,
    "exception": 7,
    "rto_initiated": 20,
    "rto_in_transit": 21,
    "rto_out_for_delivery": 22,
    "rto_undelivered": 22,
    "rto_delivered": 30,
    "rto_acknowledged": 31,
    "rto_lost": 31,
    "rto_damaged": 31,
    "cancellation_requested": 85,
    "cancelled": 90,
    "lost": 91,
    "damaged": 91,
    "delivered": 100,
}


def is_final(status) -> bool:
    return _word_key(status).replace(" ", "_") in FINAL_STATUSES


def rank(status) -> int:
    """Rank of a status; -1 for None / unknown (anything beats 'no status')."""
    return STATUS_RANK.get(_word_key(status).replace(" ", "_"), -1)


# ─── Actions ───────────────────────────────────────────────────────────────

SHIPPED_STATUSES = frozenset({
    "pickup_completed", "in_transit", "reached_at_destination", "out_for_delivery",
})


def action_for(status) -> str | None:
    """'shipped' / 'delivered' / None. Everything else is store-only."""
    s = _word_key(status).replace(" ", "_")
    if s == "delivered":
        return "delivered"
    if s in SHIPPED_STATUSES:
        return "shipped"
    return None


# Readable labels for logs / API consumers (the admin template carries its own
# copy of this table for rendering).
STATUS_LABELS = {
    "created": "Created",
    "booked": "Booked",
    "pickup_scheduled": "Pickup scheduled",
    "pickup_rescheduled": "Pickup rescheduled",
    "out_for_pickup": "Out for pickup",
    "pickup_pending": "Pickup pending",
    "pickup_failed": "Pickup failed",
    "pickup_exception": "Pickup exception",
    "pickup_completed": "Picked up",
    "in_transit": "In transit",
    "reached_at_destination": "Reached destination hub",
    "out_for_delivery": "Out for delivery",
    "ndr": "Delivery failed (NDR)",
    "exception": "Exception",
    "delivered": "Delivered",
    "rto_initiated": "RTO initiated",
    "rto_in_transit": "RTO in transit",
    "rto_out_for_delivery": "RTO out for delivery",
    "rto_undelivered": "RTO undelivered",
    "rto_delivered": "RTO delivered",
    "rto_acknowledged": "RTO acknowledged",
    "rto_lost": "RTO lost",
    "rto_damaged": "RTO damaged",
    "cancelled": "Cancelled",
    "cancellation_requested": "Cancellation requested",
    "lost": "Lost",
    "damaged": "Damaged",
}


def status_label(status) -> str:
    key = _word_key(status).replace(" ", "_")
    return STATUS_LABELS.get(key) or (str(status) if status else "")


# ─── Forward-only decision ─────────────────────────────────────────────────

@dataclass(frozen=True)
class Decision:
    store: bool    # write the new status to orders.nimbuspost_status?
    reason: str    # short text for the logs


def decide_transition(current, new) -> Decision:
    """
    Should `new` replace the stored `current` nimbuspost_status?

    * unknown / empty new status      -> no (log only)
    * nothing stored yet              -> yes
    * same status again               -> no (idempotent) - except a repeated
                                         ndr, which is a new delivery attempt
    * current is FINAL                -> no (a late event never reopens it), with
                                         one exception: a cancelled order that was
                                         rebooked starts over (created/booked/...)
    * new ranks below current         -> no (late / out-of-order event)
    * otherwise                       -> yes
    """
    new_key = _word_key(new).replace(" ", "_")
    cur_key = _word_key(current).replace(" ", "_")

    if not new_key or new_key == UNKNOWN or new_key not in STATUS_RANK:
        return Decision(False, "unknown status")
    if not cur_key:
        return Decision(True, "first status")
    if new_key == cur_key:
        if new_key == "ndr":
            return Decision(True, "new delivery attempt failed")
        return Decision(False, "same status (repeat)")
    if cur_key in FINAL_STATUSES:
        if cur_key == "cancelled" and new_key in REBOOK_STATUSES:
            return Decision(True, "rebooked after cancellation")
        return Decision(False, f"current status {cur_key} is final")
    if STATUS_RANK.get(cur_key, -1) > STATUS_RANK[new_key]:
        return Decision(False, f"late event ({new_key} is behind {cur_key})")
    return Decision(True, "forward move")


@dataclass(frozen=True)
class Plan:
    store: bool                    # update nimbuspost_status (+ updated_at)
    new_status: str                # normalised new status
    action: str | None             # "shipped" / "delivered" / None
    set_shipping_cancelled: bool   # also set orders.shipping_status = "cancelled"
    ndr_reason: str | None         # text for orders.nimbuspost_ndr_reason, if any
    reason: str                    # why (for logs)


def plan_update(current, new, message: str | None = None) -> Plan:
    """
    Everything the apply step needs to know, from pure inputs.

    `action` is also returned for a REPEAT of the same action status: the
    mark_order_* functions are idempotent, so repeating the call is a free
    way to heal an earlier attempt that failed. It is never returned for a
    late/out-of-order event.
    """
    new_key = _word_key(new).replace(" ", "_") or UNKNOWN
    d = decide_transition(current, new_key)
    is_repeat = _word_key(current).replace(" ", "_") == new_key and new_key != UNKNOWN

    action = action_for(new_key) if (d.store or is_repeat) else None
    reason_text = None
    if d.store and new_key == "ndr":
        reason_text = (message or "").strip() or None

    return Plan(
        store=d.store,
        new_status=new_key,
        action=action,
        set_shipping_cancelled=bool(d.store and new_key == "cancelled"),
        ndr_reason=reason_text,
        reason=d.reason,
    )