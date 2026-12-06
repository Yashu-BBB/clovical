from dotenv import load_dotenv
load_dotenv()  
import logging
import time
import hashlib
import asyncio
import sentry_sdk
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
import redis.asyncio as aioredis
import os

from routers import auth, products, orders, shopkeepers, admin, analytics, public, categories, shopkeeper_auth, shopkeeper_panel, product_requests, customer_auth, payments, notifications, cart, microsites_admin
from routers import nimbuspost_webhook, shopkeeper_payouts
from routers.microsite_public import serve_microsite_host
from utils.microsites import classify_host
from utils.db import supabase_admin, run_query, run_blocking
from utils.cache import init_redis, close_redis
from utils.login_throttle import is_blocked as login_ip_blocked

# ─── Logging ───────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s | %(levelname)-7s | %(filename)s:%(lineno)d | %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)

# ─── Sentry ────────────────────────────────────────────────────────────────
SENTRY_DSN = os.getenv("SENTRY_DSN")
if SENTRY_DSN:
    sentry_sdk.init(dsn=SENTRY_DSN, traces_sample_rate=0.1)

# ─── Rate Limiter ──────────────────────────────────────────────────────────
limiter = Limiter(key_func=get_remote_address)

# ─── Visitor IP hash salt (prevents SHA256 rainbow-table lookups on ip_hash) ─
HASH_SALT = os.getenv("SECRET_KEY", "salt")[:16]

# ─── Blocked IPs ───────────────────────────────────────────────────────────
# Moved to utils/login_throttle.py (Redis-backed, in-memory fallback) so the
# block-list survives restarts and is shared across instances — see that
# module's docstring for why.

# ─── NimbusPost background jobs ────────────────────────────────────────────
RETRY_SHIPMENTS_INTERVAL = 5 * 60    # retry_failed_shipments_once()
NIMBUSPOST_POLL_INTERVAL = 15 * 60   # poll_nimbuspost_once() (webhook safety net)
BACKGROUND_INITIAL_DELAY = 60        # let the app finish starting first


async def _acquire_loop_lock(name: str, ttl: int) -> bool:
    """Short SET NX lock so two replicas don't run the same pass at once.
    No Redis (or Redis error) -> just run."""
    try:
        from utils import cache as cache_utils
        client = cache_utils.redis_client
        if client is None:
            return True
        return bool(await client.set(f"lock:nimbuspost:{name}", "1", nx=True, ex=ttl))
    except Exception as e:
        logger.warning(f"NimbusPost {name}: lock check failed, running anyway: {e}")
        return True


async def _nimbuspost_loop(name: str, interval: int, job):
    """Runs `job` (an async callable) every `interval` seconds, forever.
    Never dies: every exception is logged. Does nothing when NimbusPost
    isn't configured. Stops cleanly on cancellation."""
    try:
        await asyncio.sleep(BACKGROUND_INITIAL_DELAY)
        while True:
            try:
                from utils.nimbuspost import is_configured
                if is_configured() and await _acquire_loop_lock(name, max(30, int(interval * 0.8))):
                    result = await job()
                    logger.info(f"NimbusPost {name}: pass finished ({result})")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"NimbusPost {name}: pass failed: {e}", exc_info=True)
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        logger.info(f"NimbusPost {name}: loop stopped")
        raise


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_redis()

    # Warm critical caches on startup
    try:
        from routers.categories import warm_categories_cache
        await warm_categories_cache()
        logger.info("Cache warmed on startup ✅")
    except Exception as e:
        logger.warning(f"Cache warming failed (non-critical): {e}")

    # NimbusPost background jobs: retry failed shipments + safety-net poller
    background_tasks = [
        asyncio.create_task(
            _nimbuspost_loop("retry-shipments", RETRY_SHIPMENTS_INTERVAL, orders.retry_failed_shipments_once)
        ),
        asyncio.create_task(
            _nimbuspost_loop("status-poll", NIMBUSPOST_POLL_INTERVAL, nimbuspost_webhook.poll_nimbuspost_once)
        ),
    ]

    logger.info("App started successfully")
    yield
    for task in background_tasks:
        task.cancel()
    await asyncio.gather(*background_tasks, return_exceptions=True)
    await close_redis()

app = FastAPI(title="clovical", lifespan=lifespan, docs_url=None, redoc_url=None)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# ─── Global Exception Handler ──────────────────────────────────────────────
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(
        f"Unhandled exception on {request.method} {request.url.path}: {exc}",
        exc_info=True
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error. We are looking into it."}
    )


@app.get("/health")
async def health_check():
    """Lightweight health check for UptimeRobot and monitoring."""
    status = {
        "app": "ok",
        "redis": "unknown",
        "db": "unknown"
    }
    # Check Redis
    try:
        from utils.cache import redis_client
        if redis_client:
            await redis_client.ping()
            status["redis"] = "ok"
        else:
            status["redis"] = "disabled"
    except Exception as e:
        status["redis"] = f"error: {str(e)}"
        logger.warning(f"Redis health check failed: {e}")

    # Check Supabase DB
    try:
        await run_query(supabase_admin.table("admins").select("id").limit(1))
        status["db"] = "ok"
    except Exception as e:
        status["db"] = f"error: {str(e)}"
        logger.error(f"DB health check failed: {e}", exc_info=True)

    # Return 200 if app is running even if Redis/DB have issues
    return status

ALLOWED_ORIGINS = [
    "https://www.clovical.in",
    "https://clovical.in",
    "https://clovical.up.railway.app",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]
