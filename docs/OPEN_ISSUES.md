# Open issues

Known limits that are not fixed in this PR. Each says what happens today, when it bites, and what to
do. Newest first.

## 1. The suggestion check is synchronous, so very large files make a very slow request

- **Today:** `POST /suggestions` profiles every raw row of the dataset before it answers (the contract
  says it is synchronous and returns 201, not a job). Measured with `scripts/benchmark.py`:
  250,000 rows take 8-10 s, 2,500,000 rows (10x) take about 100 s. Time grows linearly with rows.
- **When it bites:** a file about 10x the Green Valley seed. A client or proxy with a 30-60 s timeout
  would give up while the check keeps running and still stores its result.
- **Why it is not fixed here:** `openapi.yaml` fixes the behaviour (201 with the full result), and the
  public and hidden tests expect it. Changing it needs the owner's decision (see the openapi note in
  `docs/PR.md`).
- **Options, cheapest first:**
  1. Profile a sample for the counts and only scan fully for the exact failing rows. This changes the
     numbers the API reports, so the contract has to allow it.
  2. Return `202` with a check job and let clients poll, like builds. Contract change.
  3. Keep it synchronous but cache the per-column profile per `(dataset, raw row count)`, so an
     approval re-check that changes one column only re-profiles that column. No contract change, and
     it helps the approve path (which re-profiles everything today).
- **Interim guard if needed:** a statement timeout on the profiling queries that returns a problem+json
  `408` naming the dataset size, instead of holding a connection for minutes.

## 2. Failing values are capped at 5,000 per check

- **Today:** counts are exact, but the stored list of failing values per check is cut at 5,000
  (`FAILING_VALUES_CAP`). `/rejected` after a build is not capped.
- **When it bites:** someone wants every failing value from a check on a column that is wrong in more
  than 5,000 rows. They should build and read `/rejected` instead.
