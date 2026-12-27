import logging
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app import cache, db, errors
from app.auth import router as auth
from app.evalhooks import router as evalhooks
from app.ops import router as ops
from app.orders import router as orders
from app.payments import router as payments
from app.riders import router as riders
from app.support import router as support
from app.tracking import router as tracking
from app.tracking.hub import hub

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await db.connect()
    await auth.ensure_admin()
    await auth.ensure_demo_accounts()
    await hub.start()
    yield
    await hub.stop()
    await cache.close()
    await db.close()


app = FastAPI(
    title="Tomato Live",
    description="Order dispatch and live tracking. Errors always look like "
    '`{"error": {"code", "message", "details", "request_id"}}`.',
    version="1.0.0",
    lifespan=lifespan,
    responses={code: {"model": errors.ErrorResponse} for code in (401, 403, 404, 409, 422, 429)},
)
errors.install(app)


@app.middleware("http")
async def request_id(request: Request, call_next):
    request.state.request_id = uuid.uuid4().hex[:16]
    response = await call_next(request)
    response.headers["X-Request-Id"] = request.state.request_id
    return response


for module in (auth, orders, payments, riders, tracking, support, ops, evalhooks):
    app.include_router(module.router)


@app.get("/", include_in_schema=False)
async def root():
    return RedirectResponse("/docs")


@app.get("/healthz", tags=["health"])
async def health():
    """200 only when Postgres and Redis both answer."""
    checks = {}
    for name, probe in (("postgres", lambda: db.pool().fetchval("SELECT 1")), ("redis", lambda: cache.redis().ping())):
        try:
            await probe()
            checks[name] = "ok"
        except Exception:
            checks[name] = "down"
    healthy = all(v == "ok" for v in checks.values())
    return JSONResponse({"status": "ok" if healthy else "degraded", **checks}, 200 if healthy else 503)
