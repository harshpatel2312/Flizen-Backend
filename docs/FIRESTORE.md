# Firestore data model

Firestore is the persistent store for profiles, bookings, and payment history.
Stripe stays authoritative for payment state and Duffel for the airline order;
Firestore mirrors both through backend writes and verified Stripe webhooks.

All reads and writes go through the FastAPI backend (Firebase Admin SDK). The
frontend never talks to Firestore directly; `firestore.rules` denies all client
writes and only allows a signed-in user to read their own documents.

```
users/{uid}                                       profile (GET / PUT /profile)
bookings/{bookingId}                              one booking (draft -> confirmed / refunded)
bookings/{bookingId}/payments/{paymentIntentId}   one Stripe payment attempt
stripe_events/{eventId}                           webhook idempotency lock
fulfillment_claims/{paymentIntentId}              one-time claim to fulfil a paid booking
```

## `bookings/{bookingId}`

Created by `POST /api/bookings/draft`, updated by `POST /api/payments/intents`,
the Stripe webhook, and reconciliation (status polls and the background
watchdog, which check Stripe directly and apply the booking timeline). `bookingId` is a UUID.

| Field | Type | Written by | Notes |
|---|---|---|---|
| `booking_id`, `uid` | string | draft | `uid` is the Firebase Auth uid (ownership) |
| `status` | string | draft, webhook | see status flow below |
| `offer_id`, `offer_expires_at` | string | draft | Duffel offer and its expiry |
| `amount`, `currency` | string | draft | from Duffel, never from the client |
| `slice_count`, `passenger_count` | int | draft | 2 slices = round trip |
| `passengers[]` | map | draft | type, given/family name, born_on, gender (sent to Duffel) |
| `contact` | map | draft | email, phone (E.164) |
| `flight_summary` | map | draft | route, airline, dates, logo: used by list views |
| `itinerary` | map | draft, refreshed on confirm | slices -> segments (see below) |
| `order_details` | map | draft, refreshed on confirm | fare breakdown, paid extras, fare conditions, airline references, e-tickets (see below) |
| `seat_preferences[]` | map | draft | local UI picks, `confirmed_with_duffel: false` |
| `draft_fingerprint` | string | draft | hash of the checkout; reuses an identical open draft |
| `payment_intent_id`, `payment_status`, `payment_amount_minor`, `payment_currency` | | intents | latest PaymentIntent |
| `stripe_charge_id` | string | webhook | |
| `duffel_order_id`, `duffel_booking_reference` | string | webhook | only after Duffel confirms |
| `failure_reason`, `refund_state` | string | webhook, reconcile | `refund_state`: initiated, completed, partial, failed, failed_to_initiate, not_applicable. Timeline reasons: `payment_confirmation_timeout`, `fulfillment_timeout`, `paid_after_cancel` |
| `payment_submitted_at` | ISO-8601 string | reconcile | first time the PaymentIntent was seen in flight (`processing`, `requires_action`, ...); starts the payment timeout; cleared on decline |
| `payment_cancel_pending` | bool | reconcile | timed out but Stripe could not cancel the PaymentIntent yet; it is refunded if it succeeds |
| `created_at`, `updated_at`, `payment_received_at`, `payment_failed_at`, `confirmed_at`, `canceled_at`, `refund_initiated_at`, `refunded_at` | ISO-8601 string | | timeline |

`itinerary`:

```
{ version, airline, airline_logo_url,
  slices: [ { origin, origin_city, destination, destination_city,
              departing_at, arriving_at, duration, stops, fare_brand,
              segments: [ { origin, origin_city, origin_name, origin_terminal, origin_time_zone,
                            destination, destination_city, destination_name,
                            destination_terminal, destination_time_zone,
                            departing_at, arriving_at, duration, airline, airline_code,
                            airline_logo_url, flight_number, operating_airline, aircraft, cabin,
                            travellers: [ { passenger_index, cabin, seat,
                                            baggages: [ { type, quantity } ] } ] } ] } ] }
```

Times are the airports' local times as returned by Duffel; durations are ISO-8601.
`airline_logo_url` (here and in `flight_summary`) is the selling airline's logo,
falling back to the first segment's carrier logo. `travellers[].passenger_index`
points into the booking's `passengers[]` (same order as the Duffel offer), so no
names or other passenger data are copied; `seat` is set only when the airline
has assigned one. `version` is bumped when fields are added.

`order_details` (from the offer at draft time, replaced by the order on confirm):

```
{ base_amount, tax_amount, total_amount, currency,          # base/tax only if same currency
  services: [ { type, quantity, amount, currency } ],        # paid seats/bags (orders only)
  conditions: { refund_before_departure, change_before_departure:
                { allowed, penalty_amount, penalty_currency } },
  airline_references: [ { reference, airline, airline_code, airline_logo_url,
                          conditions_of_carriage_url } ],   # orders only
  tickets: [ { passenger_index, number } ] }                 # e-tickets, orders only
```

