-- TenderScout AI - 011: fetched page details and staged fetch runs.
--
-- Additive only. Every statement is safe to re-run. SQLite mirrors this in
-- collector/storage.py (_SCHEMA and _COLUMN_MIGRATIONS) and self-heals on open.
--
-- opportunity_detail_fields keeps every label/value pair read from the
-- tender's own source page. opportunity_fetch_runs keeps the short-lived
-- state of the staged fetch API (start -> one document per call -> finish)
-- so each call can run under 25 s on a serverless host.

create table if not exists opportunity_detail_fields (
    id bigserial primary key,
    opportunity_id bigint not null
        references opportunities(id) on delete cascade,
    label text not null,
    value text not null,
    source_url text,
    fetched_at timestamptz not null default now(),
    unique (opportunity_id, label)
);

create index if not exists idx_detail_fields_opportunity
    on opportunity_detail_fields (opportunity_id, id);

create table if not exists opportunity_fetch_runs (
    id text primary key,
    opportunity_id bigint not null
        references opportunities(id) on delete cascade,
    status text not null default 'running',
    page_url text,
    page_text text,
    candidates text,
    results text,
    details text,
    error_message text,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    finished_at timestamptz
);

create index if not exists idx_fetch_runs_opportunity
    on opportunity_fetch_runs (opportunity_id, created_at desc);

alter table opportunity_documents
    add column if not exists warnings text;
alter table opportunity_documents
    add column if not exists duplicate_of text;

-- Read-only for the anon key, like tender_analyses and tender_document_chunks.
alter table opportunity_detail_fields enable row level security;
alter table opportunity_fetch_runs enable row level security;

drop policy if exists detail_fields_read on opportunity_detail_fields;
create policy detail_fields_read on opportunity_detail_fields
    for select using (true);

drop policy if exists fetch_runs_read on opportunity_fetch_runs;
create policy fetch_runs_read on opportunity_fetch_runs
    for select using (true);
