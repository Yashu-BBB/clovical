-- ═══════════════════════════════════════════════════════════════════════════
-- schema_microsites.sql — shop microsites (luckyfashion.clovical.in, ...)
--
-- FOR DOCUMENTATION AND DISASTER RECOVERY ONLY.
-- Both tables ALREADY EXIST in production (same Supabase project as the main
-- site). You do NOT need to run this file for the merge / cutover.
--
-- It is fully idempotent: every statement is "if not exists", so running it
-- against the live database changes nothing. It never drops or alters
-- existing data, and never touches shopkeepers / products / any other table.
-- ═══════════════════════════════════════════════════════════════════════════

-- ─── microsites: one row = one shop subdomain = one brand ──────────────────
create table if not exists microsites (
  id                uuid primary key default gen_random_uuid(),
  subdomain         text unique not null,   -- lowercase letters/digits/hyphens; immutable after creation
  brand_name        text not null,
  logo_url          text,                   -- also used as the shop page's favicon
  meta_title        text,
  meta_description  text,
  meta_keywords     text,
  instagram_url     text,
  template_id       text default 'classic', -- classic | vantage | drft | atelier (unknown/NULL -> classic)
  created_at        timestamptz not null default now()
);

-- Columns added after the original release (safe no-ops where they exist):
alter table microsites add column if not exists template_id text default 'classic';

-- ─── microsite_locations: one row = one physical store of a shop ───────────
create table if not exists microsite_locations (
  id             uuid primary key default gen_random_uuid(),
  microsite_id   uuid not null references microsites(id) on delete cascade,
  shopkeeper_id  text not null,   -- = shopkeepers.id (an integer there; stored as text here, not FK-enforced)
  location_name  text not null,
  address_text   text,
  contact_info   text,
  maps_url       text,
  -- Optional Google-Business-style trust signals (all nullable):
  rating         numeric(2,1),    -- e.g. 4.4  (0.0 - 5.0)
  review_count   integer,         -- e.g. 128
  review_quote   text,            -- short pull-quote
  hours_summary  text,            -- e.g. 'Open until 9 PM'
  created_at     timestamptz not null default now()
);

alter table microsite_locations add column if not exists rating        numeric(2,1);
alter table microsite_locations add column if not exists review_count  integer;
alter table microsite_locations add column if not exists review_quote  text;
alter table microsite_locations add column if not exists hours_summary text;

create index if not exists idx_microsite_locations_microsite_id  on microsite_locations(microsite_id);
create index if not exists idx_microsite_locations_shopkeeper_id on microsite_locations(shopkeeper_id);

-- Notes
--  * The merged app reads and writes these tables with the main app's
--    service-role Supabase client (utils/db.py -> supabase_admin).
--  * Public shop pages read products ONLY through an explicit column list
--    (utils/microsites.py -> PUBLIC_PRODUCT_COLUMNS). shopkeeper_price and
--    shopkeeper_code are never selected.
--  * The app deletes a microsite's locations explicitly before deleting the
--    microsite, so it works with or without the ON DELETE CASCADE above.