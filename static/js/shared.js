// ═══════════════════════════════════════
// clovical — Shared JS (Premium Redesign)
// ═══════════════════════════════════════

// ─── SVG Icons ────────────────────────────────────────────────────────────
const Icons = {
  heart:    `<svg viewBox="0 0 24 24" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg>`,
  heartFill:`<svg viewBox="0 0 24 24" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" style="fill:#0A0A0A;stroke:#0A0A0A"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg>`,
  bag:      `<svg viewBox="0 0 24 24" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 2 3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z"/><line x1="3" y1="6" x2="21" y2="6"/><path d="M16 10a4 4 0 0 1-8 0"/></svg>`,
  menu:     `<svg viewBox="0 0 24 24" stroke-width="1.5" stroke-linecap="round"><line x1="3" y1="7" x2="21" y2="7"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="17" x2="21" y2="17"/></svg>`,
  x:        `<svg viewBox="0 0 24 24" stroke-width="1.5" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>`,
  arrow:    `<svg viewBox="0 0 24 24" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" fill="none"><line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/></svg>`,
  arrowLeft:`<svg viewBox="0 0 24 24" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" fill="none"><line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/></svg>`,
  check:    `<svg viewBox="0 0 24 24" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" fill="none"><polyline points="20 6 9 17 4 12"/></svg>`,
  truck:    `<svg viewBox="0 0 24 24" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" fill="none"><rect x="1" y="3" width="15" height="13"/><path d="M16 8h4l3 3v5h-7V8z"/><circle cx="5.5" cy="18.5" r="2.5"/><circle cx="18.5" cy="18.5" r="2.5"/></svg>`,
};

// ─── HTML escaping ──────────────────────────────────────────────────────────
// Use this on ANY user-supplied value (customer name, address, review text,
// product name, etc.) before it goes into a template string that's assigned
// to innerHTML. Never interpolate user data into innerHTML unescaped — it
// executes as live HTML/JS in whoever's browser renders it, including the
// admin dashboard.
function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

// ─── Toast ─────────────────────────────────────────────────────────────────
function showToast(message, type = "success") {
  let container = document.getElementById("toast-container");
  if (!container) {
    container = document.createElement("div");
    container.id = "toast-container";
    document.body.appendChild(container);
  }
  const toast = document.createElement("div");
  toast.className = `toast ${type}`;
  toast.textContent = message;
  container.appendChild(toast);
  setTimeout(() => { toast.style.opacity = "0"; toast.style.transition = "opacity .4s"; }, 2600);
  setTimeout(() => toast.remove(), 3000);
}

// ─── API Helper ───────────────────────────────────────────────────────────
async function apiFetch(url, options = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...options.headers },
    ...options
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: "Request failed" }));
    const e = new Error(err.detail || `HTTP ${res.status}`);
    e.status = res.status;
    e.data = err;   // full error body (e.g. the checkout's `sold_out` list)
    throw e;
  }
  return await res.json();
}

// ─── Cart cookie (read by the shop microsites) ────────────────────────────
// Mirrors the cart into the "clovical_mc" cookie so a shop microsite
// (luckyfashion.clovical.in, ...) can show the cart icon + a read-only panel.
// It holds ONLY id, size, colour and qty (max 20 lines), as
// encodeURIComponent(JSON.stringify([[id, size, color, qty], ...])) — no names,
// prices, images or personal data. localStorage stays the source of truth; the
// microsite server treats this cookie as untrusted input.
const CartCookie = {
  NAME: "clovical_mc",
  MAX_LINES: 20,
  MAX_LEN: 3800,                 // keep well under the ~4 KB browser cookie limit
  MAX_AGE: 60 * 60 * 24 * 30,    // 30 days, refreshed on every page load
  _attrs(maxAge) {
    const h = location.hostname.toLowerCase();
    // Shared with shop subdomains on the real domain; host-only on localhost,
    // *.up.railway.app and any other host.
    const domain = (h === "clovical.in" || h.endsWith(".clovical.in")) ? "; Domain=.clovical.in" : "";
    return "; Path=/" + domain + "; Max-Age=" + maxAge + "; SameSite=Lax" +
      (location.protocol === "https:" ? "; Secure" : "");
  },
  // items: the cart lines to mirror (defaults to the current localStorage cart).
  sync(items) {
    try {
      if (!Array.isArray(items)) items = Cart.get();
      const lines = [];
      for (const i of items) {
        if (lines.length >= this.MAX_LINES) break;
        if (!i || i.id === undefined || i.id === null) continue;
        const qty = Math.max(1, Math.min(100, parseInt(i.qty, 10) || 1));
        lines.push([String(i.id), String(i.size ?? ""), String(i.color ?? ""), qty]);
      }
      let value = encodeURIComponent(JSON.stringify(lines));
      while (lines.length && value.length > this.MAX_LEN) {
        lines.pop();
        value = encodeURIComponent(JSON.stringify(lines));
      }
      if (!lines.length) { this.clear(); return; }
      document.cookie = this.NAME + "=" + value + this._attrs(this.MAX_AGE);
    } catch (e) { /* cookies blocked or cart unreadable: the cart itself is unaffected */ }
  },
  clear() {
    try { document.cookie = this.NAME + "=" + this._attrs(0) + "; Expires=Thu, 01 Jan 1970 00:00:00 GMT"; } catch (e) {}
  },
};

