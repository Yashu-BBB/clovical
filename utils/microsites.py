"""
Shop microsites (luckyfashion.clovical.in etc.) — shared helpers.

Everything the microsite feature needs that is NOT an HTTP handler lives here:

  1. Host classification     -> is this request for a shop subdomain or for the
                                main site? (used by the middleware in main.py)
  2. Subdomain validation    -> used by the admin API on create
  3. DB helpers              -> the `microsites` / `microsite_locations` tables
                                plus ONE read-only, explicit-column product query
  4. Cached page data        -> two-layer (memory + Redis) cache, ~60s TTL
  5. View-model + JSON-LD builders for the public shop templates

SAFETY RULES (carried over from the standalone microsites app, tightened):
  * This module only WRITES to `microsites` and `microsite_locations`.
    `products` / `shopkeepers` are read-only here.
  * The main app's Supabase client is the service-role client, so a
    `select("*")` on `products` would return PRIVATE columns
    (shopkeeper_price, shopkeeper_code, ...). Public pages therefore use
    PUBLIC_PRODUCT_COLUMNS below and NOTHING else. Never widen that list
    without checking it against schema.sql.
"""

import json
import logging
import os
import re
import uuid
from typing import Optional
from urllib.parse import unquote

from utils.db import supabase_admin, run_query
from utils.stock_utils import allocate_stock
from utils.cache import (
    cache_get, cache_set, cache_clear_pattern, mem_clear_pattern,
    two_layer_get, two_layer_set, two_layer_clear_pattern,
)

logger = logging.getLogger(__name__)

# ─── Config ────────────────────────────────────────────────────────────────
# The ONLY new environment variable for the merge (optional). Shop pages live
# at <subdomain>.<BASE_DOMAIN>.
BASE_DOMAIN = (os.getenv("BASE_DOMAIN") or "clovical.in").strip().lower().lstrip(".")

# Subdomains that always belong to the MAIN site / infrastructure. They are
# never served as a shop and can never be created as one.
RESERVED_SUBDOMAINS = frozenset({
    "www", "admin", "api", "mail", "static", "app",
    "ftp", "smtp", "imap", "pop", "pop3", "webmail",
    "cdn", "assets", "status", "support", "staging", "dev", "test",
    "ns1", "ns2", "clovical",
})

# Hosts that are never microsite hosts, whatever BASE_DOMAIN is set to.
_INTERNAL_HOST_SUFFIXES = (".up.railway.app", ".railway.app", ".railway.internal")
_INTERNAL_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1"})

_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

MICROSITE_STATIC_PREFIX = "/static/microsites/"

# ─── Template variants ─────────────────────────────────────────────────────
# template_id is stored per microsite. Unset/unknown values fall back to
# "classic" so microsites created before the column existed still render.
TEMPLATE_FILES = {
    "classic": "microsites/microsites.html",
    "vantage": "microsites/microsite_vantage.html",
    "drft": "microsites/microsite_drft.html",
    "atelier": "microsites/microsite_atelier.html",
}
TEMPLATE_CHOICES = [
    ("classic", "Classic (original design)"),
    ("vantage", "Vantage \u2014 pastel hero with sale countdown"),
    ("drft", "DRFT \u2014 bold split-hero streetwear style"),
    ("atelier", "Atelier \u2014 editorial lookbook with serif type"),
]
DEFAULT_TEMPLATE_ID = "classic"


def resolve_template_id(microsite: dict) -> str:
    template_id = (microsite or {}).get("template_id") or DEFAULT_TEMPLATE_ID
    return template_id if template_id in TEMPLATE_FILES else DEFAULT_TEMPLATE_ID


# ═══════════════════════════════════════════════════════════════════════════
# 1. Host classification
# ═══════════════════════════════════════════════════════════════════════════

def normalize_host(raw_host: Optional[str]) -> str:
    """'LuckyFashion.Clovical.in:443' -> 'luckyfashion.clovical.in'."""
    host = (raw_host or "").strip().lower()
    if host.startswith("["):          # IPv6 literal -> never a shop host
        return ""
    host = host.split(":")[0].rstrip(".")
    return host