# Allow an extra origin (e.g. a staging URL) to be added per-deploy without a
# code change.
_extra_origin = os.getenv("EXTRA_ALLOWED_ORIGIN")
if _extra_origin and _extra_origin not in ALLOWED_ORIGINS:
    ALLOWED_ORIGINS.append(_extra_origin)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type", "Authorization"],
    allow_credentials=True,
)

# ─── Middleware: Visitor Tracking + Bot Protection ─────────────────────────
@app.middleware("http")
async def track_and_protect(request: Request, call_next):
    client_ip = request.headers.get("CF-Connecting-IP") or get_remote_address(request)
    ip_hash = hashlib.sha256(f"{HASH_SALT}{client_ip}".encode()).hexdigest()

    # Block IPs (Redis-backed — see utils/login_throttle.py)
    if await login_ip_blocked(client_ip):
        return JSONResponse({"detail": "Too many failed attempts"}, status_code=429)

    # ─── Shop microsite hosts (luckyfashion.clovical.in, ...) ──────────────
    # Handled entirely here, AFTER the IP block above (genuine security) and
    # BEFORE visitor tracking (so shop traffic never pollutes the admin
    # "active visitors" numbers) and WITHOUT calling the rest of the app: a
    # shop host can only ever reach "/", "/robots.txt", "/sitemap.xml" and
    # /static/microsites/*. See routers/microsite_public.py.
    is_microsite, microsite_subdomain = classify_host(request.headers.get("host"))
    if is_microsite:
        return await serve_microsite_host(request, call_next, microsite_subdomain)

    # Log visitors (only customer pages, not static/api/admin).
    # Fire-and-forget: this is best-effort analytics, not something the
    # customer's page render should ever wait on. asyncio.create_task lets
    # the insert happen in the background while call_next proceeds below.
    path = request.url.path
    if (not path.startswith("/static")
            and not path.startswith("/api")
            and not path.startswith("/admin")):
        async def _log_visitor():
            try:
                await run_query(
                    supabase_admin.table("visitors").insert({
                        "page": path,
                        "ip_hash": ip_hash
                    })
                )
            except Exception:
                pass
        asyncio.create_task(_log_visitor())

        async def _track_active():
            try:
                from utils.cache import redis_client
                if redis_client:
                    active_key = f"active_visitor:{ip_hash}"
                    await redis_client.setex(active_key, 300, "1")
            except Exception:
                pass  # Never break main flow
        asyncio.create_task(_track_active())

    start = time.time()
    response = await call_next(request)
    duration = time.time() - start

    if duration > 2:
        logger.warning(f"Slow Supabase/response: {path} took {duration:.2f}s")

    # Request logging
    cache_tag = " [CACHE HIT]" if response.headers.get("X-Cache") == "HIT" else ""
    log_line = f"{request.method} {path} → {response.status_code} ({duration:.2f}s){cache_tag}"
    if response.status_code >= 500:
        logger.error(log_line)
    elif response.status_code >= 400:
        logger.warning(log_line)
    else:
        logger.info(log_line)

    return response

# ─── Middleware: non-www → www canonical redirect ──────────────────────────
# SEO consolidation: clovical.in and www.clovical.in currently serve
# identical content independently, splitting ranking signals between two
# hosts. SITE_URL (routers/public.py) and every canonical/OG tag already
# assume https://www.clovical.in is canonical, so bounce the bare domain
# there permanently. Deliberately scoped to exactly the apex domain — it
# never touches the Railway internal hostname or localhost, so local dev,
# health checks, and existing www.clovical.in traffic are unaffected; a
# visitor on the non-www URL gets one seamless extra hop and lands on the
# same page (path + query string preserved) on www.
#
# Registered last (Starlette runs the most-recently-added `@app.middleware`
# outermost/first), so a non-www hit is redirected immediately — before it
# reaches visitor-tracking/rate-limiting above or any router below.
NON_WWW_HOST = "clovical.in"
WWW_ORIGIN = "https://www.clovical.in"

@app.middleware("http")
async def redirect_non_www_to_www(request: Request, call_next):
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if host == NON_WWW_HOST:
        target = f"{WWW_ORIGIN}{request.url.path}"
        if request.url.query:
            target += f"?{request.url.query}"
        return RedirectResponse(url=target, status_code=301)
    return await call_next(request)

# ─── Static Files & Templates ──────────────────────────────────────────────
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")
from utils.asset_version import ASSET_VERSION
templates.env.globals["ASSET_V"] = ASSET_VERSION

# ─── Routers ──────────────────────────────────────────────────────────────
app.include_router(public.router)
app.include_router(auth.router, prefix="/api/auth")
app.include_router(product_requests.router, prefix="/api/requests")
app.include_router(orders.router, prefix="/api/orders")
app.include_router(shopkeepers.router, prefix="/api/shopkeepers")
app.include_router(admin.router, prefix="/api/admin")
app.include_router(analytics.router, prefix="/api/analytics")
app.include_router(categories.router, prefix="/api/categories")
app.include_router(shopkeeper_auth.router, prefix="/api/shopkeeper-auth")
app.include_router(shopkeeper_panel.router, prefix="/api/shopkeeper")
app.include_router(products.router, prefix="/api/products")
app.include_router(customer_auth.router, prefix="/api/customer-auth")
app.include_router(payments.router, prefix="/api/payments/cashfree")
app.include_router(notifications.router, prefix="/api/notifications")
app.include_router(cart.router, prefix="/api/cart")
app.include_router(microsites_admin.router, prefix="/api/admin/microsites")
app.include_router(shopkeeper_payouts.router, prefix="/api/admin/shopkeeper-payouts")
app.include_router(nimbuspost_webhook.router)  # public webhook: /api/nimbuspost/webhook (prefix set in the router)
app.include_router(nimbuspost_webhook.admin_router, prefix="/api/admin/nimbuspost")