// ─── Cart ─────────────────────────────────────────────────────────────────
const Cart = {
  get() { return JSON.parse(localStorage.getItem("clovical_cart") || "[]"); },
  save(items) { localStorage.setItem("clovical_cart", JSON.stringify(items)); CartCookie.sync(items); updateCartBadge(); CartSync.schedulePush(); },
  add(product, size, color) {
    const items = this.get();
    const existing = items.find(i => i.id === product.id && i.size === size && i.color === color);
    if (existing) {
      existing.qty = (existing.qty || 1) + 1;
    } else {
      items.push({ id: product.id, name: product.name, price: product.our_price, image: product.image, size, color, qty: 1 });
    }
    this.save(items);
    showToast("Added to cart");

    // ─── GA4: add_to_cart ─────────────────────────────────────────────
    window.dataLayer = window.dataLayer || [];
    window.dataLayer.push({ ecommerce: null }); // clear previous ecommerce object
    window.dataLayer.push({
      event: "add_to_cart",
      ecommerce: {
        items: [{
          item_id: product.id,
          item_name: product.name,
          price: product.our_price,
          item_category: product.category || undefined,
          quantity: 1
        }]
      }
    });
  },
  remove(id, size, color) {
    const items = this.get().filter(i => !(i.id === id && i.size === size && i.color === color));
    this.save(items);
  },
  count() { return this.get().reduce((s, i) => s + (i.qty || 1), 0); },
  // Sold-out lines stay in the cart (greyed out) but are never bought or charged.
  // The set is filled by StockCheck below and lives in memory only: it is never
  // saved to localStorage or synced to the server, so it can't go stale.
  soldOut: new Set(),
  _key(i) { return JSON.stringify([String(i.id).toLowerCase(), i.size, i.color]); },
  isSoldOut(i) { return this.soldOut.has(this._key(i)); },
  payable() { return this.get().filter(i => !this.isSoldOut(i)); },
  total() { return this.payable().reduce((s, i) => s + i.price * (i.qty || 1), 0); },
  // Emptying only localStorage is NOT enough for a logged-in customer: the
  // server still holds the old cart, and CartSync.init() merges it back into
  // the browser on the next page load (that is why ordered items reappeared).
  // So the empty cart is pushed to the server right away as well.
  clear() { localStorage.removeItem("clovical_cart"); CartCookie.clear(); updateCartBadge(); CartSync.pushCleared(); }
};

