"""Fulfillment pipeline for Stripe → Duffel bookings.

Runs from the Stripe webhook. All state transitions are guarded by
- the `stripe_events/{event_id}` document, which is created atomically
  (Firestore `.create()` fails if it already exists) and provides
  event-level idempotency;
- the booking's `status` field, checked before we ever hit Duffel, which
  prevents duplicate Duffel orders even if Stripe re-delivers with a new
  event id.

A confirmed flight booking is written ONLY after Duffel returns 201 with
an order id and booking reference.

Every handled event is also mirrored to the payment record
`bookings/{id}/payments/{payment_intent_id}` (see booking_records), so the
booking's payment history stays in sync with Stripe.

Webhooks are not the only path. `reconcile_booking` (run when a booking is
read and by the background watchdog) asks Stripe directly, so a missed or
rejected webhook can't leave a paid booking pending. It also enforces the
booking timeline (`BOOKING_CONFIRMATION_TIMEOUT_SECONDS`):
- a submitted payment Stripe hasn't settled in time is cancelled
  (`canceled`, failure_reason `payment_confirmation_timeout`); if it succeeds
  anyway, it is refunded;
- an airline booking still `fulfilling` in time fails and is refunded.
Only one path may fulfill a payment: `fulfillment_claims/{payment_intent_id}`
is created atomically before the Duffel order is attempted.
"""
from datetime import datetime, timezone
from typing import Any, Optional

from google.api_core.exceptions import AlreadyExists

from app.core.config import settings
from app.core.logging import get_logger
from app.models.booking import normalize_phone_e164
from app.services.booking_records import (
    PARTIALLY_REFUNDED,
    REFUNDED,
    find_booking_id_by_payment_intent,
    record_payment,
)
from app.services.duffel_service import (
    DuffelOfferNotFoundError,
    DuffelServiceError,
)
from app.services.itinerary import extract_itinerary, extract_order_details
from app.services.stripe_service import StripeServiceError

logger = get_logger(__name__)


# Booking status vocabulary used by this module and by the tests.
STATUS_DRAFT              = "draft_awaiting_payment"
STATUS_PAYMENT_RECEIVED   = "payment_received"
STATUS_FULFILLING         = "fulfilling"
STATUS_CONFIRMED          = "confirmed"
STATUS_PAYMENT_FAILED     = "payment_failed"
STATUS_CANCELED           = "canceled"
STATUS_FAILED_REFUNDING   = "failed_refunding"
STATUS_REFUNDED           = "refunded"

# failure_reason values set by the booking timeline.
REASON_PAYMENT_TIMEOUT     = "payment_confirmation_timeout"
REASON_FULFILLMENT_TIMEOUT = "fulfillment_timeout"
REASON_PAID_AFTER_CANCEL   = "paid_after_cancel"

FULFILLMENT_CLAIMS = "fulfillment_claims"

# PaymentIntent statuses meaning the customer submitted a payment Stripe hasn't settled.
_SUBMITTED_INTENT_STATUSES = {
    "processing", "requires_action", "requires_confirmation", "requires_capture",
}
# A declined card leaves the PaymentIntent open, so the customer can retry on
# the same intent; a later success must still be fulfilled.
_PROCEED_STATUSES = {STATUS_DRAFT, STATUS_PAYMENT_RECEIVED, STATUS_PAYMENT_FAILED}
# Statuses a payment_failed event may overwrite (never terminal / in-flight ones).
_FAILABLE_STATUSES = {STATUS_DRAFT, STATUS_PAYMENT_RECEIVED, STATUS_PAYMENT_FAILED}

_INTENT_EVENT_STATUS = {
    "payment_intent.succeeded":      "succeeded",
    "payment_intent.payment_failed": "payment_failed",
    "payment_intent.canceled":       "canceled",
    "payment_intent.processing":     "processing",
    "payment_intent.requires_action": "requires_action",
}
_REFUND_EVENTS = {"refund.created", "refund.updated", "refund.failed", "charge.refund.updated"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _timed_out(iso_ts: Optional[str]) -> bool:
    """True once `iso_ts` is older than the booking confirmation timeout."""
    if not iso_ts:
        return False
    try:
        ts = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
    except ValueError:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - ts).total_seconds()
    return age >= settings.BOOKING_CONFIRMATION_TIMEOUT_SECONDS


