# Tomato Live

Order dispatch and live tracking for food delivery. When food is ready, the nearest free rider is offered the order within milliseconds. No order goes to two riders, no rider carries more than they can, and the customer watches the rider move with a live ETA.

Python 3.13, FastAPI, Postgres, Redis.

**Live:** https://tomato-production-7fae76f7.up.railway.app ([API docs](https://tomato-production-7fae76f7.up.railway.app/docs))

## Run it

```bash
docker compose up --build            # API on http://localhost:8000, worker, Postgres, Redis
uv run python scripts/simulate.py    # 200 orders, 100 moving riders; exits 1 if any guarantee breaks
```

Tests need only the two stores. Each pytest worker starts its own API and dispatch workers on its own database.

```bash
docker compose up -d --wait postgres redis
uv run pytest -n 5 --dist loadfile
```

## How it fits together

```mermaid
flowchart LR
  C[Customer] -->|orders, SSE| API
  K[Restaurant] -->|READY| API
  R[Rider] -->|ping every 5 s, accept| API
  P[Payment provider] -->|signed webhook| API
  API -->|order + job in one transaction| PG[(Postgres)]
  API -->|locations| RD[(Redis GEO)]
  PG -->|NOTIFY, claim job| W[Dispatch worker]
  W -->|nearest riders| RD
  W -->|reserve slot + offer| PG
  RD -->|pub/sub| API
```

One image, two processes: `start.sh web` (HTTP and SSE) and `start.sh worker` (dispatch and offline sweep). They can be scaled out separately, or share one container with `start.sh all`, which is how the free deployment runs. Postgres is the source of truth. Redis holds only what rider pings rebuild within seconds.

| Path | Contents |
|---|---|
| `app/orders` | State machine, idempotent creation, the order read model |
| `app/dispatch` | Queue, matcher (nearest, batching, surge), offers, worker process |
| `app/geo` | Rider locations, offline detection, ETA |
| `app/tracking` | SSE gateway |
| `app/payments` | Webhook verification and the mock provider |
| `app/support`, `app/ops` | AI support, delay reasons, surge view |

## Three questions worth asking

### How is double assignment prevented?

Three layers, each enough for its own case:

1. **One job per order.** The dispatch queue is a Postgres table. A worker claims a job with `FOR UPDATE SKIP LOCKED` and also locks the order, so two workers never handle the same order at once.
2. **Capacity is reserved when the offer is made, not when it is accepted.** `UPDATE riders SET load = load + 1 WHERE id = ? AND load < capacity` takes a row lock, so parallel workers re-check one after another. Every pending offer already holds a slot, so accepting cannot exceed capacity.
3. **The database refuses the impossible,** even if the code above has a bug: a partial unique index allows one pending and one accepted offer per order, and `CHECK (load BETWEEN 0 AND capacity)` guards riders.

The job is written in the same transaction that sets READY, so a crash cannot lose it. A killed worker's locks vanish with its connection and another worker carries on. `tests/test_races.py` kills workers with SIGKILL during dispatch to prove it.

### What happens when a rider accepts after the timeout?

They get `409 OFFER_EXPIRED` and nothing changes. Accept locks the order and the offer, then compares `expires_at` with the **database** clock. The answer is therefore right even in the moment before the worker has processed the expiry. Accept and expiry take the same locks, so exactly one wins. The worker then frees the rider's slot and offers the order to the next rider.

### How do location writes scale?

A ping is one atomic Redis script (GEO index, last-seen, speed, publish) and never touches Postgres. 5,000 riders pinging every 5 seconds is 1,000 small writes a second, which one Redis node handles easily. Only the latest position is kept, so memory grows with riders and not with time. Beyond one node, split the keys by city: a dispatch search never crosses cities.

"Offline after 60 seconds" is checked inside the nearby query itself, so it is exact. A sweeper cleans up and tells anyone tracking that rider.

## API walkthrough

Every error looks like `{"error": {"code", "message", "details", "request_id"}}`.

```bash
API=http://localhost:8000
A=$(curl -s $API/api/eval/actors -H 'content-type: application/json' \
  -d '{"riders":1,"restaurants":1,"customers":1,"near":{"lat":12.97,"lng":77.59},"rider_capacity":2}')
get() { echo "$A" | python3 -c "import json,sys; print(json.load(sys.stdin)['$1'][0]['$2'])"; }
post() { curl -s "$API$1" -H "Authorization: Bearer $2" -H 'content-type: application/json' "${@:4}" -d "$3"; echo; }
CUS=$(get customers token) RES=$(get restaurants token) RID=$(get riders token) RIDER=$(get riders id)

ORDER=$(post /api/orders $CUS "{\"restaurant_id\":\"$(get restaurants id)\",\"items\":[{\"name\":\"Masala Dosa\",\"quantity\":2}],
  \"dropoff\":{\"lat\":12.98,\"lng\":77.60}}" -H "Idempotency-Key: $(uuidgen)" | python3 -c "import json,sys; print(json.load(sys.stdin)['id'])")
curl -sN "$API/api/orders/$ORDER/track?token=$CUS" &      # watch it live
post /api/orders/$ORDER/pay $CUS '{}'                     # mock provider sends a real signed webhook
post /api/riders/$RIDER/location $RID '{"lat":12.971,"lng":77.591}'
post /api/orders/$ORDER/status $RES '{"status":"READY"}'; sleep 1
OFFER=$(curl -s $API/api/riders/$RIDER/offers -H "Authorization: Bearer $RID" | python3 -c "import json,sys; print(json.load(sys.stdin)['offers'][0]['offer_id'])")
post /api/riders/$RIDER/offers/$OFFER/accept $RID '{}'
post /api/orders/$ORDER/status $RID '{"status":"PICKED_UP"}'
post /api/support/ask $CUS '{"question":"Where is my order?"}'
post /api/orders/$ORDER/status $RID '{"status":"DELIVERED"}'
```