def classify_host(raw_host: Optional[str]) -> tuple[bool, Optional[str]]:
    """
    Returns (is_microsite_host, subdomain).

      main host (www.clovical.in, clovical.in, *.up.railway.app, localhost,
                 127.0.0.1, admin./api./mail./... reserved names)
                                           -> (False, None)
      shop host (luckyfashion.clovical.in, luckyfashion.localhost)
                                           -> (True, "luckyfashion")
      shop-class host that can never be a real shop
      (a.b.clovical.in, bad_label.clovical.in)
                                           -> (True, None)   # always 404

    Anything under the base domain that is not reserved is treated as shop
    traffic, so it can NEVER fall through to the main site's routes.
    """
    host = normalize_host(raw_host)
    if not host or host in _INTERNAL_HOSTS or host.endswith(_INTERNAL_HOST_SUFFIXES):
        return False, None
    if host == BASE_DOMAIN:
        return False, None

    if host.endswith("." + BASE_DOMAIN):
        sub = host[: -(len(BASE_DOMAIN) + 1)]
    elif host.endswith(".localhost"):                 # local testing
        sub = host[: -len(".localhost")]
    else:
        return False, None

    if sub in RESERVED_SUBDOMAINS:
        return False, None
    if not _LABEL_RE.match(sub):                      # empty, multi-level, odd chars
        return True, None
    return True, sub


def validate_subdomain(raw: str) -> tuple[Optional[str], Optional[str]]:
    """Returns (clean_subdomain, error). Lowercase letters, digits and hyphens
    only; 1-63 chars; no leading/trailing hyphen; not reserved."""
    sub = (raw or "").strip().lower()
    if not sub:
        return None, "Subdomain is required."
    if not _LABEL_RE.match(sub):
        return None, ("Subdomain may contain only lowercase letters, numbers and "
                      "hyphens (no leading/trailing hyphen, max 63 characters).")
    if sub in RESERVED_SUBDOMAINS:
        return None, f"'{sub}' is a reserved name and cannot be used."
    return sub, None


def canonical_origin(subdomain: str) -> str:
    return f"https://{subdomain}.{BASE_DOMAIN}"


# ═══════════════════════════════════════════════════════════════════════════
# 2. DB helpers  (service-role client -> keep column lists explicit!)
# ═══════════════════════════════════════════════════════════════════════════

# PUBLIC product fields only. The templates need: id, name, image, gender,
# category, our_price, mrp. The stock fields are used ONLY to hide sold-out
# products and never reach a template.
# NEVER add shopkeeper_price, shopkeeper_code, shopkeeper_id, view_count, ...
PUBLIC_PRODUCT_COLUMNS = (
    "id,name,image,images,gender,category,our_price,mrp,stock,size_stock,color_stock"
)


async def list_microsites() -> list:
    res = await run_query(
        supabase_admin.table("microsites").select("*").order("created_at", desc=True)
    )
    return res.data or []


async def get_microsite_by_subdomain(subdomain: str) -> Optional[dict]:
    res = await run_query(
        supabase_admin.table("microsites").select("*").eq("subdomain", subdomain.lower()).limit(1)
    )
    data = res.data or []
    return data[0] if data else None


async def get_microsite_by_id(microsite_id: str) -> Optional[dict]:
    res = await run_query(
        supabase_admin.table("microsites").select("*").eq("id", microsite_id).limit(1)
    )
    data = res.data or []
    return data[0] if data else None


async def create_microsite(fields: dict) -> dict:
    res = await run_query(supabase_admin.table("microsites").insert(fields))
    return res.data[0]


async def update_microsite(microsite_id: str, fields: dict) -> Optional[dict]:
    res = await run_query(supabase_admin.table("microsites").update(fields).eq("id", microsite_id))
    return res.data[0] if res.data else None


