-- TenderScout AI - 010: temporary research session metadata.
--
-- Additive only. Apply with approval; the collector never runs DDL on
-- Postgres. This migration deliberately adds NO document text, chunk text
-- or embedding columns. Those live in the ephemeral session store for new
-- analyses; legacy rows from 006-009 are left untouched.
--
-- Session directory and TTL are configured on the worker (env vars),
-- not in the database. The columns below only let the API and worker
-- find the active session for a tender and show its progress/expiry.

alter table tender_analyses
    add column if not exists research_session_id text,
    add column if not exists research_expires_at timestamptz,
    add column if not exists research_progress text;

create index if not exists idx_tender_analyses_session
    on tender_analyses (research_session_id)
    where research_session_id is not null;
