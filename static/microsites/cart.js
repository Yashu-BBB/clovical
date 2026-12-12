/* Cart icon + read-only cart panel for the shop microsite templates.
 *
 * Talks to ONE endpoint on this shop host: GET /cart-items (see
 * routers/microsite_public.py). The main site mirrors the cart into the
 * "clovical_mc" cookie; the server reads it (as untrusted input) and answers
 * with this shop's lines plus a bare quantity for other shops.
 *
 * Everything shown comes from that JSON and is inserted with textContent /
 * property assignment, never innerHTML.
 */
(function () {
  'use strict';

  var root = document.querySelector('[data-mscart]');
  if (!root) return;
  var btn = root.querySelector('.mscart-btn');
  var badge = root.querySelector('.mscart-badge');
  var panel = root.querySelector('.mscart-panel');
  if (!btn || !badge || !panel) return;

  panel.setAttribute('tabindex', '-1');             // programmatic focus target only
  var CART_URL = root.getAttribute('data-cart-url') || '';
  var API_URL = root.getAttribute('data-api') || '/cart-items';
  var COOKIE = 'clovical_mc';

  var isOpen = false;
  var seq = 0;                 // ignore responses from superseded requests
  var controller = null;
  var status = 'ready';        // 'loading' | 'ready' | 'error'
  var loaded = false;          // true once we have a real answer (even an empty one)
  var data = { items: [], other_qty: 0, total_qty: 0 };   // last good answer

  // ---- helpers ----
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }
  function count(v) { v = parseInt(v, 10); return isFinite(v) && v > 0 ? v : 0; }
  function str(v) { return v === null || v === undefined ? '' : String(v); }

  function hasCartCookie() {
    var parts = document.cookie ? document.cookie.split(';') : [];
    for (var i = 0; i < parts.length; i++) {
      var c = parts[i].trim();
      if (c.indexOf(COOKIE + '=') === 0 && c.length > COOKIE.length + 1) return true;
    }
    return false;
  }

  function normalize(d) {
    var items = [];
    var raw = d && Array.isArray(d.items) ? d.items : [];
    for (var i = 0; i < raw.length; i++) {
      var r = raw[i] || {};
      items.push({
        name: str(r.name),
        image: /^https:\/\//i.test(str(r.image)) ? str(r.image) : '',
        price_display: str(r.price_display),
        size: str(r.size),
        color: str(r.color),
        qty: count(r.qty) || 1,
        sold_out: r.sold_out === true
      });
    }
    var other = count(d && d.other_qty);
    var mine = 0;
    for (var j = 0; j < items.length; j++) mine += items[j].qty;
    return { items: items, other_qty: other, total_qty: mine + other };
  }

  // ---- badge ----
  function renderBadge() {
    var n = data.total_qty;
    if (n > 0) {
      badge.textContent = n > 99 ? '99+' : String(n);
      badge.hidden = false;
      btn.setAttribute('aria-label', 'Cart, ' + n + (n === 1 ? ' item' : ' items'));
    } else {
      badge.hidden = true;
      badge.textContent = '';
      btn.setAttribute('aria-label', 'Cart');
    }
  }

  // ---- panel ----
  function cartLink(cls, text) {
    var a = el('a', cls, text);
    a.href = CART_URL;
    a.target = '_blank';
    a.rel = 'noopener';
    return a;
  }

  function itemRow(it) {
    var li = el('li', 'mscart-item' + (it.sold_out ? ' is-sold-out' : ''));
    if (it.image) {
      var img = el('img', 'mscart-thumb');
      img.alt = '';
      img.loading = 'lazy';
      img.decoding = 'async';
      img.referrerPolicy = 'no-referrer';
      img.onerror = function () {
        var ph = el('span', 'mscart-thumb');
        ph.setAttribute('aria-hidden', 'true');
        if (img.parentNode) img.parentNode.replaceChild(ph, img);
      };
      img.src = it.image;
      li.appendChild(img);
    } else {
      var ph = el('span', 'mscart-thumb');
      ph.setAttribute('aria-hidden', 'true');
      li.appendChild(ph);
    }
    var info = el('div', 'mscart-info');
    info.appendChild(el('p', 'mscart-name', it.name));
    var variant = [it.size, it.color].filter(Boolean).join(' \u00b7 ');
    var meta = el('p', 'mscart-meta');
    var parts = [];
    if (variant) parts.push(variant);
    if (!it.sold_out && it.price_display) parts.push(it.price_display + ' \u00d7 ' + it.qty);
    else if (!it.sold_out) parts.push('Qty ' + it.qty);
    meta.textContent = parts.join(' \u00b7 ');
    if (it.sold_out) meta.appendChild(el('span', 'mscart-soldout', 'Sold out'));
    info.appendChild(meta);
    li.appendChild(info);
    return li;
  }

  function renderPanel() {
    panel.textContent = '';
    panel.appendChild(el('p', 'mscart-title', 'Your cart'));

    if (status === 'loading') {
      panel.appendChild(el('p', 'mscart-msg', 'Loading your cart\u2026'));
      return;
    }
    if (status === 'error') {
      panel.appendChild(el('p', 'mscart-msg', 'We couldn\u2019t load your cart right now.'));
      var retry = el('button', 'mscart-retry', 'Try again');
      retry.type = 'button';
      retry.addEventListener('click', function () {
        refresh();                                   // re-renders the panel (the button goes away) ...
        panel.focus({ preventScroll: true });        // ... so keep keyboard focus inside it
      });
      panel.appendChild(retry);
      return;
    }

    var items = data.items, other = data.other_qty;
    if (!items.length && !other) {
      panel.appendChild(el('p', 'mscart-msg', 'Your cart is empty.'));
      return;
    }
    if (items.length) {
      var ul = el('ul', 'mscart-list');
      for (var i = 0; i < items.length; i++) ul.appendChild(itemRow(items[i]));
      panel.appendChild(ul);
    } else {
      panel.appendChild(el('p', 'mscart-msg', 'Nothing from this store in your cart yet.'));
    }
    if (other) {
      panel.appendChild(cartLink('mscart-other',
        '+' + other + (other === 1 ? ' product' : ' products') + ' from other stores'));
    }
    panel.appendChild(cartLink('mscart-view', 'View cart'));
  }

  // ---- fetching ----
  function refresh() {
    // No cookie = nothing in the cart: no request needed.
    if (!hasCartCookie()) {
      if (controller) controller.abort();
      seq++;
      data = { items: [], other_qty: 0, total_qty: 0 };
      status = 'ready';
      loaded = true;
      renderBadge();
      if (isOpen) renderPanel();
      return;
    }
    var mine = ++seq;
    if (controller) controller.abort();
    controller = typeof AbortController === 'function' ? new AbortController() : null;
    // Only show "Loading" when there is nothing to show yet; otherwise keep the
    // last answer on screen while the fresh one is on its way.
    if (isOpen && (!loaded || status === 'error')) { status = 'loading'; renderPanel(); }

    fetch(API_URL, {
      method: 'GET',
      credentials: 'same-origin',
      cache: 'no-store',
      headers: { 'Accept': 'application/json' },
      signal: controller ? controller.signal : undefined
    }).then(function (res) {
      if (!res.ok) throw new Error('HTTP ' + res.status);
      return res.json();
    }).then(function (json) {
      if (mine !== seq) return;
      data = normalize(json);
      status = 'ready';
      loaded = true;
      renderBadge();
      if (isOpen) renderPanel();
    }).catch(function (err) {
      if (mine !== seq || (err && err.name === 'AbortError')) return;
      status = 'error';            // the badge keeps its last known number
      if (isOpen) renderPanel();
    });
  }

  // ---- open / close ----
  function position() {
    // Only used by the narrow-screen sheet (position: fixed) in cart.css.
    var r = btn.getBoundingClientRect();
    root.style.setProperty('--mscart-top', Math.round(r.bottom + 8) + 'px');
  }

  function open() {
    isOpen = true;
    position();
    panel.hidden = false;
    btn.setAttribute('aria-expanded', 'true');
    renderPanel();          // show what we have straight away ...
    refresh();              // ... and refresh it
  }

  function close(returnFocus) {
    isOpen = false;
    panel.hidden = true;
    btn.setAttribute('aria-expanded', 'false');
    if (returnFocus) btn.focus();
  }

  btn.addEventListener('click', function () { isOpen ? close(false) : open(); });
  document.addEventListener('click', function (e) {
    if (!isOpen) return;
    // composedPath() is captured when the click is dispatched. root.contains(e.target)
    // would be wrong for a click on something the panel has since re-rendered
    // away (the "Try again" button), and would close the panel.
    var path = typeof e.composedPath === 'function' ? e.composedPath() : [];
    var inside = path.length ? path.indexOf(root) !== -1 : root.contains(e.target);
    if (!inside) close(false);
  });
  document.addEventListener('keydown', function (e) {
    if (isOpen && (e.key === 'Escape' || e.key === 'Esc')) { close(true); }
  });
  root.addEventListener('focusout', function (e) {
    if (isOpen && e.relatedTarget && !root.contains(e.relatedTarget)) close(false);
  });
  window.addEventListener('resize', function () { if (isOpen) position(); });
  window.addEventListener('scroll', function () { if (isOpen) position(); }, { passive: true });

  // Fires on first load AND when the page is restored from the back/forward
  // cache, so the badge is right after the customer returns from the cart.
  window.addEventListener('pageshow', refresh);
})();