async def delete_microsite(microsite_id: str) -> None:
    # Child locations first (no DB-level cascade is assumed), then the shop.
    await run_query(supabase_admin.table("microsite_locations").delete().eq("microsite_id", microsite_id))
    await run_query(supabase_admin.table("microsites").delete().eq("id", microsite_id))


async def count_locations_by_microsite() -> dict:
    """{microsite_id: number_of_locations} in ONE query (the old admin list
    ran one query per microsite)."""
    res = await run_query(supabase_admin.table("microsite_locations").select("microsite_id"))
    counts: dict = {}
    for row in (res.data or []):
        counts[row["microsite_id"]] = counts.get(row["microsite_id"], 0) + 1
    return counts


async def list_locations_for_microsite(microsite_id: str) -> list:
    res = await run_query(
        supabase_admin.table("microsite_locations")
        .select("*").eq("microsite_id", microsite_id).order("created_at")
    )
    return res.data or []


async def get_location_by_id(location_id: str) -> Optional[dict]:
    res = await run_query(
        supabase_admin.table("microsite_locations").select("*").eq("id", location_id).limit(1)
    )
    data = res.data or []
    return data[0] if data else None


async def create_location(fields: dict) -> dict:
    res = await run_query(supabase_admin.table("microsite_locations").insert(fields))
    return res.data[0]


async def update_location(location_id: str, fields: dict) -> Optional[dict]:
    res = await run_query(
        supabase_admin.table("microsite_locations").update(fields).eq("id", location_id)
    )
    return res.data[0] if res.data else None


async def delete_location(location_id: str) -> None:
    await run_query(supabase_admin.table("microsite_locations").delete().eq("id", location_id))


async def shopkeeper_exists(shopkeeper_id: int) -> bool:
    """Read-only existence check. Selects `id` only (shopkeeper rows hold
    login credentials)."""
    res = await run_query(
        supabase_admin.table("shopkeepers").select("id").eq("id", shopkeeper_id).limit(1)
    )
    return bool(res.data)


async def shopkeeper_names(shopkeeper_ids: list) -> dict:
    """{id: shop_name} for the admin locations table. Selects id + shop_name only."""
    ids = _coerce_int_ids(shopkeeper_ids)
    if not ids:
        return {}
    res = await run_query(
        supabase_admin.table("shopkeepers").select("id,shop_name").in_("id", ids)
    )
    return {row["id"]: row.get("shop_name") for row in (res.data or [])}


def _coerce_int_ids(values) -> list:
    """microsite_locations.shopkeeper_id is TEXT, products.shopkeeper_id is an
    INTEGER. Coerce + de-duplicate; skip anything that is not an integer."""
    out, seen = [], set()
    for v in values or []:
        try:
            i = int(str(v).strip())
        except (TypeError, ValueError):
            continue
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


def _product_is_in_stock(product: dict) -> bool:
    """Same rule as the standalone app: an integer `stock` decides; otherwise
    any positive per-size count; if nothing can be determined, show it."""
    stock = product.get("stock")
    if stock is not None:
        try:
            return int(stock) > 0
        except (TypeError, ValueError):
            pass
    size_stock = product.get("size_stock")
    if isinstance(size_stock, dict) and size_stock:
        for qty in size_stock.values():
            try:
                if int(qty) > 0:
                    return True
            except (TypeError, ValueError):
                continue
        return False
    return True


async def get_public_products_for_shopkeepers(shopkeeper_ids: list) -> list:
    """In-stock products for the given shopkeepers, PUBLIC COLUMNS ONLY."""
    ids = _coerce_int_ids(shopkeeper_ids)
    if not ids:
        return []
    res = await run_query(
        supabase_admin.table("products").select(PUBLIC_PRODUCT_COLUMNS).in_("shopkeeper_id", ids)
    )
    return [p for p in (res.data or []) if _product_is_in_stock(p)]


# ═══════════════════════════════════════════════════════════════════════════
# 3. Cached page data  (Layer 1 memory + Layer 2 Redis, ~60s)
# ═══════════════════════════════════════════════════════════════════════════

PAGE_CACHE_TTL = 60
CACHE_PATTERN = "microsites:*"          # trailing wildcard is REQUIRED by Redis KEYS


