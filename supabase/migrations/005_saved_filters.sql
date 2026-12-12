-- Saved browse filters (A9): the alert worker applies the same industry,
-- source and buyer lists as the browse page. Additive only.
alter table profile_preferences
    add column if not exists sectors text;

alter table profile_preferences
    add column if not exists source_ids text;

alter table profile_preferences
    add column if not exists buyers text;

comment on column profile_preferences.sectors is
    'JSON array of sector labels; empty means no industry preference';
comment on column profile_preferences.source_ids is
    'JSON array of procurement_sources.id; empty means every source';
comment on column profile_preferences.buyers is
    'JSON array of buyer name substrings; empty means every buyer';
