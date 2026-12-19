-- Subject-only sector classification confidence and document kind.
-- sector_source already exists from the taxonomy migration.
ALTER TABLE opportunities
    ADD COLUMN IF NOT EXISTS sector_confidence REAL;

ALTER TABLE opportunity_documents
    ADD COLUMN IF NOT EXISTS kind TEXT;
