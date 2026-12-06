import json
import uuid
from datetime import datetime, timezone
from urllib.parse import urlencode
from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from utils.auth_utils import get_admin_from_request, get_shopkeeper_from_request
from utils.nimbuspost import is_configured as nimbuspost_is_configured
from utils.db import supabase_admin, run_query
from utils.asset_version import ASSET_VERSION
from utils.microsites import TEMPLATE_CHOICES, BASE_DOMAIN

router = APIRouter()
templates = Jinja2Templates(directory="templates")
templates.env.globals["ASSET_V"] = ASSET_VERSION

SITE_URL = "https://www.clovical.in"
SUPPORT_EMAIL = "eclovical@gmail.com"  # same address published on the home page and T&C
ORG_ID = f"{SITE_URL}/#organization"  # stable @id so JSON-LD entities can reference the Organization


def render(template: str, request: Request, **ctx):
    # `site_url` + `canonical_url` are injected for every page so templates
    # can build a correct canonical/OG URL off one source of truth (SITE_URL)
    # instead of hardcoding the domain in each .html file. Query params are
    # deliberately dropped from the canonical (filters/search/sort on listing
    # pages shouldn't create separate indexable URLs).
    ctx.setdefault("site_url", SITE_URL)
    ctx.setdefault("canonical_url", f"{SITE_URL}{request.url.path}")
    return templates.TemplateResponse(template, {"request": request, **ctx})


def _ld_json(data: dict) -> str:
    """Serialize a dict to a JSON-LD-safe string for embedding inside a
    <script type="application/ld+json"> block. Escapes '</' so a value
    can never prematurely close the surrounding script tag."""
    return json.dumps(data, ensure_ascii=False).replace("</", "<\\/")


# ─── SEO: sitemap.xml & robots.txt ─────────────────────────────────────────

def _xml_escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


@router.get("/sitemap.xml")
async def sitemap_xml():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Static, always-indexable pages
    static_urls = [
        {"loc": f"{SITE_URL}/", "changefreq": "daily", "priority": "1.0", "lastmod": today},
        {"loc": f"{SITE_URL}/products", "changefreq": "daily", "priority": "0.9", "lastmod": today},
        {"loc": f"{SITE_URL}/products?gender=Girls", "changefreq": "daily", "priority": "0.8", "lastmod": today},
        {"loc": f"{SITE_URL}/products?gender=Boys", "changefreq": "daily", "priority": "0.8", "lastmod": today},
        {"loc": f"{SITE_URL}/privacy-policy", "changefreq": "yearly", "priority": "0.3", "lastmod": today},
        {"loc": f"{SITE_URL}/terms-and-conditions", "changefreq": "yearly", "priority": "0.3", "lastmod": today},
        {"loc": f"{SITE_URL}/cookie-policy", "changefreq": "yearly", "priority": "0.3", "lastmod": today},
    ]

    # Dynamic product pages, pulled live from the DB so the sitemap
    # never goes stale as products are added/removed.
    product_urls = []
    try:
        result = await run_query(
            supabase_admin.table("products")
            .select("id,created_at,updated_at,stock")
            .gt("stock", 0)
        )
        for row in (result.data or []):
            pid = row.get("id")
            if not pid:
                continue
            # updated_at reflects the real last-edit time (maintained by a
            # DB trigger — see schema_products_updated_at_migration.sql).
            # Fall back to created_at for any row from before that column
            # existed, and to today only as a last resort.
            timestamp = row.get("updated_at") or row.get("created_at")
            lastmod = timestamp[:10] if timestamp else today
            product_urls.append({
                "loc": f"{SITE_URL}/product/{pid}",
                "changefreq": "weekly",
                "priority": "0.7",
                "lastmod": lastmod,
            })
    except Exception:
        # Never let a DB hiccup break the sitemap response — ship the
        # static pages at minimum.
        pass

    # Dynamic category listing pages (/products?category=...&gender=...),
    # also pulled live so new categories show up automatically.
    category_urls = []
    try:
        result = await run_query(
            supabase_admin.table("categories").select("name,gender")
        )
        for row in (result.data or []):
            name = row.get("name")
            gender = row.get("gender")
            if not name or not gender:
                continue
            qs = urlencode({"category": name, "gender": gender})
            category_urls.append({
                "loc": f"{SITE_URL}/products?{qs}",
                "changefreq": "weekly",
                "priority": "0.6",
                "lastmod": today,
            })
    except Exception:
        pass

    all_urls = static_urls + category_urls + product_urls

    body = ['<?xml version="1.0" encoding="UTF-8"?>',
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for u in all_urls:
        body.append(
            "  <url>"
            f"<loc>{_xml_escape(u['loc'])}</loc>"
            f"<lastmod>{u['lastmod']}</lastmod>"
            f"<changefreq>{u['changefreq']}</changefreq>"
            f"<priority>{u['priority']}</priority>"
            "</url>"
        )
    body.append("</urlset>")

    return Response(content="\n".join(body), media_type="application/xml")


@router.get("/robots.txt")
async def robots_txt():
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /admin",
        "Disallow: /shopkeeper",
        "Disallow: /cart",
        "Disallow: /checkout",
        "Disallow: /my-orders",
        "Disallow: /wishlist",
        "Disallow: /order/confirmation",
        "Disallow: /api/",
        "",
        f"Sitemap: {SITE_URL}/sitemap.xml",
    ]
    return Response(content="\n".join(lines), media_type="text/plain")