def _page_key(subdomain: str) -> str:
    return f"microsites:page:{subdomain}"


def _missing_key(subdomain: str) -> str:
    return f"microsites:missing:{subdomain}"


async def get_page_data(subdomain: str) -> Optional[dict]:
    """
    {"microsite": row, "locations": [rows], "products": [public product rows]}
    or None if no such shop.

    Unknown subdomains are remembered for the same TTL, in REDIS ONLY. The
    wildcard DNS means anyone can request random-name.clovical.in; remembering
    those misses stops a flood from hammering Supabase, and keeping them out
    of the in-memory layer stops it from growing without bound.
    """
    key = _page_key(subdomain)
    cached = await two_layer_get(key)
    if cached is not None:
        return cached
    if await cache_get(_missing_key(subdomain)) is not None:
        return None

    microsite = await get_microsite_by_subdomain(subdomain)
    if not microsite:
        await cache_set(_missing_key(subdomain), {"missing": True}, ttl=PAGE_CACHE_TTL)
        return None

    locations = await list_locations_for_microsite(microsite["id"])
    products = await get_public_products_for_shopkeepers(
        [loc.get("shopkeeper_id") for loc in locations]
    )
    data = {"microsite": microsite, "locations": locations, "products": products}
    await two_layer_set(key, data, redis_ttl=PAGE_CACHE_TTL, mem_ttl=PAGE_CACHE_TTL)
    return data


async def invalidate_microsite_cache() -> None:
    """Call after ANY admin write to microsites / microsite_locations.

    Clears the shop page cache AND the plan caches (utils/plans.py keeps its
    plan map under "microsites:*"). It also clears the storefront product
    caches, because which products are listed on browse/search/home and the
    can_order flag on the product page both depend on a shop's plan."""
    await two_layer_clear_pattern(CACHE_PATTERN)
    await cache_clear_pattern("products:*")
    await two_layer_clear_pattern("products:filter-options:*")
    mem_clear_pattern("product:")


# ═══════════════════════════════════════════════════════════════════════════
# 4. View models + structured data (pure functions)
# ═══════════════════════════════════════════════════════════════════════════

