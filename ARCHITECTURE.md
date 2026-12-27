# Architecture

## Overview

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
  API -->|tool calls| LLM[Gemini]
```

One image, two processes: `start.sh web` (HTTP and SSE) and `start.sh worker` (dispatch and offline sweep). They scale separately, or share one container with `start.sh all`, which is how the free deployment runs.

**Postgres is the source of truth. Redis holds only what rider pings rebuild within seconds.** Losing Redis pauses dispatch and tracking briefly but loses no order.

| Path | Contents |
|---|---|
| `app/orders` | State machine, idempotent creation, the order read model |
| `app/dispatch` | Queue, matcher (nearest, batching, surge), offers, worker process |
| `app/geo` | Rider locations, offline detection, ETA |
| `app/tracking` | SSE gateway |
| `app/payments` | Webhook verification and the mock provider |
| `app/support`, `app/ops` | AI support, delay reasons, surge view |

## Life of an order

```mermaid
sequenceDiagram
  participant C as Customer
  participant A as API
  participant DB as Postgres
  participant W as Worker
  participant R as Rider
  C->>A: POST /orders (Idempotency-Key)
  A->>DB: insert order (PLACED)
  Note over A: signed payment webhook
  A->>DB: PAID, ACCEPTED
  Note over A: restaurant sets READY
  A->>DB: READY + dispatch job (one transaction)
  DB-->>W: NOTIFY
  W->>DB: claim job, reserve slot, create offer
  R->>A: GET offers, accept
  A->>DB: lock order and offer, check expiry, assign
  A-->>C: SSE status with rider and ETA
  R->>A: location ping
  A-->>C: SSE location with new ETA
```

If no one accepts within 30 seconds, the worker expires the offer, frees the slot and offers the order to the next rider.

## Data model

```mermaid
erDiagram
  users ||--o| restaurants : "is"
  users ||--o| riders : "is"
  restaurants ||--o{ menu_items : has
  users ||--o{ orders : places
  restaurants ||--o{ orders : prepares
  riders |o--o{ orders : carries
  orders ||--o{ offers : "offered as"
  riders ||--o{ offers : receives
  orders ||--o{ order_events : records
  orders ||--o| dispatch_jobs : "waits in"
  orders |o--o{ payment_events : "paid by"

  users { text id PK
    text role
    text email UK }
  riders { text id PK
    int capacity
    int load "pending offers + active orders" }
  orders { text id PK
    text status
    text payment_status
    numeric total
    text rider_id FK
    text idempotency_key "unique per customer" }
  offers { text id PK
    text status
    int round
    timestamptz expires_at }
  dispatch_jobs { text order_id PK
    timestamptz run_at
    int attempt }
  payment_events { text id PK "provider event id"
    text payload_hash }
  order_events { bigint id PK
    text type
    timestamptz at }
```

Rules the database enforces itself:

| Constraint | Prevents |
|---|---|
| Partial unique index on ACCEPTED offers per order | Two riders for one order |
| Partial unique index on PENDING offers per order | Two riders being asked at once |
| `CHECK (load BETWEEN 0 AND capacity)` | A rider carrying too much |
| `UNIQUE (customer_id, idempotency_key)` | Duplicate orders |
| Primary key on the payment event id | Processing a payment twice |
| Accepted orders must be paid; carried orders must have a rider | Skipped steps |

Redis keys: `riders:geo` (GEO index), `riders:seen` (last ping), `rider:{id}` (position and speed), `riders:provisional` (eval riders that have not pinged yet), `rl:*` (rate limits).

## Key questions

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

## Trade-offs

- **The queue is Postgres, not Kafka or Redis Streams.** 50,000 orders a day is under one a second on average, and sharing a transaction with the order removes a whole class of lost-job bugs. A far larger system would publish from an outbox instead.
- **Straight-line distance × 1.35,** not a routing engine. Good enough to rank riders and give a steady ETA, but blind to rivers and traffic.
- **A rider who goes offline after accepting is not replaced automatically.** They may already hold the food. Ops sees `RIDER_OFFLINE`.
- **Refunds are recorded, not executed,** because the payment provider is a mock.
- **Reviewer accounts have public passwords,** including an admin. They exist only while `EVAL_MODE` is on, for demo data.

## What I would do next

1. A routing engine for road distances and traffic-aware ETAs.
2. Automatic reassignment when a rider goes offline before pickup.
3. Rider locations split by city, with dispatch workers per city.
