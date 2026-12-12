"""
Shared helpers for stock.

TWO STOCK MODELS LIVE SIDE BY SIDE
──────────────────────────────────
1. COLOR-FIRST (new)  — products.variant_stock = {"White": {"S": 3, "M": 5}, ...}
   Stock exists only per colour AND per size. `products.stock` is never typed
   in by anyone: it is always re-derived as the sum of every colour/size count.
   `size_stock` / `color_stock` stay empty ({}) for these products.
   A colour/size pair that is not in the map is NOT sold (it is not "unlimited").

2. LEGACY (old products) — variant_stock is {} and the old size_stock /
   color_stock / stock columns keep working exactly as before. No data is
   converted: a legacy product has no way to say how many of each size exist
   in each colour, so guessing would be wrong.

`products.stock` is kept (as a derived total) only because the storefront
filters, the atomic order-time stock lock, microsites and analytics all read
it. It is no longer an input anywhere for colour-first products.
"""
import re
from typing import Any, Optional

MAX_COLORS = 12
MAX_SIZES_PER_COLOR = 20
MAX_LABEL_LEN = 40
MAX_UNITS_PER_VARIANT = 100000

# Characters that would break the HTML / inline-JS the storefront builds from
# colour and size names (they are used as chip labels and in onclick handlers).
_BAD_LABEL_CHARS = re.compile(r'[<>"`\\\x00-\x1f\x7f]')

_SIZE_ORDER = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "2XL", "3XL", "4XL", "5XL", "FREE SIZE"]


def derive_total_stock(size_stock: dict | None, fallback: int = 1) -> int:
    """
    LEGACY helper (unchanged). Sums a size_stock map like {"S": 4, "M": 0, "L": 2}.
    `fallback` is only used when size_stock is empty/missing entirely.
    """
    if not size_stock or not isinstance(size_stock, dict):
        return max(0, fallback)
    total = 0
    for v in size_stock.values():
        if isinstance(v, (int, float)) and v > 0:
            total += int(v)
    return total


# ─── colour-first helpers ─────────────────────────────────────────────────

def clean_label(value: Any) -> str:
    """Trim/collapse whitespace, drop characters that break HTML/JS, cap length.
    The same rules run in the browser, so what the shopkeeper sees is what is stored."""
    s = str(value if value is not None else "")
    s = s.replace("'", "\u2019").replace(",", " ")
    s = _BAD_LABEL_CHARS.sub("", s)
    s = " ".join(s.split())
    return s[:MAX_LABEL_LEN]


def uses_variant_stock(product: dict | None) -> bool:
    """True when this product tracks stock per colour AND size."""
    vs = (product or {}).get("variant_stock")
    return isinstance(vs, dict) and any(isinstance(v, dict) and v for v in vs.values())


def _to_count(v: Any) -> Optional[int]:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str) and re.fullmatch(r"\d{1,9}", v.strip()):
        return int(v.strip())
    return None


def derive_total_from_variants(variant_stock: dict | None) -> int:
    """Total units across every colour and size."""
    if not isinstance(variant_stock, dict):
        return 0
    total = 0
    for sizes in variant_stock.values():
        if isinstance(sizes, dict):
            for n in sizes.values():
                if isinstance(n, (int, float)) and not isinstance(n, bool) and n > 0:
                    total += int(n)
    return total


def variant_count(variant_stock: dict | None, color: str, size: str) -> Optional[int]:
    """Units of this colour+size, or None if that pair is not stocked at all."""
    if not isinstance(variant_stock, dict):
        return None
    sizes = variant_stock.get(color)
    if not isinstance(sizes, dict) or size not in sizes:
        return None
    n = sizes[size]
    if isinstance(n, bool) or not isinstance(n, (int, float)):
        return None
    return int(n)


def color_total(variant_stock: dict | None, color: str) -> int:
    sizes = (variant_stock or {}).get(color)
    return derive_total_from_variants({color: sizes}) if isinstance(sizes, dict) else 0