def _get(obj: Any, key: str, default=None):
    """Access .attr or [key] from a Stripe Event / dict interchangeably.

    stripe-python 15+ wraps webhook payloads in StripeObject, which is NOT a
    dict subclass and does not expose a .get() method. Prefer bracket access
    for dict-likes and attribute access for everything else.
    """
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    try:
        return obj[key]
    except (KeyError, TypeError):
        pass
    return getattr(obj, key, default)


def _extract_booking_id(stripe_object: Any) -> Optional[str]:
    md = _get(stripe_object, "metadata")
    if md is None:
        return None
    return _get(md, "flizen_booking_id")


def _map_gender(g: Optional[str]) -> str:
    if not g:
        return "u"
    g = g.strip().lower()
    if g in ("m", "male"):   return "m"
    if g in ("f", "female"): return "f"
    return "u"


def _derive_title(g: Optional[str]) -> str:
    return "mr" if _map_gender(g) == "m" else "ms"


def _build_duffel_passengers(offer: dict, stored_passengers: list, contact: dict) -> list:
    offer_pax = offer.get("passengers") or []
    result = []
    for stored, op in zip(stored_passengers, offer_pax):
        result.append({
            "id":            op.get("id"),
            "given_name":    stored.get("given_name"),
            "family_name":   stored.get("family_name"),
            "born_on":       stored.get("born_on"),
            "gender":        _map_gender(stored.get("gender")),
            "title":         _derive_title(stored.get("gender")),
            "email":         (contact or {}).get("email"),
            "phone_number":  normalize_phone_e164((contact or {}).get("phone")),
        })
    return result


def _acquire_event_lock(db, event_id: str, event_type: str) -> bool:
    """Atomic-ish idempotency lock via document.create().

    Returns True if we won the lock; False if the event was already processed.
    """
    ref = db.collection("stripe_events").document(event_id)
    try:
        ref.create({
            "id":         event_id,
            "type":       event_type,
            "received_at": _now(),
        })
        return True
    except Exception:
        # AlreadyExists (real Firestore) or our fake's equivalent.
        return False


def _claim_fulfillment(db, booking_id: str, payment_intent_id: Optional[str]) -> bool:
    """Atomically claim the right to fulfill one payment.

    The webhook, a status poll, and the watchdog may all see the same
    succeeded payment; only the winner creates the Duffel order. Errors other
    than AlreadyExists propagate so the caller retries later instead of
    treating the payment as handled.
    """
    ref = db.collection(FULFILLMENT_CLAIMS).document(payment_intent_id or booking_id)
    try:
        ref.create({
            "booking_id":        booking_id,
            "payment_intent_id": payment_intent_id,
            "claimed_at":        _now(),
        })
        return True
    except AlreadyExists:
        return False


def _claimed_at(db, booking_id: str, payment_intent_id: Optional[str]) -> Optional[str]:
    snap = db.collection(FULFILLMENT_CLAIMS).document(payment_intent_id or booking_id).get()
    return (snap.to_dict() or {}).get("claimed_at") if snap.exists else None


async def process_event(event: Any, *, db, duffel_svc, stripe_svc) -> dict:
    event_id   = _get(event, "id")
    event_type = _get(event, "type")
    data       = _get(event, "data") or {}
    obj        = _get(data, "object") or {}

    if not event_id or not event_type:
        return {"status": "malformed_event"}

    if not _acquire_event_lock(db, event_id, event_type):
        logger.info("Duplicate webhook event event_id=%s", event_id)
        return {"status": "duplicate"}

    booking_id = _extract_booking_id(obj)
    if not booking_id:
        # Refunds made outside our code (e.g. Stripe dashboard) carry no
        # metadata; resolve them through the PaymentIntent instead.
        booking_id = find_booking_id_by_payment_intent(db, _get(obj, "payment_intent"))
    if not booking_id:
        logger.warning(
            "Webhook event has no booking metadata event_id=%s type=%s",
            event_id, event_type,
        )
        return {"status": "no_booking"}

    booking_ref = db.collection("bookings").document(booking_id)
    snap = booking_ref.get()
    if not snap.exists:
        return {"status": "booking_not_found"}
    booking = snap.to_dict() or {}
    booking["booking_id"] = booking.get("booking_id") or booking_id

    if event_type in _INTENT_EVENT_STATUS:
        _sync_intent_record(db, booking, obj, _INTENT_EVENT_STATUS[event_type])

    if event_type == "payment_intent.succeeded":
        return await _handle_pi_succeeded(db, booking, booking_ref, obj, duffel_svc, stripe_svc)
    if event_type == "payment_intent.payment_failed":
        return _handle_pi_failed(booking, booking_ref)
    if event_type == "payment_intent.canceled":
        return _handle_pi_canceled(booking, booking_ref)
    if event_type == "charge.refunded":
        return _handle_charge_refunded(db, booking, booking_ref, obj)
    if event_type in _REFUND_EVENTS:
        return _handle_refund_event(db, booking, booking_ref, obj)

    return {"status": "unhandled_event_type", "event_type": event_type}


