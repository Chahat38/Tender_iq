-- TenderScout AI - 004: filter engine, provenance and page-level documents.
--
-- Additive only: no existing column or table is renamed. Idempotent, so
-- it is safe to re-run and safe on a database created by 001-003.

-- Subject classifier provenance (A4). The primary label stays in
-- opportunities.sector; secondary_sector records the optional second
-- industry and sector_source names who assigned it (rule | document |
-- llm | user).
alter table opportunities
    add column if not exists secondary_sector text,
    add column if not exists sector_source text default 'rule';

-- Buyer normalisation (A8): the canonical name is displayed and used by
-- the buyer typeahead; the raw string is kept in buyer_aliases so nothing
-- is lost.
create table if not exists buyer_aliases (
    id uuid primary key default gen_random_uuid(),
    raw_name text not null,
    canonical_name text not null,
    created_at timestamptz not null default now(),
    unique (raw_name)
);

-- "Wrong industry" corrections (A4). A correction overrides the rule for
-- that tender and is exported weekly as labelled data.
create table if not exists sector_corrections (
    id uuid primary key default gen_random_uuid(),
    opportunity_id bigint not null references opportunities(id) on delete cascade,
    user_id text not null,
    old_sector text,
    new_sector text not null,
    created_at timestamptz not null default now()
);

create index if not exists idx_sector_corrections_created
    on sector_corrections (created_at);

-- Per-page document text with its read method (B2/B3). extracted_text
-- keeps the joined text for search; these columns add the provenance the
-- detail API returns.
alter table opportunity_documents
    add column if not exists extraction_method text,
    add column if not exists extraction_status text,
    add column if not exists page_count integer,
    add column if not exists ocr_pages integer,
    add column if not exists ocr_confidence double precision,
    add column if not exists page_texts text;

-- Extracted field provenance (B3): value, page, source sentence, method
-- and confidence per opportunity field. Kept in its own table so the
-- opportunities contract does not change.
create table if not exists opportunity_field_provenance (
    id uuid primary key default gen_random_uuid(),
    opportunity_id bigint not null references opportunities(id) on delete cascade,
    field_name text not null,
    value text,
    page integer,
    source_sentence text,
    method text not null default 'rule',
    confidence double precision,
    created_at timestamptz not null default now(),
    unique (opportunity_id, field_name)
);

-- Per-user exclude words (A3). Alerts and notifications read the same
-- list through the shared filter engine.
alter table profiles
    add column if not exists exclude_words text;

create table if not exists profile_preferences (
    user_id text primary key,
    exclude_words text,
    updated_at timestamptz not null default now()
);

-- RLS: read-only for the anon key, matching the existing contract. The
-- collector and API use the service role.
alter table buyer_aliases enable row level security;
alter table sector_corrections enable row level security;
alter table opportunity_field_provenance enable row level security;
alter table profile_preferences enable row level security;

drop policy if exists buyer_aliases_read on buyer_aliases;
create policy buyer_aliases_read on buyer_aliases for select using (true);

drop policy if exists sector_corrections_read on sector_corrections;
create policy sector_corrections_read on sector_corrections for select using (true);

drop policy if exists field_provenance_read on opportunity_field_provenance;
create policy field_provenance_read on opportunity_field_provenance
    for select using (true);
