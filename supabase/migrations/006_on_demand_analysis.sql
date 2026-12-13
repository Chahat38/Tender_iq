-- TenderScout AI - 006: on-demand tender analysis.
--
-- Additive only: no column or table is renamed or dropped. Idempotent,
-- so it is safe to re-run and safe on a database created by 001-005.
--
-- One user opens one tender and asks for an analysis. The collector
-- reads that tender's source page and its documents, keeps the text (not
-- the files), and stores the structured result plus a chat history.

-- Discovery state per document link. The URL stays the user's link; no
-- file body is stored by the analysis path.
alter table opportunity_documents
    add column if not exists discovered_label text,
    add column if not exists access_status text,
    add column if not exists access_reason text,
    add column if not exists discovered_at timestamptz;

-- One row per tender. status: pending | running | ready | failed.
-- stage names the step in progress (discovering, fetching_documents,
-- reading_documents, analyzing, done). result and sources are JSON text
-- so the SQLite and Postgres backends share one writer.
create table if not exists tender_analyses (
    opportunity_id bigint primary key
        references opportunities(id) on delete cascade,
    status text not null default 'pending',
    stage text,
    fingerprint text,
    result text,
    sources text,
    provider text,
    model text,
    error_message text,
    created_at timestamptz,
    updated_at timestamptz
);

-- Per-tender chat history. citations is JSON text (document, page, quote).
create table if not exists tender_chat_messages (
    id bigserial primary key,
    opportunity_id bigint not null
        references opportunities(id) on delete cascade,
    role text not null,
    message text not null,
    citations text,
    created_at timestamptz not null default now()
);

create index if not exists idx_tender_chat_opportunity
    on tender_chat_messages (opportunity_id, id);

-- RLS: read-only for the anon key, like the rest of the contract. The
-- collector and the API use the service role.
alter table tender_analyses enable row level security;
alter table tender_chat_messages enable row level security;

drop policy if exists tender_analyses_read on tender_analyses;
create policy tender_analyses_read on tender_analyses
    for select using (true);

drop policy if exists tender_chat_read on tender_chat_messages;
create policy tender_chat_read on tender_chat_messages
    for select using (true);