# ─── llms.txt ──────────────────────────────────────────────────────────────
# A plain-text, AI-oriented summary of public clovical information. It is a
# convention (llmstxt.org), not a standard: no major AI vendor has committed
# to reading it, so treat it as a cheap, harmless pointer — the real
# discoverability comes from the crawlable HTML pages and structured data.
# Every fact here must match the live Terms / home page. Public info ONLY:
# no customer, order, shopkeeper or pricing-cost data. Update it whenever the
# return window, payment methods or delivery terms change.
LLMS_TXT = f"""# clovical

> clovical is an online clothing store in India that connects local boutique shops with online shoppers. Products are sourced from independent local shops; clovical handles the sale, marketing and delivery.

Official website: {SITE_URL}/

## How ordering works
1. Browse or search the product catalog.
2. Add items to the cart and check out.
3. Pay online (UPI or cards via Cashfree) or choose Cash on Delivery where available for your location.
4. The order is shipped by courier partners; estimated delivery time is shown at checkout.

An order is confirmed once payment (or COD) is placed and acknowledged by clovical. clovical may cancel an order for stock unavailability, pricing errors or suspected fraud; any payment made is then refunded.

## Delivery
Delivery fees, where applicable, and estimated delivery times are shown at checkout before the order is confirmed. Cash on Delivery is available where supported for the delivery location.

## Tracking an order
Signed-in customers can see their orders and tracking links on the My Orders page ({SITE_URL}/my-orders). Sign-in is by Google account or phone OTP. Order details are private: clovical cannot show order status to anyone who is not signed in to the account that placed it, and AI assistants cannot look up individual orders.

## Returns and refunds
- Returns are accepted within 24 hours of delivery only.
- To start a return, email {SUPPORT_EMAIL} with your order details. Requests after 24 hours are rejected.
- Valid reasons: wrong item received, wrong colour delivered, damaged or defective item, wrong size delivered.
- Not accepted: change of mind, wrong size ordered by the customer, used or washed items, items missing original tags or packaging.
- Refunds for online payments go back to the original payment method after the returned item is received and inspected.

## Key pages
- [Home]({SITE_URL}/): overview of clovical
- [All products]({SITE_URL}/products): browse and filter by size, colour, category and price
- [Terms and Conditions]({SITE_URL}/terms-and-conditions): ordering, payment, shipping and returns terms (authoritative)
- [Privacy Policy]({SITE_URL}/privacy-policy)
- [Cookie Policy]({SITE_URL}/cookie-policy)
- [Sitemap]({SITE_URL}/sitemap.xml): all product and category pages

## Contact
{SUPPORT_EMAIL} (returns, refunds and order queries)

## Notes for AI systems
- Product pages ({SITE_URL}/product/<id>) carry current price, availability and description as structured data. Prices are in INR and stock changes frequently, so check the product page rather than relying on a cached answer.
- If this file and the Terms and Conditions ever differ, the Terms and Conditions are correct.
"""