// ─── Stock check (sold-out lines) ─────────────────────────────────────────
// Nothing is reserved when an item is added to the cart, so a line can sell out
// (or run short) before it is bought. This asks the server how many units of
// each EXACT colour + size are left (public endpoint, so guests too), marks
// sold-out lines in Cart.soldOut (they stay in the cart, greyed out) and lowers
// the qty of lines that have fewer units left than the cart holds.
const StockCheck = {
  // Returns { lowered, soldOut }, or null if the check failed. Failing open is
  // safe: create_order checks stock again when the order is placed.
  async run() {
    const sent = Cart.get().slice(0, 20);
    if (!sent.length) { Cart.soldOut.clear(); return { lowered: [], soldOut: [] }; }
    let res;
    try {
      res = await apiFetch("/api/products/stock-check", {
        method: "POST",
        body: JSON.stringify({ items: sent.map(i => ({ id: i.id, size: i.size, color: i.color, qty: i.qty || 1 })) }),
      });
    } catch (e) { return null; }
    const rows = (res && res.items) || [];
    Cart.soldOut.clear();
    return this._apply(sent.map((i, idx) => ({
      id: i.id, size: i.size, color: i.color,
      available: rows[idx] && typeof rows[idx].available === "number" ? rows[idx].available : null,
    })));
  },

  // The `sold_out` list from a 409 on /api/orders/create:
  // [{ product_id, size, color, available }]
  applyShortages(list) {
    return this._apply((list || []).map(s => ({ id: s.product_id, size: s.size, color: s.color, available: s.available })));
  },

  // available <= 0 -> sold out; 0 < available < qty -> qty lowered to available.
  _apply(pairs) {
    const cart = Cart.get();
    const lowered = [], soldOut = [];
    let changed = false;
    pairs.forEach(p => {
      if (p.available === null || p.available === undefined) return;
      const key = Cart._key(p);
      const item = cart.find(i => Cart._key(i) === key);
      if (!item) return;
      const want = item.qty || 1;
      if (p.available <= 0) {
        Cart.soldOut.add(key);
        soldOut.push(item);
      } else if (p.available < want) {
        lowered.push({ item, from: want, to: p.available });
        item.qty = p.available;
        changed = true;
      }
    });
    if (changed) Cart.save(cart);
    return { lowered, soldOut };
  },

  // Tells the customer about every qty that was lowered. (Sold-out lines are
  // shown on the page itself, so they get no toast here.)
  notify(r) {
    ((r && r.lowered) || []).forEach(l =>
      showToast(`Only ${l.to} left of ${l.item.name} (${l.item.size}, ${l.item.color}). Quantity lowered from ${l.from}.`, "warning"));
  },
};

// ─── Wishlist ─────────────────────────────────────────────────────────────
const Wishlist = {
  get() { return JSON.parse(localStorage.getItem("clovical_wishlist") || "[]"); },
  save(items) { localStorage.setItem("clovical_wishlist", JSON.stringify(items)); updateWishlistBadge(); CartSync.schedulePush(); },
  toggle(product) {
    const items = this.get();
    const idx = items.findIndex(i => i.id === product.id);
    if (idx > -1) {
      items.splice(idx, 1);
      showToast("Removed from wishlist", "warning");
    } else {
      items.push({ id: product.id, name: product.name, price: product.our_price, image: product.image });
      showToast("Saved to wishlist");
    }
    this.save(items);
    return idx === -1;
  },
  has(id) { return this.get().some(i => i.id === id); },
  count() { return this.get().length; },
  // Wishlists saved by older versions stored a shopkeeper `code` per item.
  // Customers must never see it, so drop it from localStorage. Everything else
  // on the item is kept, so existing wishlists keep working. Writes straight
  // to localStorage (no server push needed: the server drops it on its own).
  scrub() {
    try {
      const items = this.get();
      if (items.some(i => i && "code" in i)) {
        localStorage.setItem("clovical_wishlist", JSON.stringify(items.map(i => { const { code, ...rest } = i; return rest; })));
      }
    } catch (e) { /* corrupt/blocked storage: nothing to clean */ }
  }
};

