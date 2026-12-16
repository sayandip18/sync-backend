# Open issues

Known limits that are not fixed in this PR. Each says what happens today, when it bites, and what to
do. Numbers are stable.

## 1. The suggestion check is synchronous, so very large files make a very slow request

- **Today:** `POST /suggestions` profiles every raw row of the dataset before it answers (the contract
  says it is synchronous and returns 201, not a job). Measured with `scripts/benchmark.py`:
  250,000 rows take 8-10 s, 2,500,000 rows (10x) take about 100 s. Time grows linearly with rows.
- **When it bites:** a file about 10x the Green Valley seed. A client or proxy with a 30-60 s timeout
  would give up while the check keeps running and still stores its result.
- **Contained:** checks have their own connections, 3 at once and 1 per group, and stop after 5 minutes
  (503). One group's slow check no longer affects the others, but its caller still waits.
- **Why it is not fixed here:** `openapi.yaml` fixes the behaviour (201 with the full result), and the
  public and hidden tests expect it. Changing it needs the owner's decision (see the openapi note in
  `docs/PR.md`).
- **Options, cheapest first:**
  1. Profile a sample for the counts and only scan fully for the exact failing rows. This changes the
     numbers the API reports, so the contract has to allow it.
  2. Return `202` with a check job and let clients poll, like builds. Contract change.
  3. Keep it synchronous but cache the per-column profile, so an approval re-check that changes one
     column only re-profiles that column. **Done, with optional Redis** (ADR "Redis"): a repeat check
     went from 8.6 s to 0.3 s on the Green Valley seed. The first check of new data is still a full scan,
     so the problem above remains for the first caller.

## 2. Failing values are capped at 5,000 per check

- **Today:** counts are exact, but the stored list of failing values per check is cut at 5,000
  (`FAILING_VALUES_CAP`). `/rejected` after a build is not capped.
- **When it bites:** someone wants every failing value from a check on a column that is wrong in more
  than 5,000 rows. They should build and read `/rejected` instead.

## 3. A new file rebuilds the whole dataset

- **Today:** a build reads every raw row of the dataset, however few are new.
- **When it bites:** daily files on a dataset of millions of rows: about 2 minutes of build per file at
  2,500,000 rows.
- **What to do:** incremental builds that stage only new files. Duplicate IDs across files and replaced
  files make this a design of its own.

## 4. Reloading a file blocks activation until the active version is rebuilt

- **Today:** the activation guards match rows by raw row id (PR note 48). A reloaded file gets new ids, so
  the new version seems to have lost every row of that file and activation is refused (409).
- **When it bites:** a file is reloaded, then a new version is activated. Rebuilding the active version
  first clears it.
- **What to do:** decide whether a reloaded row is the same row (match on `source_file`, `source_row`).

## 5. Old versions use disk until someone removes them

- **Today:** every built version keeps its table: about 415 MB for 2,500,000 attendance rows.
- **What to do:** run `scripts/prune_versions.py --keep N` (shows its plan; `--apply` does it). It is not
  automatic, because a pruned version answers `not_built` until it is built again.
- **Server settings:** set `temp_file_limit` in PostgreSQL, so one runaway sort cannot fill the disk. Only
  an administrator can, and a 10x build needs several GB of it.

## 6. The limits on slow requests are per process

- **Today:** without Redis, two API processes allow twice as many checks and joins as one. **With
  `REDIS_URL` set** the checks and join/activation scans are counted across processes (measured: 3 at once
  at most, against 6 with two processes). If Redis is down, they fall back to per-process counts.
- **Still per process:** the waiting queue and the activation limit, because they protect that process's
  request threads.
- **What to do without Redis:** lower the settings to match, or count in PostgreSQL if many processes
  are needed.