def _sync_intent_record(db, booking: dict, intent: Any, status: str) -> None:
    error = _get(intent, "last_payment_error") or {}
    currency = _get(intent, "currency")
    record_payment(
        db,
        booking_id=booking.get("booking_id"),
        payment_intent_id=_get(intent, "id"),
        uid=booking.get("uid"),
        status=status,
        amount_minor=_get(intent, "amount"),
        currency=currency.upper() if isinstance(currency, str) else None,
        failure_code=(_get(error, "decline_code") or _get(error, "code")) if status == "payment_failed" else None,
    )


async def _handle_pi_succeeded(db, booking, booking_ref, obj, duffel_svc, stripe_svc) -> dict:
    current = booking.get("status")
    if current == STATUS_CANCELED and not booking.get("refund_state"):
        # Paid after the booking was cancelled (e.g. the payment timed out):
        # there is no booking to fulfil, so the money goes back.
        booking_ref.set({"payment_cancel_pending": False}, merge=True)
        return await _mark_failed_and_refund(
            db, booking, booking_ref, stripe_svc, reason=REASON_PAID_AFTER_CANCEL,
        )
    if current not in _PROCEED_STATUSES:
        # Something already advanced the booking (fulfilling/confirmed/failed).
        # Do NOT re-attempt Duffel order creation.
        logger.info(
            "PI succeeded but booking status=%s — not re-fulfilling booking_id=%s",
            current, booking.get("booking_id"),
        )
        return {"status": "already_advanced", "current_status": current}

    if not _claim_fulfillment(
        db, booking.get("booking_id"), _get(obj, "id") or booking.get("payment_intent_id"),
    ):
        logger.info(
            "Fulfillment already claimed booking_id=%s", booking.get("booking_id"),
        )
        return {"status": "already_claimed"}

    # Transition to fulfilling so later events see the booking as in progress.
    booking_ref.set({
        "status":            STATUS_FULFILLING,
        "payment_status":    "succeeded",
        "stripe_charge_id":  _get(obj, "latest_charge"),
        "payment_received_at": _now(),
        "updated_at":        _now(),
    }, merge=True)

    offer_id = booking.get("offer_id")
    if not offer_id:
        return await _mark_failed_and_refund(
            db, booking, booking_ref, stripe_svc, reason="missing_offer_id",
        )

    try:
        offer = await duffel_svc.get_offer(offer_id)
    except DuffelOfferNotFoundError:
        return await _mark_failed_and_refund(
            db, booking, booking_ref, stripe_svc, reason="offer_gone",
        )
    except DuffelServiceError:
        return await _mark_failed_and_refund(
            db, booking, booking_ref, stripe_svc, reason="offer_revalidation_failed",
        )

    live_amount   = str(offer.get("total_amount")   or "")
    live_currency = str(offer.get("total_currency") or "").upper()
    if (
        live_amount != str(booking.get("amount"))
        or live_currency != str(booking.get("currency")).upper()
    ):
        return await _mark_failed_and_refund(
            db, booking, booking_ref, stripe_svc, reason="offer_price_changed",
        )

    stored_pax = booking.get("passengers") or []
    offer_pax  = offer.get("passengers") or []
    if len(stored_pax) != len(offer_pax):
        return await _mark_failed_and_refund(
            db, booking, booking_ref, stripe_svc, reason="passenger_count_mismatch",
        )

    duffel_passengers = _build_duffel_passengers(offer, stored_pax, booking.get("contact") or {})
    idem_key = f"flizen-order-{booking.get('booking_id')}"

    try:
        order = await duffel_svc.create_order(
            offer_id=offer_id,
            amount=booking.get("amount"),
            currency=booking.get("currency"),
            passengers=duffel_passengers,
            idempotency_key=idem_key,
        )
    except DuffelServiceError:
        return await _mark_failed_and_refund(
            db, booking, booking_ref, stripe_svc, reason="duffel_order_creation_failed",
        )

    order_id           = order.get("id")
    booking_reference  = order.get("booking_reference")
    if not order_id or not booking_reference:
        return await _mark_failed_and_refund(
            db, booking, booking_ref, stripe_svc, reason="duffel_order_missing_identifiers",
        )

    confirmed = {
        "status":                    STATUS_CONFIRMED,
        "duffel_order_id":           order_id,
        "duffel_booking_reference":  booking_reference,
        "confirmed_at":              _now(),
        "updated_at":                _now(),
    }
    # The Duffel order is authoritative for the itinerary that was booked.
    order_itinerary = extract_itinerary(order)
    if order_itinerary:
        confirmed["itinerary"] = order_itinerary
    order_details = extract_order_details(order)
    if order_details:
        confirmed["order_details"] = order_details
    booking_ref.set(confirmed, merge=True)
    logger.info(
        "Booking confirmed booking_id=%s duffel_order_id=%s",
        booking.get("booking_id"), order_id,
    )
    return {"status": "confirmed", "duffel_order_id": order_id}