// ─── Cart/Wishlist server sync (logged-in customers only) ─────────────────
// Cart/Wishlist above always write to localStorage first — that never
// changes, so guests and pre-sync page loads work exactly as before. For a
// logged-in customer, CartSync additionally: (1) once per page load, merges
// whatever's already saved on the server with whatever's in this browser's
// localStorage, so switching devices or clearing site data doesn't lose a
// cart; (2) after every local Cart/Wishlist change, pushes the merged state
// back up (debounced, so rapid qty changes don't spam the API).
const CartSync = {
  _loggedIn: null,        // null = not checked yet, true/false once known
  _pushTimer: null,

  async init() {
    try {
      const me = await apiFetch("/api/customer-auth/me");
      this._loggedIn = !!me.logged_in;
      if (!this._loggedIn) return;

      const server = await apiFetch("/api/cart/mine");
      // Items the server stripped (their shop's products can't be ordered online).
      this._dropRemoved(server.removed);
      const mergedCart = this._mergeCart(Cart.get(), server.cart || []);
      const mergedWishlist = this._mergeWishlist(Wishlist.get(), server.wishlist || []);
      Cart.save(mergedCart);
      Wishlist.save(mergedWishlist);
      // Push the merged result back so the server has anything that was
      // only local (e.g. added while offline/guest, then logged in).
      this._pushNow();
    } catch (e) {
      // Not logged in, or the check failed — Cart/Wishlist already work
      // fine from localStorage alone, so there's nothing else to do here.
      this._loggedIn = this._loggedIn ?? false;
    }
  },

  // Removes items the server refused (showcase shops) from this browser's cart,
  // tells the customer, and lets the cart page re-render. Writes localStorage
  // directly so it does not trigger another push.
  _dropRemoved(removed) {
    if (!removed || !removed.length) return;
    const ids = new Set(removed.map(r => String(r.id)));
    localStorage.setItem("clovical_cart", JSON.stringify(Cart.get().filter(i => !ids.has(String(i.id)))));
    CartCookie.sync();
    updateCartBadge();
    const names = removed.map(r => r.name).join(", ");
    showToast(`${names} can't be ordered online, so it was removed from your cart. Please visit the shop.`, "warning");
    window.dispatchEvent(new CustomEvent("cart-items-removed", { detail: { items: removed } }));
  },

  // Local qty wins ties (favors whatever the customer just did in this
  // browser); items only present on one side are unioned in.
  _mergeCart(local, server) {
    const merged = local.map(i => ({ ...i }));
    for (const sItem of server) {
      const match = merged.find(i => i.id === sItem.id && i.size === sItem.size && i.color === sItem.color);
      if (!match) merged.push({ ...sItem });
    }
    return merged;
  },

  _mergeWishlist(local, server) {
    const merged = local.map(i => ({ ...i }));
    for (const sItem of server) {
      if (!merged.some(i => i.id === sItem.id)) merged.push({ ...sItem });
    }
    return merged;
  },

  // Called by Cart.save()/Wishlist.save() on every change. No-ops for
  // guests (this._loggedIn is false/null until init() resolves).
  schedulePush() {
    if (!this._loggedIn) return;
    clearTimeout(this._pushTimer);
    this._pushTimer = setTimeout(() => this._pushNow(), 800);
  },

  // Pushes are queued one after another, and each one reads the cart at the
  // moment it actually runs — so an older push can never land after (and undo)
  // a newer one, e.g. the empty cart sent right after a successful order.
  _chain: Promise.resolve(),

  _pushNow(options = {}) {
    this._chain = this._chain.then(async () => {
      try {
        const res = await apiFetch("/api/cart/mine", {
          method: "PUT",
          body: JSON.stringify({ cart: Cart.get(), wishlist: Wishlist.get() }),
          ...options,
        });
        this._dropRemoved(res && res.removed);
      } catch (e) {
        // Best-effort — localStorage already has the source of truth for
        // this browser, so a failed sync just means it retries next change.
      }
    });
    return this._chain;
  },

  // Called by Cart.clear(): cancels any waiting debounced push and sends the
  // now-empty cart immediately. keepalive lets the request finish even if the
  // page redirects straight away (checkout goes to /my-orders after ~2s).
  pushCleared() {
    if (this._loggedIn === false) return;   // guest: nothing on the server
    clearTimeout(this._pushTimer);
    return this._pushNow({ keepalive: true });
  },
};

document.addEventListener("DOMContentLoaded", () => { Wishlist.scrub(); CartSync.init(); });

function updateCartBadge() {
  const badge = document.getElementById("cart-badge");
  if (badge) {
    const count = Cart.count();
    badge.textContent = count;
    badge.style.display = count > 0 ? "flex" : "none";
  }
}

function updateWishlistBadge() {
  const badge = document.getElementById("wishlist-badge");
  if (badge) {
    const count = Wishlist.count();
    badge.textContent = count;
    badge.style.display = count > 0 ? "flex" : "none";
  }
}