### Order status

| From | To | Who |
|---|---|---|
| PLACED | ACCEPTED | The payment webhook, or the restaurant once paid |
| ACCEPTED | READY | Restaurant |
| READY | PICKED_UP | The assigned rider |
| PICKED_UP | DELIVERED | The assigned rider |
| PLACED, ACCEPTED | CANCELLED | Customer, restaurant |
| READY | CANCELLED | Restaurant |

Admins may make any of these moves. Anything else is `409 ILLEGAL_TRANSITION`. Repeating the current status returns 200 and does nothing, so retries are safe. Once a rider accepts, the order stays READY with `rider_id` set.

`Idempotency-Key` is required on `POST /api/orders`. The same key and body returns the first order (200, `Idempotency-Replayed: true`). The same key with another body is a 409.

### Tracking stream

`GET /api/orders/:id/track` is Server-Sent Events. Send the token as a header, or as `?token=` from a browser `EventSource`.

| Event | When |
|---|---|
| `snapshot` | Immediately on connecting |
| `status` | The status, payment or rider changed |
| `location` | The rider pinged or went offline |
| `eta` | About every 10 seconds, after a fresh database read |

Every event carries the full state, so a client can render any of them alone:

```json
{"type": "location", "order_id": "ord_…", "status": "PICKED_UP", "eta_seconds": 412, "eta_minutes": 7,
 "rider": {"id": "rid_…", "name": "Asha", "location": {"lat": 12.97, "lng": 77.59}, "online": true},
 "location": {"lat": 12.97, "lng": 77.59}, "estimated_delivery_at": "…", "at": "…"}
```

The stream closes after DELIVERED or CANCELLED. The ETA adds up remaining cooking time, the ride to the restaurant, earlier stops in a batch and the ride to the customer, using the rider's own recent speed.

### Payment webhook

`X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`

| Case | Answer |
|---|---|
| Forged, or older than 5 minutes | 401 |
| Same event again | 200 with `duplicate: true` and no effect |
| Same event id with other content | 409 |
| Wrong amount | 422, the order stays unpaid |
| Order already cancelled | Recorded as `REFUND_PENDING`; the order is not revived |

## Choosing the rider

Nearest first, searching 3, then 5, then 8 km. An offer that times out or is declined moves on. When everyone nearby has been asked, a new round starts. Riders who have not pinged for 8 seconds stay eligible but are asked last, because offering to a dead phone costs the customer 30 seconds.

- **Batching:** a rider about to collect at the same restaurant gets the order if the two drop-offs are close and the detour is small.
- **Surge:** when more orders wait than there are free slots nearby, the search goes straight to 8 km and batching limits loosen. The longest-waiting order is always served first. See `GET /api/ops/surge`.
- **Rate limits:** Redis token buckets per user, or per IP before login. 429 with `Retry-After`.

## AI support

`POST /api/support/ask` lets a language model call four read-only tools over real orders. The live deployment uses `gemini-3.5-flash-lite` on Google's free tier; any OpenAI-compatible provider works through `LLM_BASE_URL`. Access comes from the caller's token, so the model cannot read anyone else's order. Before an answer goes out, code compares its status, ETA, minutes and wording with the database. If anything does not match, or the provider is slow, down or out of free quota, the customer gets an answer written from the same data instead. `answered_by` says which one it was, and `status` always comes from the database.

Delay reasons (`KITCHEN_DELAY`, `NO_RIDER_AVAILABLE`, `OFFERS_TIMED_OUT`, `RIDER_OFFLINE`, …) come from fixed rules over recorded events, with evidence, at `GET /api/ops/delays`.

## Configuration

See [`.env.example`](.env.example). `EVAL_MODE=true` enables `POST /api/eval/actors` and lets clients price items that are not on a menu. It lets anyone create test users, so turn it off outside grading.

## Deploy (Railway)

One project with three services: Postgres, Redis and this repo. The container runs the API and the worker together (`start.sh all`), which fits Railway's free allowances and needs no card. Set the variables from `.env.example`, with `DATABASE_URL=${{Postgres.DATABASE_URL}}` and `REDIS_URL=${{Redis.REDIS_URL}}`. Migrations run at startup.

## Trade-offs

- **The queue is Postgres, not Kafka or Redis Streams.** 50,000 orders a day is under one a second on average, and sharing a transaction with the order removes a whole class of lost-job bugs. A far larger system would publish from an outbox instead.
- **Straight-line distance × 1.35,** not a routing engine. Good enough to rank riders and give a steady ETA, but blind to rivers and traffic.
- **A rider who goes offline after accepting is not replaced automatically.** They may already hold the food. Ops sees `RIDER_OFFLINE`.
- **Refunds are recorded, not executed,** because the payment provider is a mock.
