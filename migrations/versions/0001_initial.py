"""Initial schema."""

from alembic import op

revision = "0001"
down_revision = None

STATEMENTS = [
    """CREATE TABLE users (
        id text PRIMARY KEY,
        role text NOT NULL CHECK (role IN ('customer', 'restaurant', 'rider', 'admin')),
        name text NOT NULL,
        email text UNIQUE,
        password_hash text,
        home_lat double precision,
        home_lng double precision,
        created_at timestamptz NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE restaurants (
        id text PRIMARY KEY REFERENCES users(id),
        lat double precision NOT NULL,
        lng double precision NOT NULL,
        prep_minutes int NOT NULL DEFAULT 15 CHECK (prep_minutes BETWEEN 1 AND 180)
    )""",
    """CREATE TABLE menu_items (
        id text PRIMARY KEY,
        restaurant_id text NOT NULL REFERENCES restaurants(id),
        name text NOT NULL,
        price numeric(10, 2) NOT NULL CHECK (price > 0),
        UNIQUE (restaurant_id, name)
    )""",
    # load = pending offers + active orders. The CHECK is what makes over-capacity impossible.
    """CREATE TABLE riders (
        id text PRIMARY KEY REFERENCES users(id),
        capacity int NOT NULL DEFAULT 2 CHECK (capacity BETWEEN 1 AND 10),
        load int NOT NULL DEFAULT 0,
        CONSTRAINT rider_load_within_capacity CHECK (load BETWEEN 0 AND capacity)
    )""",
    """CREATE TABLE orders (
        id text PRIMARY KEY,
        customer_id text NOT NULL REFERENCES users(id),
        restaurant_id text NOT NULL REFERENCES restaurants(id),
        rider_id text REFERENCES riders(id),
        status text NOT NULL DEFAULT 'PLACED'
            CHECK (status IN ('PLACED', 'ACCEPTED', 'READY', 'PICKED_UP', 'DELIVERED', 'CANCELLED')),
        payment_status text NOT NULL DEFAULT 'PENDING'
            CHECK (payment_status IN ('PENDING', 'PAID', 'REFUND_PENDING')),
        items jsonb NOT NULL,
        total numeric(10, 2) NOT NULL CHECK (total > 0),
        pickup_lat double precision NOT NULL,
        pickup_lng double precision NOT NULL,
        drop_lat double precision NOT NULL,
        drop_lng double precision NOT NULL,
        address text,
        idempotency_key text NOT NULL,
        request_hash text NOT NULL,
        batched boolean NOT NULL DEFAULT false,
        placed_at timestamptz NOT NULL DEFAULT now(),
        accepted_at timestamptz,
        ready_due_at timestamptz,
        promised_at timestamptz,
        ready_at timestamptz,
        assigned_at timestamptz,
        picked_up_at timestamptz,
        delivered_at timestamptz,
        cancelled_at timestamptz,
        cancel_reason text,
        CONSTRAINT one_order_per_key UNIQUE (customer_id, idempotency_key),
        CONSTRAINT carried_orders_have_a_rider
            CHECK (status NOT IN ('PICKED_UP', 'DELIVERED') OR rider_id IS NOT NULL),
        CONSTRAINT accepted_orders_are_paid
            CHECK (status IN ('PLACED', 'CANCELLED') OR payment_status = 'PAID')
    )""",
    "CREATE INDEX orders_by_customer ON orders (customer_id, placed_at DESC)",
    "CREATE INDEX orders_by_restaurant ON orders (restaurant_id, placed_at DESC)",
    "CREATE INDEX active_orders_by_rider ON orders (rider_id) WHERE status IN ('READY', 'PICKED_UP')",
    "CREATE INDEX waiting_orders ON orders (pickup_lat, pickup_lng) WHERE status = 'READY' AND rider_id IS NULL",
    "CREATE INDEX live_orders ON orders (placed_at) WHERE status NOT IN ('DELIVERED', 'CANCELLED')",
    """CREATE TABLE order_events (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        order_id text NOT NULL REFERENCES orders(id),
        type text NOT NULL,
        actor_role text NOT NULL,
        actor_id text,
        data jsonb NOT NULL DEFAULT '{}',
        at timestamptz NOT NULL DEFAULT now()
    )""",
    "CREATE INDEX events_by_order ON order_events (order_id, id)",
    """CREATE TABLE offers (
        id text PRIMARY KEY,
        order_id text NOT NULL REFERENCES orders(id),
        rider_id text NOT NULL REFERENCES riders(id),
        status text NOT NULL DEFAULT 'PENDING'
            CHECK (status IN ('PENDING', 'ACCEPTED', 'DECLINED', 'EXPIRED', 'REVOKED')),
        round int NOT NULL,
        distance_m int NOT NULL,
        reason text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        expires_at timestamptz NOT NULL,
        responded_at timestamptz
    )""",
    "CREATE UNIQUE INDEX one_pending_offer_per_order ON offers (order_id) WHERE status = 'PENDING'",
    "CREATE UNIQUE INDEX one_accepted_offer_per_order ON offers (order_id) WHERE status = 'ACCEPTED'",
    "CREATE INDEX offers_by_order ON offers (order_id)",
    "CREATE INDEX pending_offers_by_rider ON offers (rider_id) WHERE status = 'PENDING'",
    # The queue. One row per order that needs a rider, written in the transaction that sets READY.
    """CREATE TABLE dispatch_jobs (
        order_id text PRIMARY KEY REFERENCES orders(id),
        run_at timestamptz NOT NULL DEFAULT now(),
        round int NOT NULL DEFAULT 1,
        attempt int NOT NULL DEFAULT 0,
        created_at timestamptz NOT NULL DEFAULT now()
    )""",
    "CREATE INDEX due_jobs ON dispatch_jobs (run_at)",
    """CREATE TABLE payment_events (
        id text PRIMARY KEY,
        type text NOT NULL,
        order_id text,
        payload_hash text NOT NULL,
        result text NOT NULL,
        received_at timestamptz NOT NULL DEFAULT now()
    )""",
]


def upgrade():
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade():
    for table in (
        "payment_events",
        "dispatch_jobs",
        "offers",
        "order_events",
        "orders",
        "riders",
        "menu_items",
        "restaurants",
        "users",
    ):
        op.execute(f"DROP TABLE {table}")
