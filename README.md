# Tomato Live

Order dispatch and live tracking for food delivery. When food is ready, the nearest free rider is offered the order within milliseconds. No order goes to two riders, no rider carries more than they can, and the customer watches the rider move with a live ETA.

Python 3.13, FastAPI, Postgres, Redis.

**Live:** https://tomato-production-7fae76f7.up.railway.app ([API docs](https://tomato-production-7fae76f7.up.railway.app/docs))

## Run it

```bash
docker compose up --build            # API on http://localhost:8000, worker, Postgres, Redis
uv run python scripts/simulate.py    # 200 orders, 100 moving riders; exits 1 if any guarantee breaks
```

For a local run without Docker for the app, copy `.env.example` to `.env` and set `JWT_SECRET`. Tests need only the two stores. Each pytest worker starts its own API and dispatch workers on its own database.

```bash
docker compose up -d --wait postgres redis
uv run pytest -n 5 --dist loadfile
```

[ARCHITECTURE.md](ARCHITECTURE.md) has the diagram, the data model, the trade-offs, and answers to how double assignment is prevented, what happens to a late accept and how location writes scale.

## Test logins

`POST /api/auth/login` with password `tomato-demo-2026`. These accounts exist only in eval mode and hold demo data.

| Role | Email | What to try |
|---|---|---|
| Customer | `customer@demo.tomato.example` | Order from restaurant `res_demo`, pay, track, ask support |
| Restaurant | `restaurant@demo.tomato.example` | Mark the order READY |
| Rider | `rider@demo.tomato.example` | Id `rid_demo`: send a location near 12.9716, 77.5946, then accept the offer |
| Admin | `admin@demo.tomato.example` | `/api/ops/delays`, `/api/ops/surge` |

## Feature status

| | Feature | Status | Where |
|---|---|---|---|
| M1 | Four roles with JWT, validation, one error format | Done | `app/auth`, `app/security.py`, `app/errors.py` |
| M2 | Order state machine, idempotent creation | Done | `app/orders` |
| M3 | Rider locations in Redis GEO, offline after 60 s | Done | `app/geo/store.py` |
| M4 | Dispatch with 30 s offers, safe in parallel | Done | `app/dispatch` |
| M5 | Live tracking over SSE with ETA | Done | `app/tracking`, `app/geo/eta.py` |
| M6 | Signed, idempotent payment webhook | Done, with a mock provider | `app/payments` |
| M7 | AI support through tool calls, delay reasons | Done | `app/support`, `app/ops/delays.py` |
| G1 | Dispatch race tests | Done | `tests/test_races.py` |
| G2 | City simulator | Done | `scripts/simulate.py` |
| Bonus | Batching, surge-aware assignment, rate limiting | Done | `app/dispatch`, `app/ratelimit.py` |

Load test on the live deployment: 100 riders and 300 orders in 2 minutes, all delivered, 0 double assignments, 95% of offers seen within 1.6 s.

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

See [`.env.example`](.env.example). `EVAL_MODE=true` enables `POST /api/eval/actors` and lets clients price items that are not on a menu, and creates the test logins above. It lets anyone create test users, so turn it off outside grading.

## Deploy (Railway)

One project with three services: Postgres, Redis and this repo. The container runs the API and the worker together (`start.sh all`), which fits Railway's free allowances and needs no card. Set the variables from `.env.example`, with `DATABASE_URL=${{Postgres.DATABASE_URL}}` and `REDIS_URL=${{Redis.REDIS_URL}}`. Migrations run at startup.

## AI usage log

I used Claude Code as a development assistant throughout this project, for design, implementation, tests and documentation. The requirements, technology choices and trade-offs below were my decisions.

| Area | My decisions | AI assistance |
|---|---|---|
| Planning | Python and FastAPI, full scope including all bonuses; reviewed and approved the design before coding | Compared options, drafted the architecture and data model |
| Core backend | Approved the order rules, payment flow and dispatch approach | Implementation of the API, dispatch worker and tracking |
| AI support | A free model provider instead of a paid one; set up Gemini | Provider integration, checks of answers against order data |
| Testing | Race tests and simulator in scope from the start | Test and simulator code, analysis of results |
| Deployment | Free hosting on Railway; reviewer logins for every role, including admin | Container setup, live load testing |
| Documentation | What to publish | Drafting |

Testing also led to changes in the design: riders who miss a ping are asked last, and support answers that describe the wrong order stage are rejected.
