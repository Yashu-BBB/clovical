import logging
from fastapi import APIRouter, Request, Depends, HTTPException, UploadFile, File, Form, Query
from pydantic import BaseModel
from typing import Optional, List
from slowapi import Limiter
from slowapi.util import get_remote_address
import json
import uuid

from utils.db import supabase_admin, run_query, run_blocking
from utils.cache import (
    cache_get, cache_set, cache_clear_pattern,
    two_layer_get, two_layer_set, two_layer_clear_pattern, mem_clear_pattern,
)
from utils.auth_utils import require_admin
from utils.notifications import check_out_of_stock
from utils.stock_utils import (
    derive_total_stock, derive_total_from_variants, uses_variant_stock,
    merge_variant_stock_update, prune_variant_stock, allocate_stock,
)
from utils.image_utils import compress_to_webp
from utils.plans import (
    can_order, get_shopkeeper_plan, get_shop_locations,
    get_showcase_shopkeeper_ids_safe, orderability_with_payment,
)

logger = logging.getLogger(__name__)
router = APIRouter()
limiter = Limiter(key_func=get_remote_address)

# Public product columns. shopkeeper_code is deliberately NOT here any more:
# customers must never see it (it stays in the admin and shopkeeper panels).
SAFE_FIELDS = "id,name,description,our_price,mrp,sizes,colors,image,images,category,gender,featured,stock,size_stock,color_stock,view_count,created_at,size_chart,fabric"

# Used ONLY for the single-product endpoint, which needs the owning shop to look
# up its plan. shopkeeper_id is stripped again before anything is returned.
# variant_stock = per-colour-per-size stock; the product page needs it to fade
# unavailable sizes for the chosen colour. Listing payloads don't need it.
PRODUCT_DETAIL_SELECT = SAFE_FIELDS + ",variant_stock,shopkeeper_id"

# Never allowed in any public response, even if an old cached row still has them.
_PRIVATE_KEYS = ("shopkeeper_code", "shopkeeper_id", "shopkeeper_price")


def _public_rows(rows):
    """Strips private keys from list rows. Also protects against rows that were
    cached by the previous version (which still carried shopkeeper_code)."""
    return [{k: v for k, v in r.items() if k not in _PRIVATE_KEYS} for r in (rows or [])]


def _exclude_showcase(query, showcase_ids):
    """Hides products of showcase-plan shops from browse/search/home/related.
    NULL shopkeeper_id rows are kept (a plain NOT IN would drop them)."""
    if not showcase_ids:
        return query
    id_list = ",".join(str(int(i)) for i in showcase_ids)
    return query.or_(f"shopkeeper_id.is.null,shopkeeper_id.not.in.({id_list})")

MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5MB per image
MAX_TOTAL_IMAGES = 6


async def _upload_product_image(img: UploadFile) -> str:
    """Shared by add-product and edit-product below. Re-encodes through
    Pillow server-side (WebP) instead of trusting the client's filename
    extension / Content-Type — this both normalizes storage and doubles as
    content validation, since a non-image payload fails to decode and is
    rejected with a 400 rather than uploaded as-is."""
    contents = await img.read()
    if len(contents) > MAX_IMAGE_SIZE:
        raise HTTPException(
            status_code=400,
            detail=f"Image '{img.filename}' exceeds 5MB limit. Please compress and try again."
        )
    try:
        webp_bytes = await run_blocking(compress_to_webp, contents)
    except Exception:
        raise HTTPException(status_code=400, detail=f"'{img.filename}' isn't a valid image file.")
    fname = f"{uuid.uuid4()}.webp"
    await run_blocking(
        supabase_admin.storage.from_("product-images").upload,
        fname, webp_bytes, {"content-type": "image/webp"}
    )
    return await run_blocking(supabase_admin.storage.from_("product-images").get_public_url, fname)


# ─── PUBLIC ENDPOINTS ─────────────────────────────────────────────────────