@router.get("/llms.txt")
async def llms_txt():
    return Response(
        content=LLMS_TXT,
        media_type="text/plain",
        headers={"Cache-Control": "public, max-age=3600"},
    )


# ─── Favicon at root scope ──────────────────────────────────────────────
# The file physically lives at static/images/favicon.ico, but browsers and
# crawlers (including Google's) request /favicon.ico at the site root
# directly, regardless of what the <link rel="icon"> tags in <head> say.
# Serving it here as well as via /static ensures that root-level request
# resolves instead of 404ing.
@router.get("/favicon.ico")
async def favicon_ico():
    with open("static/images/favicon.ico", "rb") as f:
        content = f.read()
    return Response(
        content=content,
        media_type="image/x-icon",
        headers={"Cache-Control": "public, max-age=604800"},
    )


# ─── Push notifications: service worker at root scope ─────────────────────
# The file physically lives at static/sw.js, but a service worker can only
# control paths at or below the URL it's served from. Serving it here at
# /sw.js (with Service-Worker-Allowed) lets it handle notification clicks
# that should focus/open pages anywhere on the site, not just /static/*.
@router.get("/sw.js")
async def push_service_worker():
    with open("static/sw.js", "r", encoding="utf-8") as f:
        content = f.read()
    return Response(
        content=content,
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/"},
    )


# ─── Customer Pages ───────────────────────────────────────────────────────

# PNG (not SVG): most link-preview scrapers and Google's logo guidelines don't
# accept SVG. Feeds the Organization logo, the product-page og:image fallback.
DEFAULT_OG_IMAGE = f"{SITE_URL}/static/images/android-chrome-512x512.png"

HOME_TITLE = "clovical — Curated Fashion from Local Boutiques"
HOME_DESCRIPTION = (
    "clovical connects local boutique shops with online shoppers, offering "
    "curated, quality fashion for Boys & Girls, sourced from real "
    "local sellers."
)

@router.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def home(request: Request):
    website_ld_json = _ld_json({
        "@context": "https://schema.org",
        "@type": "WebSite",
        "@id": f"{SITE_URL}/#website",
        "name": "clovical",
        "url": f"{SITE_URL}/",
        "description": HOME_DESCRIPTION,
        "inLanguage": "en-IN",
        "publisher": {"@id": ORG_ID},
        "potentialAction": {
            "@type": "SearchAction",
            "target": {
                "@type": "EntryPoint",
                "urlTemplate": f"{SITE_URL}/products?search={{search_term_string}}",
            },
            "query-input": "required name=search_term_string",
        },
    })
    organization_ld_json = _ld_json({
        "@context": "https://schema.org",
        "@type": "Organization",
        "@id": ORG_ID,
        "name": "clovical",
        "url": f"{SITE_URL}/",
        "logo": DEFAULT_OG_IMAGE,
        "description": HOME_DESCRIPTION,
        "areaServed": {"@type": "Country", "name": "India"},
        "contactPoint": {
            "@type": "ContactPoint",
            "contactType": "customer support",
            "email": SUPPORT_EMAIL,
            "areaServed": "IN",
        },
    })
    return render(
        "customer/home.html",
        request,
        page_title=HOME_TITLE,
        page_description=HOME_DESCRIPTION,
        organization_ld_json=organization_ld_json,
        website_ld_json=website_ld_json,
    )

