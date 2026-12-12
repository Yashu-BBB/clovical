"""
Public side of the shop microsites (luckyfashion.clovical.in, ...).

NOT an APIRouter. main.py's `track_and_protect` middleware calls
`serve_microsite_host()` for every request whose Host is a shop subdomain, and
returns its response WITHOUT calling the rest of the app. That is what makes
the rule "a shop host serves only /, /robots.txt, /sitemap.xml and its static
assets" a guarantee rather than a convention: /admin, /api/*, /shopkeeper,
/cart, /checkout, /my-orders, payment webhooks, /health ... are simply not
reachable from a shop host, because the main routers are never consulted.
(The one data endpoint a shop host serves is GET /cart-items, for the cart
panel in the shop header.)
"""

import logging
import time
from typing import Optional
from xml.sax.saxutils import escape as xml_escape

from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from routers.public import render, SITE_URL
from utils import microsites as ms

logger = logging.getLogger(__name__)

_SAFE_METHODS = ("GET", "HEAD")


def _not_found() -> Response:
    """Clean, minimal 404 for every path a shop host does not serve."""
    return PlainTextResponse("Not Found", status_code=404)


def _shop_not_found(request: Request) -> Response:
    """The branded 'shop not found' page (unknown subdomain on '/')."""
    response = render("microsites/404.html", request, clovical_base_url=SITE_URL)
    response.status_code = 404
    return response


# ─── Shop page ─────────────────────────────────────────────────────────────

async def _shop_page(request: Request, subdomain: str) -> Response:
    data = await ms.get_page_data(subdomain)
    if not data:
        return _shop_not_found(request)

    microsite = data["microsite"]
    locations = data["locations"]

    products = ms.build_product_view_models(data["products"], SITE_URL)
    categories = ms.build_category_summary(products)
    genders = ms.build_gender_list(products)

    meta_title = microsite.get("meta_title") or f"{microsite['brand_name']} | Shop on Clovical"
    if not microsite.get("meta_title") and locations:
        meta_title = f"{microsite['brand_name']} - {locations[0]['location_name']} | Shop on Clovical"
    meta_description = microsite.get("meta_description") or (
        f"Browse {microsite['brand_name']}'s latest collection and shop securely on Clovical."
    )

    canonical_url = f"{ms.canonical_origin(subdomain)}/"

    # render() (routers/public.py) supplies ASSET_V + site_url; we override
    # canonical_url so it is built from the shop's OWN host, not SITE_URL.
    return render(
        ms.TEMPLATE_FILES[ms.resolve_template_id(microsite)],
        request,
        microsite=microsite,
        locations=locations,
        products=products,
        categories=categories,
        genders=genders,
        has_active_discount=any(p.get("discount_pct") for p in products),
        featured_product=products[0] if products else None,
        meta_title=meta_title,
        meta_description=meta_description,
        meta_keywords=microsite.get("meta_keywords"),
        clovical_base_url=SITE_URL,          # footer credit + legal links -> main site
        subdomain=subdomain,
        canonical_url=canonical_url,
        ld_json_blocks=ms.build_structured_data(microsite, locations, canonical_url),
    )


# ─── Cart panel data ───────────────────────────────────────────────────────

_NO_STORE = {"Cache-Control": "no-store"}


async def _cart_items(request: Request, subdomain: str) -> Response:
    """GET /cart-items — this visitor's cart, split into this shop's lines and
    a bare quantity for every other shop. Reads the (untrusted) "clovical_mc"
    cookie; never uses the shop page cache; never cacheable."""
    lines = ms.parse_cart_cookie(request.cookies.get(ms.CART_COOKIE_NAME))
    if not lines:                       # no cookie / nothing valid: no DB work at all
        return JSONResponse(ms.EMPTY_CART_PAYLOAD, headers=_NO_STORE)
    try:
        payload = await ms.get_cart_payload(subdomain, lines)
    except Exception as e:
        # Handled here (not by the dispatcher's generic 503) so the error
        # response is no-store too.
        logger.error(f"Microsite cart-items failed [{subdomain}]: {e}", exc_info=True)
        return JSONResponse({"detail": "Temporarily unavailable"}, status_code=503, headers=_NO_STORE)
    if payload is None:
        return JSONResponse({"detail": "Not Found"}, status_code=404, headers=_NO_STORE)
    return JSONResponse(payload, headers=_NO_STORE)


# ─── robots.txt / sitemap.xml (per shop host) ──────────────────────────────

def _robots(subdomain: str) -> Response:
    # Built from the validated subdomain + BASE_DOMAIN, never from the raw
    # Host header, so nothing request-controlled is echoed back.
    lines = [
        "User-agent: *",
        "Allow: /",
        "",
        f"Sitemap: {ms.canonical_origin(subdomain)}/sitemap.xml",
    ]
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain")


def _lastmod(*candidates: Optional[str]) -> Optional[str]:
    for value in candidates:
        if value:
            return str(value)[:10]
    return None


async def _sitemap(subdomain: str) -> Response:
    data = await ms.get_page_data(subdomain)
    if not data:
        return _not_found()
    microsite = data["microsite"]
    loc = f"{ms.canonical_origin(subdomain)}/"
    lastmod = _lastmod(microsite.get("updated_at"), microsite.get("created_at"))
    lastmod_tag = f"<lastmod>{xml_escape(lastmod)}</lastmod>" if lastmod else ""
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<url><loc>{xml_escape(loc)}</loc>{lastmod_tag}</url>"
        "</urlset>"
    )
    return Response(content=xml, media_type="application/xml")


# ─── Dispatcher ────────────────────────────────────────────────────────────

async def serve_microsite_host(request: Request, call_next, subdomain: Optional[str]) -> Response:
    """
    Entry point for every request on a shop host.
    `subdomain` is None for shop-class hosts that can never be a real shop
    (e.g. a.b.clovical.in) -> everything is a 404.
    """
    path, method = request.url.path, request.method
    start = time.time()

    if (
        method in _SAFE_METHODS
        and path.startswith(ms.MICROSITE_STATIC_PREFIX)
        and ".." not in path
    ):
        # Only /static/microsites/* is exposed; /static/css/admin.css,
        # /static/js/..., /static/sw.js etc. fall through to the 404 below.
        return await call_next(request)

    try:
        if subdomain is None or method not in _SAFE_METHODS:
            response = _not_found()
        elif path == "/":
            response = await _shop_page(request, subdomain)
        elif path == "/cart-items":
            response = await _cart_items(request, subdomain)
        elif path == "/robots.txt":
            response = _robots(subdomain)
        elif path == "/sitemap.xml":
            response = await _sitemap(subdomain)
        else:
            response = _not_found()
    except Exception as e:
        logger.error(f"Microsite request failed [{subdomain}] {method} {path}: {e}", exc_info=True)
        return PlainTextResponse(
            "Temporarily unavailable. Please try again shortly.",
            status_code=503, headers={"Retry-After": "30"},
        )

    log_line = (f"[microsite:{subdomain}] {method} {path} → "
                f"{response.status_code} ({time.time() - start:.2f}s)")
    (logger.warning if response.status_code >= 400 else logger.info)(log_line)
    return response