def _to_number(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _discount_pct(mrp, our_price) -> Optional[int]:
    mrp_n, price_n = _to_number(mrp), _to_number(our_price)
    if mrp_n is None or price_n is None:
        return None
    if mrp_n > price_n > 0:
        return round((mrp_n - price_n) / mrp_n * 100)
    return None


def _format_price(value) -> Optional[str]:
    n = _to_number(value)
    if n is None:
        return None
    return f"\u20b9{n:,.0f}"


def _first_image(p: dict) -> Optional[str]:
    if p.get("image"):
        return p["image"]
    images = p.get("images")
    if isinstance(images, list):
        for url in images:
            if url:
                return url
    return None


def build_product_view_models(raw_products: list, site_url: str) -> list:
    """
    Raw public rows -> the dicts every shop template renders from. The
    templates only ever see the keys built here, so even a row that somehow
    carried an extra column could not reach the HTML.
    Product links always point at the MAIN site: <site_url>/product/<id>.
    """
    products = []
    for p in raw_products:
        our_price, mrp = p.get("our_price"), p.get("mrp")
        discount_pct = _discount_pct(mrp, our_price)
        products.append({
            "id": p.get("id"),
            "name": p.get("name"),
            "image_url": _first_image(p),
            "product_url": f"{site_url}/product/{p.get('id')}",
            "our_price": our_price,
            "mrp": mrp,
            "price_display": _format_price(our_price),
            "mrp_display": _format_price(mrp) if discount_pct else None,
            "discount_pct": discount_pct,
            "category": (p.get("category") or "").strip() or None,
            "gender": (p.get("gender") or "").strip() or None,
        })
    return products


def build_category_summary(products: list) -> list:
    by_category: dict = {}
    for p in products:
        cat = p.get("category")
        if not cat:
            continue
        entry = by_category.setdefault(cat, {"name": cat, "count": 0, "max_discount": 0})
        entry["count"] += 1
        if p.get("discount_pct"):
            entry["max_discount"] = max(entry["max_discount"], p["discount_pct"])
    return sorted(by_category.values(), key=lambda c: -c["count"])


def build_gender_list(products: list) -> list:
    return sorted({p["gender"] for p in products if p.get("gender")})


def ld_json(data: dict) -> str:
    """
    JSON for a <script type="application/ld+json"> block, rendered with
    `| safe` in microsites/base.html (autoescape would turn quotes into
    &#34; and break the JSON). It is safe because every character that could
    end or confuse the script element — < > & and U+2028/2029 — is emitted as
    a \\uXXXX escape, which JSON parsers decode back to the original text.
    """
    return (
        json.dumps(data, ensure_ascii=False)
        .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    )


_PHONE_RE = re.compile(r"^\+?[\d\s\-()]{7,20}$")


def build_structured_data(microsite: dict, locations: list, canonical_url: str) -> list:
    """Organization for the brand + one ClothingStore per location. Deliberately
    NO aggregateRating/review markup (admin-typed ratings on a business's own
    page are ineligible for Google rich results)."""
    org_id = f"{canonical_url}#organization"
    org = {
        "@context": "https://schema.org",
        "@type": "Organization",
        "@id": org_id,
        "name": microsite["brand_name"],
        "url": canonical_url,
    }
    if microsite.get("logo_url"):
        org["logo"] = microsite["logo_url"]
    if microsite.get("meta_description"):
        org["description"] = microsite["meta_description"]
    if microsite.get("instagram_url"):
        org["sameAs"] = [microsite["instagram_url"]]
    blocks = [org]

    for loc in locations:
        store = {
            "@context": "https://schema.org",
            "@type": "ClothingStore",
            "@id": f"{canonical_url}#loc-{loc['id']}",
            "name": f"{microsite['brand_name']} - {loc['location_name']}",
            "url": canonical_url,
            "parentOrganization": {"@id": org_id},
        }
        if microsite.get("logo_url"):
            store["image"] = microsite["logo_url"]
        if loc.get("address_text"):
            store["address"] = {
                "@type": "PostalAddress",
                "streetAddress": loc["address_text"],
                "addressCountry": "IN",
            }
        contact = (loc.get("contact_info") or "").strip()
        if contact and _PHONE_RE.match(contact):      # free text: only real-looking phone numbers
            store["telephone"] = contact
        if loc.get("maps_url"):
            store["hasMap"] = loc["maps_url"]
        blocks.append(store)
    return [ld_json(b) for b in blocks]

# ═══════════════════════════════════════════════════════════════════════════
# 5. Cart panel  (GET /cart-items on a shop host)
# ═══════════════════════════════════════════════════════════════════════════
#
# The main site mirrors the cart into the "clovical_mc" cookie (static/js/
# shared.js -> CartCookie): encodeURIComponent(JSON) of [[id, size, color, qty]]
# lines, max 20. ANYONE can send any value for that cookie, so it is parsed
# defensively and every fact in the response comes from the database, never
# from the cookie (which only says WHICH products/variants and how many).
#
# Deliberately NOT cached: this reads the visitor's cart, so it never touches
# get_page_data()'s memory/Redis layers.

CART_COOKIE_NAME = "clovical_mc"
CART_COOKIE_MAX_RAW = 4096        # bytes of cookie VALUE we are willing to parse
CART_MAX_LINES = 20
CART_MAX_QTY = 100                # same cap as /api/products/stock-check
_CART_TEXT_MAX = 50               # size / colour labels

# INTERNAL column list for this one query — it is NOT PUBLIC_PRODUCT_COLUMNS.
# shopkeeper_id is needed to decide which shop a line belongs to, and
# variant_stock is needed by allocate_stock(). Neither is ever returned: the
# payload is built field by field in build_cart_payload().
_CART_PRODUCT_COLUMNS = (
    "id,name,image,images,our_price,shopkeeper_id,stock,size_stock,color_stock,variant_stock"
)


def parse_cart_cookie(raw) -> list:
    """Untrusted cookie value -> [{"id", "size", "color", "qty"}], at most 20
    clean lines. Anything malformed is dropped; this never raises."""
    if not isinstance(raw, str) or not raw or len(raw) > CART_COOKIE_MAX_RAW:
        return []
    try:
        data = json.loads(unquote(raw))
    except (ValueError, RecursionError):
        return []
    if not isinstance(data, list):
        return []
    lines = []
    for row in data[:CART_MAX_LINES]:
        if not isinstance(row, list) or len(row) != 4:
            continue
        pid, size, color, qty = row
        if not all(isinstance(x, str) for x in (pid, size, color)):
            continue
        if isinstance(qty, bool) or not isinstance(qty, int):
            continue
        if len(size) > _CART_TEXT_MAX or len(color) > _CART_TEXT_MAX:
            continue
        try:
            pid = str(uuid.UUID(pid))
        except (ValueError, AttributeError, TypeError):
            continue
        lines.append({"id": pid, "size": size, "color": color,
                      "qty": max(1, min(CART_MAX_QTY, qty))})
    return lines


async def get_microsite_id_uncached(subdomain: str) -> Optional[str]:
    """`id` only, straight from the DB (no page cache)."""
    res = await run_query(
        supabase_admin.table("microsites").select("id").eq("subdomain", subdomain.lower()).limit(1)
    )
    data = res.data or []
    return data[0]["id"] if data else None


async def get_shopkeeper_ids_uncached(microsite_id: str) -> list:
    """The shop's shopkeeper_ids (its locations'), straight from the DB."""
    res = await run_query(
        supabase_admin.table("microsite_locations").select("shopkeeper_id").eq("microsite_id", microsite_id)
    )
    return _coerce_int_ids([r.get("shopkeeper_id") for r in (res.data or [])])


def build_cart_payload(lines: list, product_rows: list, shop_shopkeeper_ids: list) -> dict:
    """
    lines: parse_cart_cookie() output, in cart order. product_rows: rows
    selected with _CART_PRODUCT_COLUMNS. Returns

        {"items": [this shop's lines, sold-out ones included],
         "other_qty": units from every other shop (a bare number),
         "total_qty": all of the above}

    Lines whose product no longer exists are ignored everywhere. Only public
    fields reach `items`.
    """
    products = {str(r["id"]).lower(): r for r in product_rows}
    granted = allocate_stock(products, lines)       # same sharing rules as checkout
    shop_ids = set(_coerce_int_ids(shop_shopkeeper_ids))

    items, other_qty = [], 0
    for line, got in zip(lines, granted):
        p = products.get(line["id"])
        if p is None:
            continue
        owner = _coerce_int_ids([p.get("shopkeeper_id")])
        if owner and owner[0] in shop_ids:
            price = _to_number(p.get("our_price"))
            items.append({
                "name": p.get("name"),
                "image": _first_image(p),
                "price": price,
                "price_display": _format_price(price),
                "size": line["size"],
                "color": line["color"],
                "qty": line["qty"],
                "sold_out": got <= 0,
            })
        else:
            other_qty += line["qty"]
    mine = sum(i["qty"] for i in items)
    return {"items": items, "other_qty": other_qty, "total_qty": mine + other_qty}


EMPTY_CART_PAYLOAD = {"items": [], "other_qty": 0, "total_qty": 0}


async def get_cart_payload(subdomain: str, lines: list) -> Optional[dict]:
    """None if there is no such shop. `lines` must be non-empty."""
    microsite_id = await get_microsite_id_uncached(subdomain)
    if not microsite_id:
        return None
    shop_ids = await get_shopkeeper_ids_uncached(microsite_id)
    pids = list(dict.fromkeys(l["id"] for l in lines))
    res = await run_query(
        supabase_admin.table("products").select(_CART_PRODUCT_COLUMNS).in_("id", pids)
    )
    return build_cart_payload(lines, res.data or [], shop_ids)