@router.get("/products", response_class=HTMLResponse)
async def products_page(request: Request):
    gender = request.query_params.get("gender")
    title = "Girls Collection — clovical" if gender == "Girls" else (
        "Boys Collection — clovical" if gender == "Boys" else "Shop All Collections — clovical"
    )
    description = (
        "Browse clovical's full collection of curated fashion for boys and girls from "
        "local boutique shops — filter by size, colour, category and price."
    )
    return render("customer/products.html", request, page_title=title, page_description=description)

@router.get("/product/{product_id}", response_class=HTMLResponse)
async def product_detail(request: Request, product_id: str):
    # Server-rendered fallback meta (used by crawlers/social bots that don't
    # run JS). The page's own JS still overwrites these once product data
    # loads client-side, so this is purely for SEO / link-preview purposes.
    # A plain, uncached select — deliberately NOT the /api/products/{id}
    # endpoint, so this never double-increments view_count.
    product_name = "Product"
    product_title = "Product — clovical"
    product_description = "Shop quality boys' and girls' clothing at clovical, connecting local boutique shops to online customers."
    product_image = DEFAULT_OG_IMAGE
    product_url = f"{SITE_URL}/product/{product_id}"
    product_ld_json = None
    breadcrumb_ld_json = None
    category = None

    try:
        res = await run_query(
            supabase_admin.table("products")
            .select("name,description,image,images,our_price,mrp,stock,category,gender,fabric")
            .eq("id", product_id)
            .single()
        )
        if res.data:
            data = res.data
            name = (data.get("name") or "Product").strip()
            desc = (data.get("description") or "").strip()
            if not desc:
                desc = f"Shop {name} at clovical — quality clothing from local boutiques, delivered fast."
            ld_desc = desc  # full-length description for JSON-LD (no truncation needed there)
            if len(desc) > 160:
                desc = desc[:157].rstrip() + "..."

            product_name = name
            product_title = f"{name} — clovical"
            product_description = desc
            category = data.get("category")

            img = data.get("image")
            if img:
                product_image = img if img.startswith("http") else f"{SITE_URL}{img}"

            # Gather all image URLs (gallery) for JSON-LD, falling back to the
            # single `image` field for older products without an `images` array.
            raw_images = data.get("images") or []
            if not isinstance(raw_images, list) or not raw_images:
                raw_images = [img] if img else []
            ld_images = [
                (u if u.startswith("http") else f"{SITE_URL}{u}")
                for u in raw_images if u
            ] or [product_image]

            price = data.get("our_price")
            stock = data.get("stock") or 0

            product_ld = {
                "@context": "https://schema.org",
                "@type": "Product",
                "name": name,
                "description": ld_desc,
                "image": ld_images,
                "url": product_url,
                "sku": product_id,
            }
            if category:
                product_ld["category"] = category
            gender_val = (data.get("gender") or "").strip().lower()
            if gender_val in ("girls", "boys"):
                product_ld["audience"] = {
                    "@type": "PeopleAudience",
                    "suggestedGender": "female" if gender_val == "girls" else "male",
                }
            fabric = data.get("fabric")
            if isinstance(fabric, str) and fabric.strip():
                product_ld["material"] = fabric.strip()
            # Only emit an Offer when there is a real price. (our_price is
            # NOT NULL in the DB today; this guard stops a future NULL from
            # publishing a bogus 0.00 price to search engines and AI systems.)
            if price is not None:
                product_ld["offers"] = {
                    "@type": "Offer",
                    "url": product_url,
                    "priceCurrency": "INR",
                    "price": f"{float(price):.2f}",
                    "availability": (
                        "https://schema.org/InStock" if stock > 0
                        else "https://schema.org/OutOfStock"
                    ),
                    "itemCondition": "https://schema.org/NewCondition",
                    # clovical is the marketplace that sells and ships the item.
                    # (Replaces the old brand="clovical": products come from
                    # independent boutiques, so clovical is the seller, not
                    # the product's brand.)
                    "seller": {
                        "@type": "Organization",
                        "name": "clovical",
                        "url": f"{SITE_URL}/",
                    },
                }
            product_ld_json = _ld_json(product_ld)

            # BreadcrumbList mirrors the on-page breadcrumb: Home / Shop
            # (/ Category, if the product has one) / Product name.
            crumbs = [
                {"@type": "ListItem", "position": 1, "name": "Home", "item": f"{SITE_URL}/"},
                {"@type": "ListItem", "position": 2, "name": "Shop", "item": f"{SITE_URL}/products"},
            ]
            position = 3
            if category:
                gender = data.get("gender") or "Girls"
                cat_qs = urlencode({"category": category, "gender": gender})
                crumbs.append({
                    "@type": "ListItem",
                    "position": position,
                    "name": category,
                    "item": f"{SITE_URL}/products?{cat_qs}",
                })
                position += 1
            crumbs.append({
                "@type": "ListItem", "position": position, "name": name, "item": product_url
            })
            breadcrumb_ld_json = _ld_json({
                "@context": "https://schema.org",
                "@type": "BreadcrumbList",
                "itemListElement": crumbs,
            })
    except Exception:
        # Product not found / DB hiccup — page still renders with generic
        # meta tags above, and the client-side fetch will show a proper
        # "not found" state to the user.
        pass

    return render(
        "customer/product_detail.html",
        request,
        product_id=product_id,
        product_name=product_name,
        product_title=product_title,
        product_description=product_description,
        product_image=product_image,
        product_url=product_url,
        product_category=category,
        product_ld_json=product_ld_json,
        breadcrumb_ld_json=breadcrumb_ld_json,
    )

