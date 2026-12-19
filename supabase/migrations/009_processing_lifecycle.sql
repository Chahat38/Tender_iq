-- TenderScout AI - 009: persistent processing lifecycle and priority queue.
--
-- Additive only. Apply with approval; the collector never runs DDL on
-- Postgres. Every statement is safe to re-run. SQLite mirrors this in
-- collector/storage.py (_SCHEMA and _COLUMN_MIGRATIONS) and self-heals on
-- open. `status` lives on opportunities so the queue can skip done rows
-- without joining tender_analyses; the existing content_hash stays the
-- corrigendum key and is reset to 'pending' by the collector when it
-- changes.

alter table opportunities
    add column if not exists status text not null default 'pending';
alter table opportunities
    add column if not exists last_updated timestamptz;
alter table opportunities
    add column if not exists priority integer not null default 0;
alter table opportunities
    add column if not exists relevance_score integer;
alter table opportunities
    add column if not exists relevance_reason text;
alter table opportunities
    add column if not exists failure_reason text;

do $$
begin
    alter table opportunities drop constraint if exists opportunities_status_check;
    alter table opportunities add constraint opportunities_status_check
        check (status in ('pending', 'scraping', 'parsed', 'embedded', 'failed'));
    alter table opportunities drop constraint if exists opportunities_relevance_score_check;
    alter table opportunities add constraint opportunities_relevance_score_check
        check (relevance_score is null or relevance_score between 0 and 100);
end $$;

-- Existing rows entered the new lifecycle as pending; give them a stable
-- first-seen time so the oldest work is claimed first inside a priority.
update opportunities
   set last_updated = coalesce(last_updated, first_seen_at)
 where last_updated is null;

create index if not exists idx_opportunities_processing_queue
    on opportunities (status, priority desc, last_updated);

-- One failing file must not fail the tender: documents carry their own
-- processing state, summary and extracted-text hash. `extraction_status`
-- stays as the reader-level detail (text layer / OCR / failure reason).
alter table opportunity_documents
    add column if not exists processing_status text not null default 'pending';
alter table opportunity_documents
    add column if not exists processing_reason text;
alter table opportunity_documents
    add column if not exists document_summary text;
alter table opportunity_documents
    add column if not exists extracted_content_hash text;

do $$
begin
    alter table opportunity_documents
        drop constraint if exists opportunity_documents_processing_status_check;
    alter table opportunity_documents
        add constraint opportunity_documents_processing_status_check
        check (processing_status in ('pending', 'ok', 'failed'));
end $$;

-- Section headings travel with each RAG chunk for citation display.
alter table tender_document_chunks
    add column if not exists section text;

-- Optional corrigendum marker: listing changes that alter a processed
-- content hash are recorded as such, so reprocessing is auditable.
alter table opportunity_updates
    add column if not exists is_corrigendum boolean not null default false;