def apply_variant_delta(variant_stock: dict, color: str, size: str, delta: int) -> dict:
    """Returns a COPY with colour/size adjusted by delta (floored at 0).
    Unchanged copy if that pair isn't stocked."""
    out = {c: dict(s) if isinstance(s, dict) else s for c, s in (variant_stock or {}).items()}
    if isinstance(out.get(color), dict) and size in out[color]:
        out[color][size] = max(0, int(out[color][size]) + int(delta))
    return out


def ordered_sizes(sizes) -> list:
    """De-duplicates and sorts sizes: S/M/L-style first, then numbers ascending,
    then anything custom in the order it was typed."""
    seen, uniq = set(), []
    for s in sizes:
        if s not in seen:
            seen.add(s)
            uniq.append(s)

    def key(item):
        idx, s = item
        up = s.upper()
        if up in _SIZE_ORDER:
            return (0, _SIZE_ORDER.index(up), idx)
        if re.fullmatch(r"\d+(\.\d+)?", s):
            return (1, float(s), idx)
        return (2, 0, idx)

    return [s for _, s in sorted(enumerate(uniq), key=lambda it: key((it[0], it[1])))]


def parse_variants_payload(raw: str) -> list[dict]:
    """
    Validates the shopkeeper form's colour blocks.
    Input JSON:  [{"color": "White", "sizes": {"S": 3, "M": 5}}, ...]
    Returns the cleaned list. Raises ValueError with a message that is safe to
    show to the shopkeeper.
    """
    import json
    try:
        data = json.loads(raw) if raw else []
    except Exception:
        raise ValueError("Colour details could not be read. Please try again.")
    if not isinstance(data, list) or not data:
        raise ValueError("Add at least one colour.")
    if len(data) > MAX_COLORS:
        raise ValueError(f"You can add at most {MAX_COLORS} colours to one product.")

    out, seen = [], set()
    for block in data:
        if not isinstance(block, dict):
            raise ValueError("Colour details could not be read. Please try again.")
        color = clean_label(block.get("color"))
        if not color:
            raise ValueError("Every colour needs a name.")
        if color.casefold() in seen:
            raise ValueError(f"Colour '{color}' is added twice.")
        seen.add(color.casefold())

        raw_sizes = block.get("sizes")
        if not isinstance(raw_sizes, dict) or not raw_sizes:
            raise ValueError(f"Pick at least one size for {color}.")
        if len(raw_sizes) > MAX_SIZES_PER_COLOR:
            raise ValueError(f"{color} has too many sizes (max {MAX_SIZES_PER_COLOR}).")

        sizes: dict[str, int] = {}
        for k, v in raw_sizes.items():
            size = clean_label(k)
            if not size:
                raise ValueError(f"A size name is empty in {color}.")
            if size.casefold() in {x.casefold() for x in sizes}:
                raise ValueError(f"Size '{size}' is added twice in {color}.")
            n = _to_count(v)
            if n is None or n < 0:
                raise ValueError(f"Enter how many pieces of size {size} you have in {color} (a whole number, 0 or more).")
            if n > MAX_UNITS_PER_VARIANT:
                raise ValueError(f"Stock for {color} / {size} is too large.")
            sizes[size] = n
        if not any(n > 0 for n in sizes.values()):
            raise ValueError(f"{color} needs stock in at least one size.")
        out.append({"color": color, "sizes": sizes})
    return out


def merge_variant_stock_update(current: dict, incoming: Any) -> dict:
    """
    Stock-page edits: the client sends the whole {colour: {size: n}} map back.
    Only counts of colour/size pairs that already exist may change — this can
    not add or remove colours/sizes (that would drift from product.colors /
    product.sizes). Raises ValueError on anything unexpected.
    """
    if not isinstance(incoming, dict):
        raise ValueError("variant_stock must be an object")
    out = {c: dict(s) for c, s in (current or {}).items() if isinstance(s, dict)}
    for color, sizes in incoming.items():
        if color not in out or not isinstance(sizes, dict):
            raise ValueError(f"Unknown colour '{color}'")
        for size, n in sizes.items():
            if size not in out[color]:
                raise ValueError(f"Unknown size '{size}' for colour '{color}'")
            cnt = _to_count(n)
            if cnt is None or cnt < 0 or cnt > MAX_UNITS_PER_VARIANT:
                raise ValueError(f"Invalid stock for {color} / {size}")
            out[color][size] = cnt
    return out