async def _mark_failed_and_refund(db, booking, booking_ref, stripe_svc, *, reason: str) -> dict:
    booking_id = booking.get("booking_id")
    payment_intent_id = booking.get("payment_intent_id")

    booking_ref.set({
        "status":         STATUS_FAILED_REFUNDING,
        "failure_reason": reason,
        "updated_at":     _now(),
    }, merge=True)

    if not payment_intent_id:
        booking_ref.set({"refund_state": "not_applicable", "updated_at": _now()}, merge=True)
        logger.warning(
            "Booking failed with no payment_intent_id booking_id=%s reason=%s",
            booking_id, reason,
        )
        return {"status": "failed_no_refund", "reason": reason}

    try:
        refund = stripe_svc.create_refund(
            payment_intent_id=payment_intent_id,
            idempotency_key=f"flizen-refund-{booking_id}",
            reason="requested_by_customer",
            # Lets refund.* webhooks find the booking directly.
            metadata={"flizen_booking_id": booking_id},
        )
        booking_ref.set({
            "refund_state":         "initiated",
            "refund_initiated_at":  _now(),
            "updated_at":           _now(),
        }, merge=True)
        record_payment(
            db, booking_id=booking_id, payment_intent_id=payment_intent_id,
            uid=booking.get("uid"), refund_id=_get(refund, "id"),
            refund_status=_get(refund, "status") or "pending",
        )
        logger.info(
            "Refund initiated booking_id=%s reason=%s", booking_id, reason,
        )
        return {"status": "failed_refund_initiated", "reason": reason}
    except StripeServiceError:
        booking_ref.set({
            "refund_state": "failed_to_initiate",
            "updated_at":   _now(),
        }, merge=True)
        logger.error(
            "Refund initiation failed booking_id=%s reason=%s", booking_id, reason,
        )
        return {"status": "failed_refund_failed", "reason": reason}


def _handle_pi_failed(booking, booking_ref) -> dict:
    if booking.get("status") not in _FAILABLE_STATUSES:
        # Never regress a confirmed, in-flight, refunded, or canceled booking.
        return {"status": "no_op_terminal"}
    booking_ref.set({
        "status":            STATUS_PAYMENT_FAILED,
        "payment_status":    "failed",
        "payment_failed_at": _now(),
        # A retry starts a new confirmation window.
        "payment_submitted_at": None,
        "updated_at":        _now(),
    }, merge=True)
    return {"status": STATUS_PAYMENT_FAILED}


