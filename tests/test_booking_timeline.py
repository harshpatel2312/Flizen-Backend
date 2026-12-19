"""Booking timeline: reconciling with Stripe without webhooks, timeouts, refunds."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.services import booking_watchdog
from app.services.fulfillment_service import (
    REASON_FULFILLMENT_TIMEOUT,
    REASON_PAID_AFTER_CANCEL,
    REASON_PAYMENT_TIMEOUT,
    STATUS_CANCELED,
    STATUS_CONFIRMED,
    STATUS_FAILED_REFUNDING,
    STATUS_FULFILLING,
)
from app.services.stripe_service import StripeServiceError
from tests.test_webhook import _pi_succeeded_event, _post_webhook, _seed_booking


def _ago(**delta) -> str:
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()


def _set_intent(stripe_svc, status, intent_id="pi_test_1"):
    stripe_svc.intents[intent_id] = SimpleNamespace(
        id=intent_id, status=status, amount=10000, currency="usd",
        latest_charge="ch_test_1", last_payment_error=None, metadata={},
    )


def _booking(db, booking_id):
    return db.collection("bookings").document(booking_id).get().to_dict()


def test_poll_fulfills_paid_booking_when_webhook_never_arrives(app_and_client):
    _app, client, duffel, db, stripe_svc = app_and_client
    booking_id = _seed_booking(db)
    _set_intent(stripe_svc, "succeeded")

    r = client.get(f"/api/bookings/{booking_id}")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == STATUS_CONFIRMED
    assert r.json()["duffel_booking_reference"] == "PNR123"

    # The late webhook must not create a second airline order.
    _post_webhook(client, _pi_succeeded_event(booking_id))
    assert len(duffel.order_calls) == 1


def test_claimed_fulfillment_is_not_repeated(app_and_client):
    _app, client, duffel, db, stripe_svc = app_and_client
    booking_id = _seed_booking(db)
    _set_intent(stripe_svc, "succeeded")
    db.collection("fulfillment_claims").document("pi_test_1").set({"claimed_at": _ago(seconds=5)})

    r = client.get(f"/api/bookings/{booking_id}")
    assert r.json()["status"] == "draft_awaiting_payment"
    assert duffel.order_calls == []
    assert stripe_svc.refunds == []


def test_stale_claim_on_paid_booking_is_refunded(app_and_client):
    _app, client, duffel, db, stripe_svc = app_and_client
    booking_id = _seed_booking(db)
    _set_intent(stripe_svc, "succeeded")
    db.collection("fulfillment_claims").document("pi_test_1").set({"claimed_at": _ago(hours=1)})

    r = client.get(f"/api/bookings/{booking_id}")
    assert r.json()["status"] == STATUS_FAILED_REFUNDING
    assert r.json()["failure_reason"] == REASON_FULFILLMENT_TIMEOUT
    assert duffel.order_calls == []
    assert len(stripe_svc.refunds) == 1


def test_submitted_payment_starts_timeline_then_times_out(app_and_client):
    _app, client, _duffel, db, stripe_svc = app_and_client
    booking_id = _seed_booking(db)
    _set_intent(stripe_svc, "processing")

    r = client.get(f"/api/bookings/{booking_id}")
    assert r.json()["status"] == "draft_awaiting_payment"
    assert _booking(db, booking_id)["payment_submitted_at"]

    db.collection("bookings").document(booking_id).set(
        {"payment_submitted_at": _ago(minutes=10)}, merge=True,
    )
    r = client.get(f"/api/bookings/{booking_id}")
    assert r.json()["status"] == STATUS_CANCELED
    assert r.json()["failure_reason"] == REASON_PAYMENT_TIMEOUT
    assert ("cancel", {"intent_id": "pi_test_1"}) in stripe_svc.calls
    assert _booking(db, booking_id)["payment_cancel_pending"] is False


def test_payment_that_succeeds_after_timeout_is_refunded(app_and_client):
    _app, client, duffel, db, stripe_svc = app_and_client
    booking_id = _seed_booking(db, payment_submitted_at=_ago(minutes=10))
    _set_intent(stripe_svc, "processing")
    stripe_svc.raise_on_cancel = StripeServiceError("cannot cancel while processing")

    r = client.get(f"/api/bookings/{booking_id}")
    assert r.json()["status"] == STATUS_CANCELED
    assert _booking(db, booking_id)["payment_cancel_pending"] is True

    # Stripe settles the charge later; no webhook is needed to refund it.
    _set_intent(stripe_svc, "succeeded")
    r = client.get(f"/api/bookings/{booking_id}")
    assert r.json()["status"] == STATUS_FAILED_REFUNDING
    assert r.json()["failure_reason"] == REASON_PAID_AFTER_CANCEL
    assert r.json()["refund_state"] == "initiated"
    assert duffel.order_calls == []
    assert len(stripe_svc.refunds) == 1


def test_stuck_fulfillment_times_out_and_refunds(app_and_client):
    _app, client, _duffel, db, stripe_svc = app_and_client
    booking_id = _seed_booking(db, status=STATUS_FULFILLING, payment_received_at=_ago(minutes=10))

    r = client.get(f"/api/bookings/{booking_id}/details")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == STATUS_FAILED_REFUNDING
    assert r.json()["failure_reason"] == REASON_FULFILLMENT_TIMEOUT
    assert stripe_svc.refunds[0]["payment_intent_id"] == "pi_test_1"


def test_recent_fulfillment_is_left_alone(app_and_client):
    _app, client, _duffel, db, stripe_svc = app_and_client
    booking_id = _seed_booking(db, status=STATUS_FULFILLING, payment_received_at=_ago(seconds=30))

    assert client.get(f"/api/bookings/{booking_id}").json()["status"] == STATUS_FULFILLING
    assert stripe_svc.refunds == []


def test_watchdog_resolves_bookings_nobody_is_viewing(app_and_client):
    _app, _client, duffel, db, stripe_svc = app_and_client
    paid = _seed_booking(db)
    _set_intent(stripe_svc, "succeeded")
    stuck = _seed_booking(
        db, status=STATUS_FULFILLING, payment_intent_id="pi_test_2",
        payment_received_at=_ago(minutes=10),
    )
    abandoned = _seed_booking(db, payment_intent_id="pi_test_3", created_at=_ago(days=1))

    changed = asyncio.run(booking_watchdog.sweep_once(db, duffel_svc=duffel, stripe_svc=stripe_svc))

    assert changed == 2
    assert _booking(db, paid)["status"] == STATUS_CONFIRMED
    assert _booking(db, stuck)["status"] == STATUS_FAILED_REFUNDING
    assert _booking(db, abandoned)["status"] == "draft_awaiting_payment"
    assert ("retrieve", {"intent_id": "pi_test_3"}) not in stripe_svc.calls
