-- TenderScout AI - 012: World Bank web/API notice RAG chunks.
--
-- Notice evidence can come from the official World Bank API payload or the
-- official notice webpage. It has no attachment row, so document_id becomes
-- nullable, and each chunk carries provenance metadata for citations.

alter table tender_document_chunks
    alter column document_id drop not null;

alter table tender_document_chunks
    add column if not exists source_type text;
alter table tender_document_chunks
    add column if not exists official_source_url text;
alter table tender_document_chunks
    add column if not exists field_name text;
alter table tender_document_chunks
    add column if not exists notice_reference text;

create unique index if not exists idx_tender_chunks_notice
    on tender_document_chunks (opportunity_id, source_type, chunk_index)
    where source_type is not null;