My Trips shows the fare breakdown only when it adds up exactly to the booking
`amount` that was charged. `GET /api/bookings/{id}/details` returns
`order_details` and `duffel_order_id` to the booking owner; the list endpoint
does not.

`GET /api/bookings` returns the stored itinerary with each booking so My Trips can
show flight times; it is `null` for bookings created before itineraries were
stored. To fill those in from Duffel (order if confirmed, otherwise the offer;
unavailable ones are left as they are):

```bash
python -m scripts.backfill_itineraries          # dry run: lists what would change
python -m scripts.backfill_itineraries --apply  # write itinerary, order_details, missing logo
```

### Status flow

```
draft_awaiting_payment -> fulfilling -> confirmed
draft_awaiting_payment <-> payment_failed      (declined card; retry on the same PaymentIntent)
draft_awaiting_payment | payment_failed -> canceled
fulfilling -> failed_refunding -> refunded     (Duffel order failed; automatic refund)
```

### Booking timeline

`BOOKING_CONFIRMATION_TIMEOUT_SECONDS` (default 300) bounds how long a booking
may stay in flight:

```
draft_awaiting_payment -> canceled             (payment submitted but not confirmed in time; PaymentIntent cancelled)
canceled -> failed_refunding -> refunded       (that payment succeeded anyway: refunded, never fulfilled)
fulfilling -> failed_refunding -> refunded     (airline booking not confirmed in time, measured from payment_received_at)
```

If a fulfilment crashes after Duffel created the order but before the booking
was marked `confirmed`, the timeout refunds a booking that has an airline
order; check the Duffel dashboard for `fulfillment_timeout` failures.

## `fulfillment_claims/{paymentIntentId}`

`{ booking_id, payment_intent_id, claimed_at }`. Created atomically
(`.create()`) by whichever path first sees the payment succeed (webhook,
status poll, watchdog); only that path creates the Duffel order. A claim that
never led anywhere is refunded once it is older than the timeout.

## `bookings/{bookingId}/payments/{paymentIntentId}`

One document per Stripe PaymentIntent. Written when the intent is created,
reused, or cancelled (`POST /api/payments/intents`) and by every relevant
webhook. Stores **no** client secret and **no** card data.

| Field | Notes |
|---|---|
| `payment_intent_id`, `booking_id`, `uid` | `uid` lets security rules check ownership without a lookup |
| `status` | `requires_payment_method`, `requires_action`, `processing`, `payment_failed`, `succeeded`, `canceled`, `partially_refunded`, `refunded` |
| `amount` (decimal string), `amount_minor`, `currency` | |
| `failure_code` | Stripe decline / error code, e.g. `insufficient_funds` |
| `refund_id`, `refund_status`, `amount_refunded_minor` | |
| `created_at`, `updated_at`, `succeeded_at`, `failed_at`, `canceled_at`, `refunded_at` | |

Status never moves backwards (`succeeded` cannot become `payment_failed`; a
refund cannot be undone), so late or out-of-order webhooks are harmless.

## Duplicate protection

| Risk | Protection |
|---|---|
| Stripe re-delivers an event | `stripe_events/{eventId}` is created atomically; repeats return `duplicate` |
| Two different events for one payment | booking `status` is checked before calling Duffel; Duffel order and Stripe refund use idempotency keys |
| Webhook, status poll, and watchdog all see the same success | `fulfillment_claims/{paymentIntentId}` is created atomically; only the winner calls Duffel |
| Page refresh / retry on the payment page | PaymentIntent idempotency key per booking + price; payment records keyed by PaymentIntent id |
| User goes Back and checks out again | identical open draft is reused (`draft_fingerprint`) |
| Payment succeeds after a decline | `payment_failed` bookings can still be fulfilled and re-opened for payment |

## Indexes and rules

Defined in `firestore.indexes.json` and `firestore.rules`, wired up in
`firebase.json`. Deploy with the [Firebase CLI](https://firebase.google.com/docs/cli):

```bash
npm install -g firebase-tools
firebase login
firebase deploy --only firestore:rules,firestore:indexes --project <your-project-id>
```

| Index | Used by |
|---|---|
| `bookings`: `uid` ASC, `created_at` DESC | `GET /api/bookings` (newest first). If missing, the backend logs a warning and falls back to an unordered query sorted in Python. |
| `bookings`: `uid` ASC, `draft_fingerprint` ASC | draft reuse lookup (best-effort; skipped on error) |
| `bookings`: `status` ASC, `created_at` ASC | booking watchdog (recent drafts). If missing, it logs a warning and filters by `status` only. |

Lookups by `bookings.payment_intent_id`, `bookings.status`, and
`bookings.payment_cancel_pending` use Firestore's automatic single-field indexes.