def _handle_pi_canceled(booking, booking_ref) -> dict:
    if booking.get("status") in {
        STATUS_CONFIRMED, STATUS_FULFILLING, STATUS_FAILED_REFUNDING, STATUS_REFUNDED,
    }:
        return {"status": "no_op_terminal"}
    booking_ref.set({
        "status":         STATUS_CANCELED,
        "payment_status": "canceled",
        "payment_cancel_pending": False,
        "canceled_at":    _now(),
        "updated_at":     _now(),
    }, merge=True)
    return {"status": STATUS_CANCELED}


def _handle_charge_refunded(db, booking, booking_ref, charge) -> dict:
    # `refunded` is True only once the whole charge has been refunded.
    refunded_flag = _get(charge, "refunded")
    fully_refunded = True if refunded_flag is None else bool(refunded_flag)
    currency = _get(charge, "currency")

    record_payment(
        db,
        booking_id=booking.get("booking_id"),
        payment_intent_id=_get(charge, "payment_intent") or booking.get("payment_intent_id"),
        uid=booking.get("uid"),
        status=REFUNDED if fully_refunded else PARTIALLY_REFUNDED,
        amount_minor=_get(charge, "amount"),
        currency=currency.upper() if isinstance(currency, str) else None,
        amount_refunded_minor=_get(charge, "amount_refunded"),
        refund_status="succeeded",
    )

    if not fully_refunded:
        booking_ref.set({"refund_state": "partial", "updated_at": _now()}, merge=True)
        return {"status": "partially_refunded"}

    booking_ref.set({
        "status":       STATUS_REFUNDED,
        "refund_state": "completed",
        "refunded_at":  _now(),
        "updated_at":   _now(),
    }, merge=True)
    return {"status": STATUS_REFUNDED}


def _handle_refund_event(db, booking, booking_ref, refund) -> dict:
    """refund.created / refund.updated / refund.failed: track the refund's own status."""
    refund_status = _get(refund, "status")
    record_payment(
        db,
        booking_id=booking.get("booking_id"),
        payment_intent_id=_get(refund, "payment_intent") or booking.get("payment_intent_id"),
        uid=booking.get("uid"),
        refund_id=_get(refund, "id"),
        refund_status=refund_status,
    )
    if refund_status == "failed" and booking.get("status") == STATUS_FAILED_REFUNDING:
        booking_ref.set({"refund_state": "failed", "updated_at": _now()}, merge=True)
    return {"status": f"refund_{refund_status or 'unknown'}"}


# ─── Reconciliation and booking timeline ────────────────────────────────────

async def reconcile_booking(db, booking: dict, *, duffel_svc, stripe_svc) -> dict:
    """Bring a pending booking in line with Stripe and apply the timeline.

    Safe to call repeatedly and concurrently with webhooks. Returns the
    (possibly updated) booking document. Never raises: on any error the
    booking is returned unchanged and the next call tries again.
    """
    booking_id = booking.get("booking_id")
    current = booking.get("status")
    has_intent = bool(booking.get("payment_intent_id"))
    if not booking_id:
        return booking
    booking_ref = db.collection("bookings").document(booking_id)

    try:
        if current == STATUS_FULFILLING:
            if not _timed_out(booking.get("payment_received_at") or booking.get("updated_at")):
                return booking
            logger.warning("Airline booking timed out booking_id=%s", booking_id)
            await _mark_failed_and_refund(
                db, booking, booking_ref, stripe_svc, reason=REASON_FULFILLMENT_TIMEOUT,
            )
        elif has_intent and current in _PROCEED_STATUSES:
            await _reconcile_payable(db, booking, booking_ref, duffel_svc, stripe_svc)
        elif has_intent and current == STATUS_CANCELED and booking.get("payment_cancel_pending"):
            await _reconcile_cancel_pending(db, booking, booking_ref, duffel_svc, stripe_svc)
        else:
            return booking
    except Exception as exc:
        logger.error(
            "Booking reconcile failed booking_id=%s: %s", booking_id, type(exc).__name__,
        )
        return booking

    snap = booking_ref.get()
    fresh = (snap.to_dict() or {}) if snap.exists else dict(booking)
    fresh["booking_id"] = fresh.get("booking_id") or booking_id
    return fresh


