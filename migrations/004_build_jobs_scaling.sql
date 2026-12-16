-- How many times a worker has started this job. A job whose worker died is queued again, but only a
-- limited number of times, so a build that kills its worker cannot loop.
ALTER TABLE registry.build_jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;

-- Fair claiming asks "when did this group last get a turn?" for each group with queued work.
CREATE INDEX build_jobs_last_turn_idx ON registry.build_jobs (tenant_id, started_at);
