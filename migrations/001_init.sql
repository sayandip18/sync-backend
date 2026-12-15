-- Service tables (DESIGN 6.2). raw_records is owned by seed/load_seed.py and is never touched here;
-- nothing below has a foreign key to it, so `make migrate` is safe before `make seed`.
CREATE SCHEMA IF NOT EXISTS registry;
CREATE SCHEMA IF NOT EXISTS clean;

-- One row per (tenant, dataset). Also the lock target that serialises version numbering.
CREATE TABLE registry.datasets (
    id                      BIGSERIAL UNIQUE,            -- names the bonus view clean.cv_<id>
    tenant_id               TEXT    NOT NULL,
    dataset                 TEXT    NOT NULL,
    latest_version          INTEGER NOT NULL DEFAULT 0,
    active_version          INTEGER,
    previous_active_version INTEGER,
    PRIMARY KEY (tenant_id, dataset)
);

-- Immutable: see the trigger below (R7).
CREATE TABLE registry.dataset_versions (
    tenant_id            TEXT        NOT NULL,
    dataset              TEXT        NOT NULL,
    version              INTEGER     NOT NULL CHECK (version >= 1),
    design               JSONB       NOT NULL,
    design_hash          TEXT        NOT NULL,
    change_type          TEXT        NOT NULL CHECK (change_type IN
        ('first_version', 'column_added', 'type_widened', 'column_renamed', 'column_removed', 'other')),
    changes              JSONB       NOT NULL DEFAULT '{}'::jsonb,
    -- Plain uuid, no FK: suggestions point at versions, and a cycle would make both hard to create.
    source_suggestion_id UUID,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, dataset, version),
    FOREIGN KEY (tenant_id, dataset) REFERENCES registry.datasets (tenant_id, dataset)
);
CREATE INDEX dataset_versions_hash_idx ON registry.dataset_versions (tenant_id, dataset, design_hash);

CREATE FUNCTION registry.forbid_version_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'dataset_versions is immutable: a change is a new version (%)', TG_OP
        USING ERRCODE = 'integrity_constraint_violation';
END $$;

CREATE TRIGGER dataset_versions_immutable
    BEFORE UPDATE OR DELETE ON registry.dataset_versions
    FOR EACH ROW EXECUTE FUNCTION registry.forbid_version_change();
CREATE TRIGGER dataset_versions_no_truncate
    BEFORE TRUNCATE ON registry.dataset_versions
    FOR EACH STATEMENT EXECUTE FUNCTION registry.forbid_version_change();

CREATE TABLE registry.suggestions (
    id                UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id         TEXT        NOT NULL,
    dataset           TEXT        NOT NULL,
    payload           JSONB       NOT NULL,              -- the suggestion exactly as received
    decision          TEXT        NOT NULL CHECK (decision IN ('approved', 'needs_review', 'rejected')),
    change_type       TEXT,                              -- null when nothing changed
    checks            JSONB       NOT NULL,              -- latest result: every check, numbers, failing samples
    status            TEXT        NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'approved', 'rejected', 'superseded')),
    resulting_version INTEGER,
    overrides         JSONB,                             -- what the person changed on approval
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at        TIMESTAMPTZ,
    decided_by        TEXT,
    FOREIGN KEY (tenant_id, dataset, resulting_version)
        REFERENCES registry.dataset_versions (tenant_id, dataset, version)
);
CREATE INDEX suggestions_tenant_idx ON registry.suggestions (tenant_id, id);

-- Catalog of physical clean tables: clean.ct_<id> (R13: versions live side by side).
CREATE TABLE registry.clean_tables (
    id            BIGSERIAL   PRIMARY KEY,
    tenant_id     TEXT        NOT NULL,
    dataset       TEXT        NOT NULL,
    version       INTEGER     NOT NULL,
    status        TEXT        NOT NULL DEFAULT 'building' CHECK (status IN ('building', 'ready', 'failed')),
    column_map    JSONB       NOT NULL DEFAULT '{}'::jsonb,  -- logical column -> generated c1..cN
    rows_received INTEGER,
    rows_loaded   INTEGER,
    rows_rejected INTEGER,
    built_at      TIMESTAMPTZ,
    UNIQUE (tenant_id, dataset, version),
    FOREIGN KEY (tenant_id, dataset, version)
        REFERENCES registry.dataset_versions (tenant_id, dataset, version)
);

CREATE TABLE registry.build_jobs (
    id            UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     TEXT        NOT NULL,
    dataset       TEXT        NOT NULL,
    version       INTEGER     NOT NULL,
    status        TEXT        NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    rows_received INTEGER,
    rows_loaded   INTEGER,
    rows_rejected INTEGER,
    error         TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at    TIMESTAMPTZ,
    finished_at   TIMESTAMPTZ,
    FOREIGN KEY (tenant_id, dataset, version)
        REFERENCES registry.dataset_versions (tenant_id, dataset, version)
);
CREATE INDEX build_jobs_tenant_idx ON registry.build_jobs (tenant_id, id);
-- Worker polling only ever looks at unfinished jobs.
CREATE INDEX build_jobs_active_idx ON registry.build_jobs (created_at) WHERE status IN ('queued', 'running');
-- A second request for a version that is already queued gets the same job back (DESIGN 8.5).
CREATE UNIQUE INDEX build_jobs_one_queued_idx ON registry.build_jobs (tenant_id, dataset, version) WHERE status = 'queued';

CREATE TABLE registry.rejected_values (
    id             BIGSERIAL PRIMARY KEY,
    clean_table_id BIGINT    NOT NULL REFERENCES registry.clean_tables (id) ON DELETE CASCADE,
    tenant_id      TEXT      NOT NULL,
    dataset        TEXT      NOT NULL,
    version        INTEGER   NOT NULL,
    raw_record_id  BIGINT    NOT NULL,                   -- plain bigint: no FK to raw_records
    source_file    TEXT      NOT NULL,
    source_row     INTEGER   NOT NULL,
    column_name    TEXT,                                 -- source column name; null for duplicate_id
    value          TEXT,
    reason         TEXT      NOT NULL CHECK (reason IN ('cannot_convert', 'empty_not_allowed', 'duplicate_id'))
);
-- Keyset pagination on /rejected.
CREATE INDEX rejected_values_page_idx ON registry.rejected_values (clean_table_id, source_file, source_row, column_name);
