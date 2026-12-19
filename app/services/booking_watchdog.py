"""Background watchdog that applies the booking timeline when nobody is watching.

Status polls reconcile bookings while the customer is on the page. This loop
covers the rest (closed tab, missed webhook) by periodically reconciling every
booking that may still be in flight:
- `fulfilling` bookings (airline booking timeout),
- timed-out bookings whose PaymentIntent Stripe could not cancel yet,
- recent drafts / declined bookings with a PaymentIntent (payment may have
  succeeded without a webhook, or be stuck in `processing`).
"""
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Callable

from google.api_core.exceptions import FailedPrecondition

from app.core.logging import get_logger
from app.services import fulfillment_service as fs

logger = get_logger(__name__)

# Drafts older than this are treated as abandoned checkouts and not polled.
RECENT_DRAFT_WINDOW = timedelta(hours=2)


def _stream(query) -> list[dict]:
    return [snap.to_dict() or {} for snap in query.stream()]


def _recent_drafts(bookings, status: str, cutoff: str) -> list[dict]:
    try:
        # Needs the composite index in firestore.indexes.json (status ASC, created_at ASC).
        return _stream(bookings.where("status", "==", status).where("created_at", ">=", cutoff))
    except FailedPrecondition:
        logger.warning(
            "Firestore index bookings(status ASC, created_at ASC) is missing; "
            "scanning by status only. Deploy firestore.indexes.json."
        )
        return [
            d for d in _stream(bookings.where("status", "==", status))
            if str(d.get("created_at") or "") >= cutoff
        ]


def find_candidates(db) -> list[dict]:
    bookings = db.collection("bookings")
    cutoff = (datetime.now(timezone.utc) - RECENT_DRAFT_WINDOW).isoformat()

    docs = _stream(bookings.where("status", "==", fs.STATUS_FULFILLING))
    docs += _stream(bookings.where("payment_cancel_pending", "==", True))
    for status in (fs.STATUS_DRAFT, fs.STATUS_PAYMENT_FAILED):
        docs += [d for d in _recent_drafts(bookings, status, cutoff) if d.get("payment_intent_id")]

    unique = {}
    for doc in docs:
        if doc.get("booking_id"):
            unique[doc["booking_id"]] = doc
    return list(unique.values())


async def sweep_once(db, *, duffel_svc, stripe_svc) -> int:
    """Reconcile every candidate booking; returns how many changed status."""
    changed = 0
    for booking in find_candidates(db):
        after = await fs.reconcile_booking(db, booking, duffel_svc=duffel_svc, stripe_svc=stripe_svc)
        if after.get("status") != booking.get("status"):
            changed += 1
            logger.info(
                "Watchdog updated booking_id=%s %s -> %s",
                booking.get("booking_id"), booking.get("status"), after.get("status"),
            )
    return changed


async def run_forever(
    *,
    interval_seconds: int,
    get_db: Callable,
    get_duffel: Callable,
    get_stripe: Callable,
) -> None:
    logger.info("Booking watchdog started interval=%ss", interval_seconds)
    while True:
        try:
            await sweep_once(get_db(), duffel_svc=get_duffel(), stripe_svc=get_stripe())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Booking watchdog sweep failed: %s", type(exc).__name__)
        await asyncio.sleep(interval_seconds)