async def _reconcile_payable(db, booking, booking_ref, duffel_svc, stripe_svc) -> dict:
    intent_id = booking.get("payment_intent_id")
    intent = stripe_svc.retrieve_payment_intent(intent_id)
    intent_status = _get(intent, "status")

    if intent_status == "succeeded":
        _sync_intent_record(db, booking, intent, "succeeded")
        result = await _handle_pi_succeeded(db, booking, booking_ref, intent, duffel_svc, stripe_svc)
        # A claim whose holder never moved the booking on (e.g. crashed) must not
        # leave a paid booking pending forever.
        if result.get("status") == "already_claimed" and _timed_out(
            _claimed_at(db, booking.get("booking_id"), intent_id)
        ):
            return await _mark_failed_and_refund(
                db, booking, booking_ref, stripe_svc, reason=REASON_FULFILLMENT_TIMEOUT,
            )
        return result

    if intent_status == "canceled":
        _sync_intent_record(db, booking, intent, "canceled")
        return _handle_pi_canceled(booking, booking_ref)

    if intent_status in _SUBMITTED_INTENT_STATUSES:
        submitted_at = booking.get("payment_submitted_at")
        if not submitted_at:
            # First time we see this payment in flight: the timeline starts now.
            booking_ref.set({
                "payment_submitted_at": _now(),
                "payment_status":       intent_status,
                "updated_at":           _now(),
            }, merge=True)
        elif _timed_out(submitted_at):
            return _expire_payment(db, booking, booking_ref, stripe_svc)
        return {"status": "awaiting_confirmation"}

    if intent_status == "requires_payment_method":
        if _get(intent, "last_payment_error") and booking.get("status") != STATUS_PAYMENT_FAILED:
            _sync_intent_record(db, booking, intent, "payment_failed")
            return _handle_pi_failed(booking, booking_ref)
        if booking.get("payment_submitted_at"):
            booking_ref.set({"payment_submitted_at": None, "updated_at": _now()}, merge=True)
    return {"status": "awaiting_payment"}


def _expire_payment(db, booking, booking_ref, stripe_svc) -> dict:
    """Payment not confirmed in time: cancel it and close the booking."""
    booking_id = booking.get("booking_id")
    intent_id = booking.get("payment_intent_id")
    try:
        stripe_svc.cancel_payment_intent(intent_id)
        cancel_pending = False
    except StripeServiceError:
        # e.g. still `processing`. Keep watching; a late success is refunded.
        cancel_pending = True

    update = {
        "status":                 STATUS_CANCELED,
        "failure_reason":         REASON_PAYMENT_TIMEOUT,
        "payment_cancel_pending": cancel_pending,
        "canceled_at":            _now(),
        "updated_at":             _now(),
    }
    if not cancel_pending:
        update["payment_status"] = "canceled"
        record_payment(
            db, booking_id=booking_id, payment_intent_id=intent_id,
            uid=booking.get("uid"), status="canceled",
        )
    booking_ref.set(update, merge=True)
    logger.warning(
        "Payment confirmation timed out booking_id=%s cancel_pending=%s",
        booking_id, cancel_pending,
    )
    return {"status": STATUS_CANCELED, "reason": REASON_PAYMENT_TIMEOUT}


async def _reconcile_cancel_pending(db, booking, booking_ref, duffel_svc, stripe_svc) -> dict:
    """A timed-out payment Stripe could not cancel yet: refund it if it lands."""
    intent_id = booking.get("payment_intent_id")
    intent = stripe_svc.retrieve_payment_intent(intent_id)
    intent_status = _get(intent, "status")

    if intent_status == "succeeded":
        _sync_intent_record(db, booking, intent, "succeeded")
        return await _handle_pi_succeeded(db, booking, booking_ref, intent, duffel_svc, stripe_svc)

    if intent_status != "canceled" and intent_status not in ("processing", None):
        try:
            stripe_svc.cancel_payment_intent(intent_id)
            intent_status = "canceled"
        except StripeServiceError:
            pass

    if intent_status == "canceled":
        record_payment(
            db, booking_id=booking.get("booking_id"), payment_intent_id=intent_id,
            uid=booking.get("uid"), status="canceled",
        )
        booking_ref.set({
            "payment_cancel_pending": False,
            "payment_status":         "canceled",
            "updated_at":             _now(),
        }, merge=True)
        return {"status": "cancel_confirmed"}
    return {"status": "cancel_pending"}
