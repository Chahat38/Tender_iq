-- TenderScout AI - 008: per-user chat history isolation.
--
-- Additive only. The UI sends its anonymous device user id with each
-- chat request; older rows keep a null user_id so existing histories
-- remain readable. Apply with approval: not applied automatically.

alter table tender_chat_messages add column if not exists user_id text;

create index if not exists idx_tender_chat_user
    on tender_chat_messages (opportunity_id, user_id, id);