def prune_variant_stock(variant_stock: dict, colors: list, sizes: list) -> dict:
    """Drops colours/sizes that were removed from the product's colours/sizes lists."""
    keep_c = {c for c in colors}
    keep_s = {s for s in sizes}
    out = {}
    for c, per in (variant_stock or {}).items():
        if c in keep_c and isinstance(per, dict):
            kept = {s: n for s, n in per.items() if s in keep_s}
            if kept:
                out[c] = kept
    return out


# ─── what can be bought right now (cart stock check + create_order pre-check) ──

def available_units(product: dict | None, color: str, size: str) -> int:
    """Units of this exact colour + size that can be bought right now (never < 0).

    Mirrors the checks create_order() makes at order time, so the storefront and
    the order agree:
      - colour-first product: the colour/size count (a pair that is not stocked
        at all is 0), and never more than the product total;
      - legacy product: the product total, further limited by size_stock[size]
        and color_stock[color] where those are tracked (a size or colour that is
        not tracked does not limit anything).
    A missing product is 0.
    """
    if not product:
        return 0
    stock = product.get("stock")
    total = int(stock) if isinstance(stock, (int, float)) and not isinstance(stock, bool) else 0
    if uses_variant_stock(product):
        n = variant_count(product.get("variant_stock"), color, size)
        return max(0, min(total, n)) if n is not None else 0
    limit = total
    for tracked, key in ((product.get("size_stock"), size), (product.get("color_stock"), color)):
        if isinstance(tracked, dict) and key in tracked and tracked[key] is not None:
            try:
                limit = min(limit, int(tracked[key]))
            except (TypeError, ValueError):
                pass
    return max(0, limit)


def _take_units(p: dict, color: str, size: str, n: int) -> None:
    """Deducts n units from an allocate_stock() working copy (never below 0)."""
    p["stock"] = max(0, int(p.get("stock") or 0) - n)
    if uses_variant_stock(p):
        p["variant_stock"] = apply_variant_delta(p["variant_stock"], color, size, -n)
        return
    for field, key in (("size_stock", size), ("color_stock", color)):
        m = p.get(field)
        if isinstance(m, dict) and key in m and m[key] is not None:
            m[key] = max(0, int(m[key]) - n)


def allocate_stock(products: dict, lines: list) -> list:
    """Splits each product's stock across the cart lines, IN CART ORDER, and
    returns how many units each line can actually get (0 .. its qty), in the
    same order as `lines`.

    Lines can share stock: two colours of a legacy product share `stock` and
    `size_stock`, two sizes share `color_stock`, and a duplicate line shares
    everything. Checking each line on its own would count the same unit twice,
    so every line is checked against what the earlier lines left over. The rows
    in `products` are never modified.

    products: {product_id (lower-case string): row with stock, size_stock,
               color_stock, variant_stock}
    lines:    [{"id": ..., "size": ..., "color": ..., "qty": int}, ...]
    """
    work: dict = {}
    granted: list = []
    for line in lines:
        pid = str(line.get("id", "")).lower()
        src = products.get(pid)
        if src is None:
            granted.append(0)
            continue
        p = work.get(pid)
        if p is None:
            p = work[pid] = {
                "stock": src.get("stock"),
                "variant_stock": {c: (dict(s) if isinstance(s, dict) else s)
                                  for c, s in (src.get("variant_stock") or {}).items()},
                "size_stock": dict(src.get("size_stock") or {}),
                "color_stock": dict(src.get("color_stock") or {}),
            }
        color, size = line.get("color"), line.get("size")
        qty = max(0, int(line.get("qty") or 1))
        n = min(qty, available_units(p, color, size))
        granted.append(n)
        if n > 0:
            _take_units(p, color, size, n)
    return granted