@router.get("/")
@limiter.limit("60/minute")
async def list_products(
    request: Request,
    category: Optional[str] = None,
    search: Optional[str] = None,      # searches name, color, size, category
    sort: Optional[str] = None,
    featured: Optional[bool] = None,
    gender: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    sizes: Optional[str] = None,        # comma separated e.g. "S,M,XL"
    colors: Optional[str] = None,       # comma separated e.g. "Red,Black"
    on_sale: Optional[bool] = None,     # only discounted products
):
    cache_key = f"products:list:{category}:{search}:{sort}:{featured}:{gender}:{min_price}:{max_price}:{sizes}:{colors}:{on_sale}"
    cached = await cache_get(cache_key)
    if cached:
        return _public_rows(cached)

    try:
        showcase_ids = await get_showcase_shopkeeper_ids_safe()
        query = _exclude_showcase(
            supabase_admin.table("products").select(SAFE_FIELDS).gt("stock", 0), showcase_ids
        )
        if category:
            query = query.eq("category", category)
        if featured is not None:
            query = query.eq("featured", featured)
        if gender:
            query = query.eq("gender", gender)

        if search:
            # name / category text match, or search term present in the sizes/colors JSONB arrays
            safe_search = search.replace('"', '')
            query = query.or_(
                f'name.ilike.%{safe_search}%,'
                f'category.ilike.%{safe_search}%,'
                f'colors.cs.["{safe_search}"],'
                f'sizes.cs.["{safe_search}"]'
            )

        if min_price is not None:
            query = query.gte("our_price", min_price)
        if max_price is not None:
            query = query.lte("our_price", max_price)

        if sizes:
            size_list = [s.strip() for s in sizes.split(",") if s.strip()]
            if size_list:
                or_clause = ",".join(f'sizes.cs.["{s}"]' for s in size_list)
                query = query.or_(or_clause)

        if colors:
            color_list = [c.strip() for c in colors.split(",") if c.strip()]
            if color_list:
                or_clause = ",".join(f'colors.cs.["{c}"]' for c in color_list)
                query = query.or_(or_clause)

        if on_sale:
            query = query.not_.is_("mrp", "null")

        if sort == "price_asc":
            query = query.order("our_price", desc=False)
        elif sort == "price_desc":
            query = query.order("our_price", desc=True)
        elif sort == "discount":
            query = query.not_.is_("mrp", "null").order("mrp", desc=True)
        else:
            # Default/implicit ordering (no explicit sort, or the home page's
            # sort=latest) — featured products first, newest-first within
            # each group. This is the "Featured" view. Explicit user sort
            # choices above (price/discount) are a deliberate override, so
            # they intentionally don't get the featured bias mixed in.
            query = query.order("featured", desc=True).order("created_at", desc=True)

        res = await run_query(query)
        data = _public_rows(res.data)
        await cache_set(cache_key, data, ttl=900)
        return data
    except Exception as e:
        logger.error(f"Failed to fetch products: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch products")


@router.get("/filter-options")
@limiter.limit("30/minute")
async def get_filter_options(request: Request, gender: Optional[str] = None):
    cache_key = f"products:filter-options:{gender}"
    cached = await two_layer_get(cache_key)
    if cached:
        return cached
    try:
        query = _exclude_showcase(
            supabase_admin.table("products").select("sizes,colors,our_price").gt("stock", 0),
            await get_showcase_shopkeeper_ids_safe(),
        )
        if gender:
            query = query.eq("gender", gender)
        res = await run_query(query)
        rows = res.data or []

        size_set, color_set = set(), set()
        prices = []
        for row in rows:
            for s in (row.get("sizes") or []):
                size_set.add(s)
            for c in (row.get("colors") or []):
                color_set.add(c)
            if row.get("our_price") is not None:
                prices.append(row["our_price"])

        result = {
            "sizes": sorted(size_set),
            "colors": sorted(color_set),
            "price_range": {
                "min": min(prices) if prices else 0,
                "max": max(prices) if prices else 0,
            },
        }
        await two_layer_set(cache_key, result, redis_ttl=900, mem_ttl=120)
        return result
    except Exception as e:
        logger.error(f"Failed to fetch filter options: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch filter options")


@router.get("/featured")
async def featured_products():
    cached = await cache_get("products:featured")
    if cached:
        return _public_rows(cached)
    try:
        q = _exclude_showcase(
            supabase_admin.table("products").select(SAFE_FIELDS).eq("featured", True).gt("stock", 0),
            await get_showcase_shopkeeper_ids_safe(),
        )
        res = await run_query(q.limit(8))
        data = _public_rows(res.data)
        await cache_set("products:featured", data, ttl=900)
        return data
    except Exception as e:
        logger.error(f"Failed to fetch featured products: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch products")