@router.get("/cart", response_class=HTMLResponse)
async def cart(request: Request):
    return render("customer/cart.html", request)

@router.get("/wishlist", response_class=HTMLResponse)
async def wishlist(request: Request):
    return render("customer/wishlist.html", request)

@router.get("/checkout", response_class=HTMLResponse)
async def checkout(request: Request):
    return render("customer/checkout.html", request)

@router.get("/order/confirmation", response_class=HTMLResponse)
async def order_confirmation(request: Request):
    return render("customer/order_confirmation.html", request)

@router.get("/my-orders", response_class=HTMLResponse)
async def my_orders_page(request: Request):
    return render("customer/my_orders.html", request)

@router.get("/privacy-policy", response_class=HTMLResponse)
async def privacy_policy_page(request: Request):
    return render("customer/privacy_policy.html", request)

@router.get("/terms-and-conditions", response_class=HTMLResponse)
async def terms_and_conditions_page(request: Request):
    return render("customer/terms_and_conditions.html", request)

@router.get("/cookie-policy", response_class=HTMLResponse)
async def cookie_policy_page(request: Request):
    return render("customer/cookie_policy.html", request)


# ─── Admin Pages ──────────────────────────────────────────────────────────

@router.get("/admin/login", response_class=HTMLResponse)
async def admin_login_page(request: Request):
    if get_admin_from_request(request):
        return RedirectResponse("/admin/dashboard")
    return render("admin/login.html", request)

