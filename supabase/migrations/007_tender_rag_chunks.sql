-- TenderScout AI - 007: per-tender RAG chunks and embeddings.
--
-- Additive only. One row per extracted document chunk. Chunks belong to
-- exactly one tender and one document; embeddings are stored as JSON
-- text so SQLite and Postgres use the same writer without requiring a
-- vector extension. The chat path filters by opportunity_id first, so
-- knowledge from one tender can never leak into another.

create table if not exists tender_document_chunks (
    id bigserial primary key,
    opportunity_id bigint not null
        references opportunities(id) on delete cascade,
    document_id bigint not null
        references opportunity_documents(id) on delete cascade,
    chunk_index integer not null,
    document_name text not null,
    page integer not null,
    source_url text not null,
    text text not null,
    content_hash text not null,
    embedding_model text,
    embedding text,
    created_at timestamptz not null default now(),
    unique (document_id, chunk_index)
);

create index if not exists idx_tender_chunks_opportunity
    on tender_document_chunks (opportunity_id, id);

create index if not exists idx_tender_chunks_document
    on tender_document_chunks (document_id);

-- Read-only for the anon key, like tender_analyses and tender_chat_messages.
alter table tender_document_chunks enable row level security;

drop policy if exists tender_chunks_read on tender_document_chunks;
create policy tender_chunks_read on tender_document_chunks
    for select using (true);