@router.get("/categories")
async def list_categories():
    cached = await cache_get("products:categories")
    if cached:
        return cached
    try:
        res = await run_query(_exclude_showcase(
            supabase_admin.table("products").select("category").gt("stock", 0),
            await get_showcase_shopkeeper_ids_safe(),
        ))
        cats = list(set(p["category"] for p in (res.data or []) if p.get("category")))
        await cache_set("products:categories", cats, ttl=1800)
        return cats
    except Exception as e:
        logger.error(f"Failed to fetch categories: {e}", exc_info=True)
        return []


async def _present_product(row: dict) -> dict:
    """What the product page receives: no private keys, plus whether it can be
    ordered. For a showcase shop's product it also carries the shop's public
    name/address/contact/maps details (from microsite_locations) for the
    "please visit the shop" box. The plan is looked up per request from the
    cached plan map, so the cached product row itself never goes stale on a
    plan change."""
    out = {k: v for k, v in row.items() if k not in _PRIVATE_KEYS}
    out["can_order"] = True
    try:
        sk = row.get("shopkeeper_id")
        if not can_order(await get_shopkeeper_plan(sk)):
            out["can_order"] = False
            out["shop_locations"] = await get_shop_locations(sk)
    except Exception as e:
        # Display only — create_order enforces the plan and fails closed.
        logger.warning(f"Plan lookup failed for product {row.get('id')}: {e}")
    return out


class OrderabilityRequest(BaseModel):
    ids: List[str]


@router.post("/orderability")
@limiter.limit("60/minute")
async def products_orderability(request: Request, body: OrderabilityRequest):
    """Public, tiny, no-auth: tells the cart / checkout / wishlist pages which
    products can be ordered online, which ship from the shop itself (no
    clovical delivery fee) and which are from prepaid-only shops (no COD).
    Returns booleans only — no prices, no shop data."""
    ids = body.ids[:50]
    try:
        return {"items": await orderability_with_payment(ids)}
    except Exception as e:
        logger.error(f"Orderability lookup failed: {e}", exc_info=True)
        raise HTTPException(status_code=503, detail="Could not check these items right now. Please try again.")


class StockCheckLine(BaseModel):
    id: str
    size: str
    color: str
    qty: int = 1


class StockCheckRequest(BaseModel):
    items: List[StockCheckLine]


@router.post("/stock-check")
@limiter.limit("60/minute")
async def products_stock_check(request: Request, body: StockCheckRequest):
    """Public, no-auth (guests included): for each cart line, how many units of
    that exact colour + size can be bought right now.

    Lines are answered IN THE ORDER SENT and share stock the way create_order()
    will: lines of one product draw from the same stock / size_stock /
    color_stock, so the same unit is never offered to two lines.
    `available` is capped at the line's own qty, so exact stock levels are never
    exposed; 0 means sold out. Nothing is reserved.
    """
    lines = body.items[:20]
    norm = []
    for l in lines:
        try:
            pid = str(uuid.UUID(str(l.id)))
        except (ValueError, AttributeError, TypeError):
            pid = ""
        norm.append({"id": pid, "size": l.size, "color": l.color, "qty": max(1, min(int(l.qty), 100))})
    pids = list(dict.fromkeys(n["id"] for n in norm if n["id"]))
    rows = {}
    if pids:
        try:
            res = await run_query(
                supabase_admin.table("products")
                .select("id,stock,size_stock,color_stock,variant_stock")
                .in_("id", pids)
            )
            rows = {str(r["id"]).lower(): r for r in (res.data or [])}
        except Exception as e:
            logger.error(f"Stock check failed: {e}", exc_info=True)
            raise HTTPException(status_code=503, detail="Could not check stock right now. Please try again.")
    granted = allocate_stock(rows, norm)
    return {"items": [
        {"id": l.id, "size": l.size, "color": l.color, "available": g}
        for l, g in zip(lines, granted)
    ]}