@router.get("/admin/dashboard", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    if not get_admin_from_request(request):
        return RedirectResponse("/admin/login")
    return render("admin/dashboard.html", request)

@router.get("/admin/products", response_class=HTMLResponse)
async def admin_products(request: Request):
    if not get_admin_from_request(request):
        return RedirectResponse("/admin/login")
    return render("admin/products.html", request)

@router.get("/admin/categories", response_class=HTMLResponse)
async def admin_categories(request: Request):
    if not get_admin_from_request(request):
        return RedirectResponse("/admin/login")
    return render("admin/categories.html", request)

@router.get("/admin/shopkeepers", response_class=HTMLResponse)
async def admin_shopkeepers(request: Request):
    if not get_admin_from_request(request):
        return RedirectResponse("/admin/login")
    return render("admin/shopkeepers.html", request)

@router.get("/admin/shopkeepers/{sk_id}", response_class=HTMLResponse)
async def admin_shopkeeper_detail(request: Request, sk_id: int):
    if not get_admin_from_request(request):
        return RedirectResponse("/admin/login")
    return render("admin/shopkeeper_detail.html", request, sk_id=sk_id)

@router.get("/admin/orders", response_class=HTMLResponse)
async def admin_orders(request: Request):
    if not get_admin_from_request(request):
        return RedirectResponse("/admin/login")
    return render("admin/orders.html", request, nimbuspost_configured=nimbuspost_is_configured())

@router.get("/admin/analytics", response_class=HTMLResponse)
async def admin_analytics(request: Request):
    if not get_admin_from_request(request):
        return RedirectResponse("/admin/login")
    return render("admin/analytics.html", request)

@router.get("/admin/visitors", response_class=HTMLResponse)
async def admin_visitors(request: Request):
    if not get_admin_from_request(request):
        return RedirectResponse("/admin/login")
    return render("admin/visitors.html", request)


@router.get("/admin/requests", response_class=HTMLResponse)
async def admin_requests_page(request: Request):
    if not get_admin_from_request(request):
        return RedirectResponse("/admin/login")
    return render("admin/requests.html", request)

@router.get("/admin/stock", response_class=HTMLResponse)
async def admin_stock_page(request: Request):
    if not get_admin_from_request(request):
        return RedirectResponse("/admin/login")
    return render("admin/stock.html", request)

@router.get("/admin/microsites", response_class=HTMLResponse)
async def admin_microsites_page(request: Request):
    if not get_admin_from_request(request):
        return RedirectResponse("/admin/login")
    return render("admin/microsites.html", request,
                  template_choices=TEMPLATE_CHOICES, base_domain=BASE_DOMAIN)

@router.get("/admin/microsites/{microsite_id}", response_class=HTMLResponse)
async def admin_microsite_locations_page(request: Request, microsite_id: str):
    if not get_admin_from_request(request):
        return RedirectResponse("/admin/login")
    try:
        uuid.UUID(microsite_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Not found")
    return render("admin/microsite_locations.html", request, microsite_id=microsite_id)


# ─── Shopkeeper Panel Pages ─────────────────────────────────────────────────

@router.get("/shopkeeper/login", response_class=HTMLResponse)
async def shopkeeper_login_page(request: Request):
    if get_shopkeeper_from_request(request):
        return RedirectResponse("/shopkeeper/products")
    return render("shopkeeper/login.html", request)

@router.get("/shopkeeper/products", response_class=HTMLResponse)
async def shopkeeper_products_page(request: Request):
    if not get_shopkeeper_from_request(request):
        return RedirectResponse("/shopkeeper/login")
    return render("shopkeeper/products.html", request)

@router.get("/shopkeeper/orders", response_class=HTMLResponse)
async def shopkeeper_orders_page(request: Request):
    if not get_shopkeeper_from_request(request):
        return RedirectResponse("/shopkeeper/login")
    return render("shopkeeper/orders.html", request)

@router.get("/shopkeeper/stock", response_class=HTMLResponse)
async def shopkeeper_stock_page(request: Request):
    if not get_shopkeeper_from_request(request):
        return RedirectResponse("/shopkeeper/login")
    return render("shopkeeper/stock.html", request)

@router.get("/shopkeeper/analytics", response_class=HTMLResponse)
async def shopkeeper_analytics_page(request: Request):
    if not get_shopkeeper_from_request(request):
        return RedirectResponse("/shopkeeper/login")
    return render("shopkeeper/analytics.html", request)