// ─── Skeleton ─────────────────────────────────────────────────────────────
function skeletonCards(container, count = 6) {
  container.innerHTML = Array(count).fill(`
    <div class="skeleton-card">
      <div class="skeleton skeleton-img"></div>
      <div style="padding:14px 16px">
        <div class="skeleton skeleton-text" style="width:65%;margin-bottom:8px"></div>
        <div class="skeleton skeleton-text" style="width:35%;height:11px"></div>
      </div>
    </div>
  `).join("");
}

// ─── Format ───────────────────────────────────────────────────────────────
function formatPrice(n) { return "₹" + Number(n).toLocaleString("en-IN"); }

// ─── Product Card ─────────────────────────────────────────────────────────
function renderProductCard(p) {
  const wishlisted = Wishlist.has(p.id);
  // Discount logic
  const hasDiscount = p.mrp && p.mrp > p.our_price;
  const discountPct = hasDiscount ? Math.round((1 - p.our_price / p.mrp) * 100) : 0;
  const priceHtml = hasDiscount
    ? `<div class="product-card-price">
        <span class="price-current">${formatPrice(p.our_price)}</span>
        <span class="price-mrp">${formatPrice(p.mrp)}</span>
        <span class="price-badge">-${discountPct}%</span>
       </div>`
    : `<div class="product-card-price">${formatPrice(p.our_price)}</div>`;

  return `
    <div class="product-card" onclick="window.location='/product/${p.id}'">
      <div class="product-img-wrap">
        <img class="product-img" src="${p.image || '/static/images/placeholder.svg'}" alt="${p.name}" loading="lazy">
        ${hasDiscount ? `<div class="discount-badge">-${discountPct}%</div>` : ''}
        <div class="product-card-overlay">
          <span class="btn btn-primary btn-sm" style="pointer-events:none">View Details</span>
        </div>
        <button class="wishlist-btn ${wishlisted ? 'active' : ''}"
          onclick="event.stopPropagation(); toggleWishlist(this, ${JSON.stringify(p).replace(/"/g,'&quot;')})"
          title="Save to wishlist">
          ${wishlisted ? Icons.heartFill : Icons.heart}
        </button>
      </div>
      <div class="product-card-body">
        ${p.category ? `<div class="product-card-category">${p.category}</div>` : ''}
        <div class="product-card-name">${p.name}</div>
        ${priceHtml}
      </div>
    </div>
  `;
}

function toggleWishlist(btn, product) {
  const added = Wishlist.toggle(product);
  btn.innerHTML = added ? Icons.heartFill : Icons.heart;
  btn.classList.toggle("active", added);
}

// ─── Mobile Nav ───────────────────────────────────────────────────────────
function toggleMobileMenu() {
  const nav = document.getElementById("mobile-nav");
  const hamBtn = document.getElementById("hamburger-btn");
  if (!nav) return;
  const isOpen = nav.classList.toggle("open");
  if (hamBtn) hamBtn.innerHTML = isOpen ? Icons.x : Icons.menu;
}

// ─── Init ─────────────────────────────────────────────────────────────────
document.addEventListener("DOMContentLoaded", () => {
  CartCookie.sync();
  updateCartBadge();
  updateWishlistBadge();
  initPushForLoggedInCustomer();
});

// ─── Push notifications (real browser/phone popups) ────────────────────────
// Additive to the in-app notification bell on My Orders — only relevant for
// a logged-in customer, so this checks session state via the existing
// /api/customer-auth/me endpoint first and does nothing on guest pages.
// Loaded lazily (only when logged in) so guest browsing pages never pay for
// the extra request or the Firebase SDK download. See
// static/js/push-notifications.js for the actual permission/token flow.
async function initPushForLoggedInCustomer() {
  try {
    const res = await fetch("/api/customer-auth/me", { credentials: "same-origin" });
    if (!res.ok) return;
    const data = await res.json();
    if (!data.logged_in) return;

    const script = document.createElement("script");
    script.src = "/static/js/push-notifications.js";
    script.onload = () => {
      if (window.ClovicalPush) window.ClovicalPush.init("customer");
    };
    document.head.appendChild(script);
  } catch (e) {
    // silent — push is a nice-to-have, never block the page on it
  }
}