@router.get("/{product_id}")
@limiter.limit("60/minute")
async def get_product(request: Request, product_id: str):
    cache_key = f"product:{product_id}"
    try:
        cached = await two_layer_get(cache_key)
        # A row cached by the previous version has no shopkeeper_id, so its plan
        # can't be looked up: treat it as a miss and refetch.
        if cached and "shopkeeper_id" not in cached:
            cached = None
        if cached:
            # View count still increments on every request, cache hit or miss.
            # Read the live count rather than the cached one so concurrent
            # cache hits don't clobber each other's increments.
            try:
                live = await run_query(supabase_admin.table("products").select("view_count").eq("id", product_id).single())
                if live.data:
                    new_count = live.data["view_count"] + 1
                    await run_query(supabase_admin.table("products").update({"view_count": new_count}).eq("id", product_id))
                    cached = {**cached, "view_count": new_count}
                    logger.info(f"Product view incremented (cache hit): {product_id}")
            except Exception as e:
                logger.warning(f"View count increment failed for {product_id}: {e}")
            return await _present_product(cached)

        res = await run_query(supabase_admin.table("products").select(PRODUCT_DETAIL_SELECT).eq("id", product_id).single())
        if not res.data:
            raise HTTPException(status_code=404, detail="Product not found")
        await run_query(supabase_admin.table("products").update({"view_count": res.data["view_count"] + 1}).eq("id", product_id))
        logger.info(f"Product view incremented: {product_id}")
        await two_layer_set(cache_key, res.data, redis_ttl=900, mem_ttl=120)
        return await _present_product(res.data)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to fetch product {product_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch product")


@router.get("/{product_id}/reviews")
async def product_reviews(product_id: str):
    """Public read of a product's reviews — newest first. Minimal shape:
    rating, review_text, customer_name, created_at. No moderation queue,
    no photo uploads (per PART A.3 scope)."""
    cache_key = f"product:{product_id}:reviews"
    try:
        cached = await cache_get(cache_key)
        if cached is not None:
            return cached
        res = await run_query(
            supabase_admin.table("reviews")
            .select("id,rating,review_text,customer_name,created_at")
            .eq("product_id", product_id)
            .order("created_at", desc=True)
        )
        data = res.data or []
        await cache_set(cache_key, data, ttl=300)
        return data
    except Exception as e:
        logger.error(f"Failed to fetch reviews for product {product_id}: {e}", exc_info=True)
        return []


@router.get("/{product_id}/related")
async def related_products(product_id: str):
    # Key starts with "products:" so every "products:*" cache clear (including
    # the one fired when a microsite's plan changes) also drops it.
    cache_key = f"products:related:{product_id}"
    try:
        cached = await cache_get(cache_key)
        if cached is not None:
            return _public_rows(cached)

        prod = await run_query(supabase_admin.table("products").select("category,gender").eq("id", product_id).single())
        if not prod.data:
            return []
        q = _exclude_showcase(
            supabase_admin.table("products").select(SAFE_FIELDS).eq("category", prod.data["category"]).neq("id", product_id).gt("stock", 0),
            await get_showcase_shopkeeper_ids_safe(),
        ).limit(4)
        if prod.data.get("gender"):
            q = q.eq("gender", prod.data["gender"])
        res = await run_query(q)
        data = _public_rows(res.data)
        await cache_set(cache_key, data, ttl=900)
        return data
    except Exception as e:
        logger.error(f"Failed related products: {e}", exc_info=True)
        return []


# ─── ADMIN ENDPOINTS ──────────────────────────────────────────────────────

@router.get("/admin/all")
async def admin_list_products(admin=Depends(require_admin)):
    try:
        res = await run_query(supabase_admin.table("products").select("*").order("created_at", desc=True))
        return res.data or []
    except Exception as e:
        logger.error(f"Admin: failed to list products: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch products")


@router.post("/admin/add")
async def add_product(
    name: str = Form(..., max_length=200),
    description: str = Form("", max_length=2000),
    our_price: float = Form(...),
    shopkeeper_price: float = Form(...),
    sizes: str = Form("[]"),
    colors: str = Form("[]"),
    category: str = Form("", max_length=100),
    gender: str = Form("Girls"),
    fabric: str = Form("", max_length=100),
    featured: bool = Form(False),
    mrp: float = Form(None),
    shopkeeper_id: int = Form(...),
    size_chart: str = Form(None),
    clear_size_chart: str = Form("false"),
    size_stock: str = Form("{}"),   # JSON map, e.g. {"S": 4, "M": 0}
    color_stock: str = Form("{}"),  # JSON map, e.g. {"Red": 3, "Black": 0}
    images: List[UploadFile] = File(default=[]),
    admin=Depends(require_admin)
):
    try:
        try:
            parsed_size_stock = json.loads(size_stock) if size_stock else {}
            if not isinstance(parsed_size_stock, dict):
                parsed_size_stock = {}
        except Exception:
            parsed_size_stock = {}
        try:
            parsed_color_stock = json.loads(color_stock) if color_stock else {}
            if not isinstance(parsed_color_stock, dict):
                parsed_color_stock = {}
        except Exception:
            parsed_color_stock = {}

        # Overall `stock` is no longer a field the admin fills in — it's
        # always derived from the per-size stock map (the sole source of
        # truth now). fallback=1 only matters for a product with no size
        # variants added at all.
        derived_stock = derive_total_stock(parsed_size_stock, fallback=1)

        sk = await run_query(supabase_admin.table("shopkeepers").select("id").eq("id", shopkeeper_id).single())
        if not sk.data:
            raise HTTPException(status_code=404, detail="Shopkeeper not found")
        shopkeeper_code = f"#{sk.data['id']:03d}"

        # `category` is matched by exact string everywhere it's used (the
        # storefront filter, the admin edit-product dropdown's pre-select,
        # etc.), so untrimmed whitespace here silently creates a product
        # that doesn't match any category option on future edits.
        category = category.strip() if category else category

        # Guard against accidental duplicate products (e.g. a double form
        # submission) — same name + gender + category, case-insensitively,
        # is almost certainly the same product being added twice rather
        # than an intentional second listing, and two visually-identical
        # rows in the admin table make it look like editing one of them
        # "does nothing" (you're actually looking at its untouched twin).
        existing = await run_query(
            supabase_admin.table("products").select("id,name").eq("gender", gender)
        )
        norm_name = name.strip().casefold()
        for p in (existing.data or []):
            if (p.get("name") or "").strip().casefold() == norm_name:
                logger.warning(
                    f"Possible duplicate product: '{name}' ({gender}) already exists as {p['id']} "
                    f"— proceeding with new insert anyway, but flagging for review."
                )
                break

        # Upload each image (max 6) to Supabase storage
        image_urls = []
        valid_images = [img for img in images if img and img.filename]
        if len(valid_images) > MAX_TOTAL_IMAGES:
            raise HTTPException(
                status_code=400,
                detail=f"Maximum {MAX_TOTAL_IMAGES} images allowed per product."
            )
        for img in valid_images[:MAX_TOTAL_IMAGES]:
            image_urls.append(await _upload_product_image(img))

        # First image = primary (backward compat)
        primary_image = image_urls[0] if image_urls else None

        # Parse size chart
        parsed_size_chart = None
        if size_chart and size_chart.strip() and clear_size_chart != "true":
            try:
                parsed_size_chart = json.loads(size_chart)
            except Exception:
                parsed_size_chart = None

        product = {
            "name": name,
            "description": description,
            "our_price": our_price,
            "shopkeeper_price": shopkeeper_price,
            "sizes": json.loads(sizes) if isinstance(sizes, str) else sizes,
            "colors": json.loads(colors) if isinstance(colors, str) else colors,
            "category": category,
            "gender": gender,
            "fabric": fabric or None,
            "mrp": mrp if mrp else None,
            "featured": featured,
            "stock": derived_stock,
            "size_stock": parsed_size_stock,
            "color_stock": parsed_color_stock,
            "shopkeeper_id": shopkeeper_id,
            "shopkeeper_code": shopkeeper_code,
            "image": primary_image,
            "images": image_urls,
            "size_chart": parsed_size_chart,
        }
        res = await run_query(supabase_admin.table("products").insert(product))
        await cache_clear_pattern("products:*")
        await two_layer_clear_pattern("products:filter-options:*")
        mem_clear_pattern("product:")
        logger.info(f"Product added: {name} by admin {admin['sub']}")
        return res.data[0]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to add product: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to add product: {str(e)}")


@router.put("/admin/{product_id}")
async def edit_product(
    product_id: str,
    name: str = Form(None, max_length=200),
    description: str = Form(None, max_length=2000),
    our_price: float = Form(None),
    shopkeeper_price: float = Form(None),
    sizes: str = Form(None),
    colors: str = Form(None),
    category: str = Form(None, max_length=100),
    gender: str = Form(None),
    fabric: str = Form(None, max_length=100),
    featured: bool = Form(None),
    mrp: float = Form(None),
    shopkeeper_id: int = Form(None),
    size_chart: str = Form(None),
    clear_size_chart: str = Form("false"),
    size_stock: str = Form(None),   # JSON map, e.g. {"S": 4, "M": 0}
    color_stock: str = Form(None),  # JSON map, e.g. {"Red": 3, "Black": 0}
    keep_images: str = Form("[]"),       # JSON array of existing image URLs to keep
    new_images: List[UploadFile] = File(default=[]),   # newly uploaded images
    admin=Depends(require_admin)
):
    try:
        # Pre-fetch current stock state whenever a stock-related field is
        # being changed — needed both to detect a >0 → 0 crossing after the
        # update, and (below) as the fallback total when size_stock isn't
        # part of this particular request.
        before_stock = None
        if size_stock is not None or color_stock is not None or colors is not None or sizes is not None:
            pre = await run_query(supabase_admin.table("products").select("name,stock,size_stock,color_stock,variant_stock,sizes,colors").eq("id", product_id).single())
            before_stock = pre.data
        # Colour-first products keep stock ONLY in variant_stock; this form's
        # old size/colour stock inputs must not overwrite or contradict it.
        variant_mode = uses_variant_stock(before_stock)

        updates = {}
        if name is not None: updates["name"] = name
        if description is not None: updates["description"] = description
        if our_price is not None: updates["our_price"] = our_price
        if shopkeeper_price is not None: updates["shopkeeper_price"] = shopkeeper_price
        if sizes is not None: updates["sizes"] = json.loads(sizes)
        if colors is not None: updates["colors"] = json.loads(colors)
        # Safety net: category is required in the admin UI, so a blank value
        # here almost certainly means a frontend glitch (e.g. a dropdown
        # that hadn't finished loading yet) rather than an intentional
        # "clear the category" action — never let that silently wipe out a
        # product's existing category.
        if category is not None and category.strip():
            # Store the trimmed value — category is matched by exact string
            # everywhere it's read (storefront filters, this same edit
            # modal's dropdown pre-select on the *next* edit), so saving an
            # untrimmed "Hoodie " here would make this product silently stop
            # matching the "Hoodie" option next time the modal opens.
            updates["category"] = category.strip()
        if gender is not None: updates["gender"] = gender
        if fabric is not None: updates["fabric"] = fabric or None
        if mrp is not None: updates["mrp"] = mrp if mrp > 0 else None
        if featured is not None: updates["featured"] = featured
        if variant_mode and (sizes is not None or colors is not None):
            # Keep variant_stock in step with the colour/size lists: anything
            # removed here is dropped from the stock map and the derived total
            # is recomputed. (Renaming a colour therefore drops that colour's
            # counts — they are keyed by colour name.)
            pruned = prune_variant_stock(
                before_stock.get("variant_stock") or {},
                updates.get("colors", before_stock.get("colors") or []),
                updates.get("sizes", before_stock.get("sizes") or []),
            )
            updates["variant_stock"] = pruned
            updates["stock"] = derive_total_from_variants(pruned)
        if size_stock is not None and not variant_mode:
            try:
                parsed = json.loads(size_stock)
                if isinstance(parsed, dict):
                    updates["size_stock"] = parsed
                    # Overall `stock` is no longer admin-entered — it's
                    # always re-derived here from the size_stock this edit
                    # is saving, so the two can never drift apart. Falls
                    # back to whatever was previously stored only if this
                    # product has no size variants at all.
                    prev_stock = (before_stock or {}).get("stock", 1)
                    updates["stock"] = derive_total_stock(parsed, fallback=prev_stock)
            except Exception:
                pass
        if color_stock is not None and not variant_mode:
            try:
                parsed = json.loads(color_stock)
                if isinstance(parsed, dict):
                    updates["color_stock"] = parsed
            except Exception:
                pass
        if shopkeeper_id is not None:
            updates["shopkeeper_id"] = shopkeeper_id
            updates["shopkeeper_code"] = f"#{shopkeeper_id:03d}"

        # Size chart
        if clear_size_chart == "true":
            updates["size_chart"] = None
        elif size_chart and size_chart.strip():
            try:
                updates["size_chart"] = json.loads(size_chart)
            except Exception:
                pass

        # Multi-image handling
        existing_urls = []
        try:
            existing_urls = json.loads(keep_images) if keep_images else []
        except Exception:
            existing_urls = []

        # Upload new images
        new_urls = []
        valid_new = [img for img in new_images if img and img.filename]
        if len(existing_urls) + len(valid_new) > MAX_TOTAL_IMAGES:
            raise HTTPException(
                status_code=400,
                detail=f"Maximum {MAX_TOTAL_IMAGES} images allowed per product."
            )
        slots_remaining = max(0, MAX_TOTAL_IMAGES - len(existing_urls))
        for img in valid_new[:slots_remaining]:
            new_urls.append(await _upload_product_image(img))

        # Merge and cap at 6
        all_image_urls = (existing_urls + new_urls)[:6]

        # Only update images if the field was explicitly sent (keep_images or new_images present)
        if keep_images != "[]" or valid_new:
            updates["images"] = all_image_urls
            updates["image"] = all_image_urls[0] if all_image_urls else None
        elif valid_new:
            # new images only (no keep_images sent) — append to existing
            if new_urls:
                updates["images"] = new_urls
                updates["image"] = new_urls[0]

        res = await run_query(supabase_admin.table("products").update(updates).eq("id", product_id))
        await cache_clear_pattern("products:*")
        await two_layer_clear_pattern("products:filter-options:*")
        mem_clear_pattern("product:")
        # Logs which fields were actually sent AND whether the update
        # matched a row, so a future "my edit didn't take" report can be
        # confirmed/ruled out from the logs alone: an empty `updates` dict
        # means the form sent nothing to change; empty `res.data` with a
        # non-empty `updates` means the PUT fired correctly but `.eq("id",
        # product_id)` matched zero rows (e.g. the id in the edit modal no
        # longer exists — a stale row loaded before a delete elsewhere).
        logger.info(
            f"Product edited: {product_id} by admin {admin['sub']}, "
            f"fields={list(updates.keys())}, matched_row={bool(res.data)}"
        )
        updated = res.data[0] if res.data else {}
        if before_stock:
            await check_out_of_stock(
                product_id, before_stock.get("name") or updated.get("name") or "Product",
                before_stock,
                {"stock": updated.get("stock"), "size_stock": updated.get("size_stock"), "color_stock": updated.get("color_stock"), "variant_stock": updated.get("variant_stock")},
            )
        return updated
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to edit product: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to edit product: {str(e)}")


@router.delete("/admin/{product_id}/image")
async def delete_product_image(
    product_id: str,
    image_url: str = Query(...),
    admin=Depends(require_admin)
):
    """Remove a single image URL from the product's images array."""
    try:
        res = await run_query(supabase_admin.table("products").select("image,images").eq("id", product_id).single())
        if not res.data:
            raise HTTPException(status_code=404, detail="Product not found")

        current_images = res.data.get("images") or []
        updated_images = [u for u in current_images if u != image_url]
        primary = updated_images[0] if updated_images else None

        await run_query(
            supabase_admin.table("products").update({
                "images": updated_images,
                "image": primary
            }).eq("id", product_id)
        )

        await cache_clear_pattern("products:*")
        mem_clear_pattern("product:")
        logger.info(f"Image removed from product {product_id} by admin {admin['sub']}")
        return {"success": True, "images": updated_images}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to delete product image: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete image")


@router.delete("/admin/{product_id}")
async def delete_product(product_id: str, admin=Depends(require_admin)):
    try:
        prod = await run_query(supabase_admin.table("products").select("name").eq("id", product_id).single())
        await run_query(supabase_admin.table("products").delete().eq("id", product_id))
        await cache_clear_pattern("products:*")
        await two_layer_clear_pattern("products:filter-options:*")
        mem_clear_pattern("product:")
        logger.info(f"Product deleted: {prod.data.get('name')} by admin {admin['sub']}")
        return {"success": True}
    except Exception as e:
        logger.error(f"Failed to delete product: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete product")


# ─── STOCK / SOLD TRACKING (space-saving, text-only) ───────────────────────
# For marking offline (in-shop) sales against an existing product. Deliberately
# returns/accepts no image data at all — just enough fields to identify the
# product and adjust its stock, so this list stays lightweight even with a
# large catalog.

STOCK_FIELDS = "id,name,category,shopkeeper_code,stock,size_stock,color_stock,variant_stock,sizes,colors,image"


@router.get("/admin/stock-list")
async def admin_stock_list(admin=Depends(require_admin)):
    cache_key = "products:stock-list"
    try:
        cached = await two_layer_get(cache_key)
        if cached is not None:
            return cached
        res = await run_query(
            supabase_admin.table("products").select(STOCK_FIELDS).order("name")
        )
        data = res.data or []
        await two_layer_set(cache_key, data, redis_ttl=300, mem_ttl=30)
        return data
    except Exception as e:
        logger.error(f"Failed to fetch stock list: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch stock list")


class StockUpdate(BaseModel):
    stock: Optional[int] = None
    size_stock: Optional[dict] = None
    color_stock: Optional[dict] = None
    # Colour-first products: {"White": {"S": 3, "M": 5}} — counts only; the
    # overall total is always derived from this map.
    variant_stock: Optional[dict] = None


@router.put("/admin/stock/{product_id}")
async def admin_update_stock(product_id: str, data: StockUpdate, admin=Depends(require_admin)):
    """Text/number-only stock update — e.g. for recording an offline sale
    made at the shopkeeper's physical shop. Never touches image fields."""
    try:
        pre = await run_query(supabase_admin.table("products").select("name,stock,size_stock,color_stock,variant_stock").eq("id", product_id).single())
        before_stock = pre.data

        updates = {}
        if uses_variant_stock(before_stock):
            if data.stock is not None or data.size_stock is not None or data.color_stock is not None:
                raise HTTPException(status_code=400, detail="This product tracks stock per colour and size — change those counts instead.")
            if data.variant_stock is not None:
                try:
                    new_vs = merge_variant_stock_update(before_stock.get("variant_stock") or {}, data.variant_stock)
                except ValueError as e:
                    raise HTTPException(status_code=400, detail=str(e))
                updates["variant_stock"] = new_vs
                updates["stock"] = derive_total_from_variants(new_vs)
        else:
            if data.variant_stock is not None:
                raise HTTPException(status_code=400, detail="This product doesn't track stock per colour and size.")
            if data.stock is not None:
                updates["stock"] = max(0, data.stock)
            if data.size_stock is not None:
                updates["size_stock"] = data.size_stock
            if data.color_stock is not None:
                updates["color_stock"] = data.color_stock
        if not updates:
            raise HTTPException(status_code=400, detail="No fields to update")

        res = await run_query(supabase_admin.table("products").update(updates).eq("id", product_id))
        await cache_clear_pattern("products:*")
        await two_layer_clear_pattern("products:filter-options:*")
        mem_clear_pattern("product:")
        logger.info(f"Stock updated for product {product_id} by admin {admin['sub']}: {updates}")
        updated = res.data[0] if res.data else {}
        if before_stock:
            await check_out_of_stock(
                product_id, before_stock.get("name") or "Product",
                before_stock,
                {"stock": updated.get("stock"), "size_stock": updated.get("size_stock"), "color_stock": updated.get("color_stock"), "variant_stock": updated.get("variant_stock")},
            )
        return updated
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update stock for {product_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update stock")


@router.post("/admin/stock/{product_id}/sold")
async def admin_mark_sold(product_id: str, qty: int = 1, admin=Depends(require_admin)):
    """Quick 'mark N sold' action — decrements overall stock by qty (floors at 0)."""
    try:
        res = await run_query(supabase_admin.table("products").select("name,stock,variant_stock").eq("id", product_id).single())
        if not res.data:
            raise HTTPException(status_code=404, detail="Product not found")
        if uses_variant_stock(res.data):
            # A bare "-1" has no colour/size, so it would put the overall total
            # out of step with the per-colour/size counts.
            raise HTTPException(status_code=400, detail="This product tracks stock per colour and size — reduce the exact colour/size instead.")
        old_stock = res.data.get("stock") or 0
        new_stock = max(0, old_stock - max(1, qty))
        await run_query(supabase_admin.table("products").update({"stock": new_stock}).eq("id", product_id))
        await cache_clear_pattern("products:*")
        await two_layer_clear_pattern("products:filter-options:*")
        mem_clear_pattern("product:")
        logger.info(f"Product {product_id} marked sold (-{qty}) by admin {admin['sub']}, new stock={new_stock}")
        await check_out_of_stock(product_id, res.data.get("name") or "Product", {"stock": old_stock}, {"stock": new_stock})
        return {"success": True, "stock": new_stock}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to mark sold for {product_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update stock")