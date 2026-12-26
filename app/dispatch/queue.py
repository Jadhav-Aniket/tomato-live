"""Dispatch queue in Postgres. Enqueueing joins the caller's transaction, so READY and its job commit together."""

from datetime import timedelta

from app.db import Conn, Record

CHANNEL = "dispatch"


async def enqueue(conn: Conn, order_id: str) -> None:
    """Add the job, or make the existing one due now."""
    await conn.execute(
        "INSERT INTO dispatch_jobs (order_id) VALUES ($1) ON CONFLICT (order_id) DO UPDATE SET run_at = now()", order_id
    )
    await conn.execute("SELECT pg_notify($1, '')", CHANNEL)


async def claim(conn: Conn) -> Record | None:
    """Lock one due job until the transaction ends. A crashed worker's lock vanishes with its connection.

    Oldest order first, which is what matters when riders are scarce."""
    return await conn.fetchrow(
        """SELECT * FROM dispatch_jobs WHERE run_at <= now()
           ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED"""
    )


async def reschedule(conn: Conn, order_id: str, seconds: float, *, round_: int, attempt: int) -> None:
    await conn.execute(
        "UPDATE dispatch_jobs SET run_at = now() + $2, round = $3, attempt = $4 WHERE order_id = $1",
        order_id,
        timedelta(seconds=seconds),
        round_,
        attempt,
    )


async def remove(conn: Conn, order_id: str) -> None:
    await conn.execute("DELETE FROM dispatch_jobs WHERE order_id = $1", order_id)
