# SchoolSync: pull request notes

_Written for: reviewers of the `feat/sync-service` pull request. This file is the source for the PR
description (AGENTS.md: what it does, how to test it, what next, what I'm unsure about, every
assumption made)._

## What this does

SchoolSync sits between AI-suggested table designs and the data dashboards read. It:

1. **Checks** each suggested design against the real raw rows (`POST /suggestions`), reporting numbers
   for every check (type conversion at the 0.1% limit, leading-zero IDs, ambiguous dates, empties, ID
   uniqueness) and deciding `approved`, `needs_review` or `rejected`. A wrong suggestion is never saved
   without a flag.
2. **Versions** approved designs as immutable, numbered versions with a change type. A person approves
   a `needs_review` suggestion with overrides (`/approve`); data checks must still pass.
3. **Builds** typed clean tables from the raw rows in the background, losing no row
   (`rows_received = rows_loaded + rows_rejected`), to a side table that is swapped in atomically.
   Clean rows and rejected values are paged by keyset.
4. **Switches the active version without downtime (bonus)** with `activate` and `rollback`: build if
   needed, guard against lost rows and changed totals, then move readers in one transaction.
5. **Checks joins** between two clean tables from the data, never from names, and never calls a join
   that double-counts safe.

Every table is isolated per school group (another group's ids are always 404), errors are
`application/problem+json`, and names from client files are never used as SQL identifiers.

Layout: `app/domain` (pure rules), `app/services` (use-cases, own transactions), `app/db` (SQL and
repositories), `app/api` (routers, auth dependency, errors), `migrations/`. Design choices and what was
rejected are in `docs/ADR.md`; known limits in `docs/OPEN_ISSUES.md`.

## How to test

```
make setup migrate seed run      # Python 3.11+ and PostgreSQL 16 only; copy .env.example to .env first
make test                        # unit + database tests (TEST_DATABASE_URL), then tests/public against a service it starts
make lint
python scripts/benchmark.py      # check/build timings on the seed; add --scale 10 for 2.5M rows
python seed/load_seed.py --term 2   # then run the term 2 public tests
```

- `tests/unit`: every rule including boundaries (exactly 0.1%, just over, just under), the
  `approved => every check passed` invariant, and a test that the domain layer imports no framework.
- `tests/integration`: real PostgreSQL. SQL-vs-Python parity (conversion and the whole profile),
  check -> save -> build -> read, approval, joins, cross-tenant 404 on every endpoint, hostile names,
  swap atomicity under concurrent reads, crash recovery, fair job claiming.
- Bonus tests (`-m bonus`) include reads from the API and straight from the view that run while the
  version is activated and rolled back six times; no read may fail or mix versions.
- `tests/public` (given, unmodified): 20 pass on term 1 data; the 2 term 2 tests pass once term 2 is loaded.

## What I'd do next

- Decide what to do about the synchronous suggestion check at very large sizes
  (`docs/OPEN_ISSUES.md` #1); it is the main place 10x files still hurt.
- Run builds in separate worker processes and, if load grows, a managed queue (ADR).
- Optional Redis is in (ADR "Redis"). Still open there: a metadata cache for the read paths (measure first), and
  a stronger raw-data signal if anything ever edits `raw_records` rows in place.
- Bonus follow-ups: a view's column set changes when the active version's columns do, so a client that
  prepares `SELECT *` on `clean.cv_<id>` gets PostgreSQL's "cached plan must not change result type"
  across such a switch (explicit column lists that exist in both versions are fine). Casting to a fixed
  shape is the fix if dashboards need it.

## What I'm unsure about

- The items marked "(DESIGN 15.2)" below, and in particular whether a confidence-only change should
  count as `other` (I treat it as no change).
- Building duplicate IDs on **typed** values (item 31): safe, but a leading-zero integer ID can lose a
  row the check did not flag.
- `value` for `duplicate_id` records (item 32) is the repeated ID rather than null.
- Whether the hidden tests expect `change_type` on a `needs_review` result (I return it, item 25).

## Gaps the contract leaves open

`openapi.yaml` and the brief settle most behaviour. Where they are silent, the service does what is
listed here. Each item says what was chosen and what to change if a reviewer disagrees. Items marked
**(DESIGN 15.2)** were already open in the design document.

### Conversion and dates (`app/domain/conversion.py`, `dates.py`)

| # | Gap | Chosen behaviour | If you disagree |
|---|-----|------------------|-----------------|
| 1 | How big may an `integer` be? | Integer columns are `bigint`. A value outside the bigint range (more than 19 significant digits, or beyond +/-9.22e18) fails conversion (`cannot_convert`) in both the check and the build. A decimal longer than 1,000 characters also fails. | Otherwise Python would accept a value that PostgreSQL cannot store and a build would crash mid-way. Widen the column type to `numeric` to allow it. |
| 2 | Does `5.` count as a decimal? | No. Decimals are `[+-]?digits[.digits]` or `[+-]?.digits`. | One regex in `conversion.py` and its SQL twin. |
| 3 | Are short dates accepted (`5/7/2026`)? | No. Dates match the format exactly: `DD`, `MM` are two digits, `YYYY` is four. | Relax the per-format regexes in `dates.py`. |
| 4 | Is the month in `DD-Mon-YYYY` case-sensitive? | No. `05-JUL-2026` and `05-Jul-2026` both convert. | Make the pattern case-sensitive. |
| 5 | Does `0000` or month 13 count as a real date? | No. A date must exist in the calendar (year 1 to 9999). | n/a |
| 6 | What is "whitespace" when trimming? | Space, tab, newline, carriage return, form feed, vertical tab only. Python and PostgreSQL agree because the set is explicit. | Other Unicode spaces (for example a no-break space) are not trimmed. |
| 7 | Leading zeros: how strict? | A value whose trimmed text starts with an optional sign, a `0`, then a digit is flagged (`000123`, `07.5`, `-007`, and also `05x`). It is counted for every non-empty value of an integer or decimal column, whether or not the value converts. | Anchor the pattern to whole numeric values if `05x` should not count. |

### Checks, decision and ID (`app/domain/checks.py`, `ids.py`)

| # | Gap | Chosen behaviour |
|---|-----|------------------|
| 8 | A design with no `part_of_id` column | `id_present` fails, so the suggestion is `needs_review` (never auto-approved). |
| 9 | `leading_zeros` / `not_empty` denominators | `leading_zeros` checked = non-empty values; `not_empty` checked = all rows (as the contract says). |
| 10 | `date_ambiguous` when nothing converts | `checked = 0` passes: there is nothing to be ambiguous about (the type check reports the failure). |
| 11 | What is the "ID" compared as? | The check compares trimmed **text** of each ID column, so `000123` and `123` differ. The build compares the **typed** values it stores (see build notes below). |
| 12 | Stored failing values | Every failing value is stored with its row, up to 5,000 per check (`FAILING_VALUES_CAP`) so one wrong column cannot put 250,000 values in a JSON document. Counts are always exact. |

### Versions (`app/domain/diff.py`)

| # | Gap | Chosen behaviour |
|---|-----|------------------|
| 13 | `confidence` and column order | Ignored by the design hash and the diff. A confidence-only change creates no new version. **(DESIGN 15.2 #1)** |
| 14 | `empty_values` order and repeats | Sorted and de-duplicated before hashing. A `format` on a non-date column is ignored. |
| 15 | Rename plus another field change on the renamed column | Still `column_renamed`: the contract only asks for the same `meaning` and `type`. Any change to a *different* column alongside a rename makes it `other`. |
| 16 | Does a rename count as "removing a required column"? | No. Renaming a column that was not allowed to be empty does not force review, and renaming an ID column keeps the ID unchanged. |
| 17 | Added column that is part of the ID | Changes the ID set, so it needs a person even though `column_added` is otherwise automatic. |

### Approval, versions list and joins

| # | Gap | Chosen behaviour |
|---|-----|------------------|
| 18 | Approving a `rejected` suggestion | 409. **(DESIGN 15.2 #2)** |
| 19 | Override naming a column not in the suggestion | 422. **(DESIGN 15.2 #2)** |
| 20 | `GET versions` for a dataset with raw rows and no versions | 200 with `versions: []`; no raw rows is 404. **(DESIGN 15.2 #3)** |
| 21 | Rollback of a non-active version, or with no earlier version | 409. **(DESIGN 15.2 #4)** |
| 22 | Join `match_rate` with no non-empty left values | 0, so the decision is `unsafe`. **(DESIGN 15.2 #5)** |
| 23 | Join threshold | `safe` needs `match_rate >= 0.95` (inclusive, computed in exact integers) and `double_counts == false`. |

### Suggestions, approval and the API surface (`app/services/suggestions.py`, `app/api/`)

| # | Gap | Chosen behaviour |
|---|-----|------------------|
| 24 | `tenant_id` in the body differs from the path | 422 (`invalid_suggestion`). Checked after auth, so another tenant still gets 404 first. |
| 25 | What does `change_type` show on a `needs_review` or `rejected` result? | The change against the latest version, so a person can see why review was forced. It is `null` only when the design is identical to the latest version. |
| 26 | Auto-approve races a concurrent save | The version save re-diffs under the dataset lock. If the latest design moved and the change now needs a person, the suggestion is downgraded to `needs_review` instead of being saved. |
| 27 | A 409 on approval | `type` ends `checks_failed` (data check still failing), `already_approved`, or `not_approvable` (rejected). The new result is in `result` for `checks_failed` only; the stored suggestion is left untouched. |
| 28 | Override that makes the design invalid (for example `type: date` with no `format`) | 422 `invalid_override`, same as an unknown column. |
| 29 | `approved_by` missing | Allowed; `decided_by` is stored as null. |
| 30 | Unknown, malformed or cross-tenant suggestion/job id | 404, including text that is not a UUID. |

### Builds, rows and rejected values (`app/services/builds.py`, `clean_data.py`)

| # | Gap | Chosen behaviour |
|---|-----|------------------|
| 31 | What is a duplicate ID at build time? | Rows are compared on the **typed** values of the ID columns, because the clean table's primary key is on those. So with an integer ID, `01` and `1` collide and the later row is rejected as `duplicate_id`. The check compares trimmed text; the two only differ for a typed ID that an approver already accepted a leading-zero flag on. |
| 32 | `value` for a `duplicate_id` record | The repeated ID as text (for a composite ID, parts joined with ` \| `). The contract allows null; this is more useful. |
| 33 | Order of `/rejected` | `source_file`, `source_row`, `column` using byte (code point) order, with the `duplicate_id` record (column null) last in its row. The `C` collation is set on the columns, because the database default collation would sort `_` and capitals differently from Python. |
| 34 | Order of `/rows` | `source_file` then `source_row`, same code point order. |
| 35 | A second `POST builds` while one is queued | Returns the queued job's id, no second job. A build already *running* does not block a new request: the new job waits behind an advisory lock on (tenant, dataset, version). |
| 36 | A rebuild fails | The previous complete table stays readable. A version that never built successfully reports `not_built`. |
| 37 | Service stops mid-build | The job is queued again and its half-built table dropped. After 2 attempts it is `failed` ("start the build again"), so a build that kills its worker cannot loop. A planned shutdown waits 30 s, then queues long builds again without using an attempt. |
| 38 | `GET rows` without `version` | Active version if one was activated (bonus), otherwise the highest version with a completed build, else 409 `not_built`. |
| 39 | `GET rows/rejected` for a version that does not exist | 404. For one that exists but has no completed build: 409 `not_built`. |
| 40 | JSON form of `decimal` | A JSON number: an integer when the value is whole (`100`), otherwise a float (`7.5`). |
| 41 | `limit` outside 1..1000, or a tampered cursor | 422 (`invalid_request`, `invalid_cursor`). |
| 42 | Build counts | `rows_rejected` counts distinct rows; `/rejected` has one record per failing value, so it can be longer. |

### Performance notes (not contract gaps)

Measured on a laptop (Windows, PostgreSQL 16 defaults apart from the per-statement `work_mem` below),
Green Valley `attendance`, `python scripts/benchmark.py`. Numbers vary by about 20% between runs.

| Rows | Suggestion check | Build (stage / insert / keys / swap) | Target |
|------|------------------|--------------------------------------|--------|
| 250,000 (the seed) | 8-10 s | 10-13 s (5-6 / 2 / 2-3 / 0.5-1.6) | build < 60 s |
| 90,000 (Sunrise) | 3-4 s | 3-4 s | n/a |
| 2,500,000 (10x, `--scale 10`) | 101 s | 115 s (65 / 26 / 19 / 5) | n/a |

- Scaling is linear: 10x the rows costs about 10x the time, with no step blowing up. Keyset pages stay
  at 2-3 ms on the 2.5M-row table because `/rows` walks the `(source_file, source_row)` index.
- What mattered: `MATERIALIZED` staging CTEs (otherwise the planner re-evaluates the conversion
  functions once per reference: 22 s instead of 3 s), a raised `work_mem` for the staging sort (the
  duplicate-ID window sorts every row; at the 4 MB default it spills to disk), keys added after the
  load, and parsing each date's shape once.
- What did not: rewriting the date functions in pure SQL. A SQL function with a `FROM` clause cannot be
  inlined and was 5x slower per call than a thin plpgsql shell; see migration 002/003 comments.
- The suggestion check is synchronous by contract, so at 10x it takes minutes. That is the first thing
  to change at that scale (profile a sample, or make the check a job); noted for the ADR.
- Groups take turns at builds and are capped (`BUILD_MAX_PER_TENANT`); covered by
  `tests/integration/test_job_claiming.py`.
- `scripts/loadtest.py`, same laptop, 50 groups at once (47 with 4,000 attendance rows, 3 with 100,000):
  a full round of checks, builds and joins took 27-31 s with 2 workers, with no 500s and `/rows` at
  106-145 ms p95. 4 and 8 workers took 23-25 s (one 4-worker run took 57 s and did not repeat): at these
  sizes the checks are the limit. With 14 checks of 45,000 rows at once, the slowest read was 0.25 s,
  against 2.3 s before checks had their own connections.
- Not measured: 50 groups at 10x size (about 45 GB of raw rows), and the 2,500,000-row figures above
  predate the scaling changes. Staging time did not change in a paired comparison at 250,000 rows.

### Bonus: activate and rollback (`app/services/activation.py`)

| # | Gap | Chosen behaviour |
|---|-----|------------------|
| 47 | What are the guards compared with? | The version readers saw before: the active version if there is one, else the highest completed build other than the new version (before any activation, readers see the highest build, and building the new one must not make it its own baseline). With nothing to compare with, activation just switches. |
| 48 | "Rows loaded by the active version" | Matched by `raw_record_id`, the identity of a raw row across versions. Rows only the new version loaded (for example term 2 rows) are fine. |
| 49 | Column sums | Every integer or decimal column present in both versions with the same `meaning`, over rows both loaded; compared as exact numerics, with an all-empty sum counted as 0. A column that is empty in both is not a difference. |
| 50 | Activating a version that is not built | The same build job as `POST builds` is queued (or the one in flight is awaited) and the request waits up to 60 s (`ACTIVATION_WAIT_SECONDS`), while the build continues. A failed build is 409 `activation_refused` with the build's error; a timeout is 409 `build_in_progress`; in both nothing changes. |
| 51 | Activating the already-active version | 200 no-op, even if its table was never rebuilt. |
| 52 | What `rollback` does to the history | It sets the active version back to the one before and clears "the one before", so rolling back twice in a row is 409. Activating again records a new "before". |
| 53 | Rolling back with nothing active, or a version that is not active | 409 `activation_refused` **(DESIGN 15.2 #4)**. Unknown version is 404. |
| 54 | Rebuilding the active version | The build's swap drops and re-creates the view in the same transaction (the dataset row is locked, so it cannot interleave with an activation). |
| 55 | Default readers | `GET rows` and `joins/check` without a version use the active version, then the highest build. A page that spans a switch can mix versions across pages, never within one; each answer says its `version`. |

### Joins (`app/services/joins.py`, `app/domain/joins.py`)

| # | Gap | Chosen behaviour |
|---|-----|------------------|
| 43 | Which error comes first? | Dataset or version missing: 404. Column not in that version: 422 `unknown_column`. Types differ: 422 `type_mismatch`. Then a side with no completed build: 409 `not_built`. With no `version` given, "no completed build" is found first (there is no version to look the column up in), so that case is 409. |
| 44 | What is `left_rows`? | Every row of the left clean table, empties included. `match_rate`, `left_unique` and `right_unique` use only non-empty values. |
| 45 | `double_counts` vs `right_unique` | Independent, as the contract defines them. A right side with repeats nobody on the left points at is not unique but does not double-count, so it can still be `safe`. |
| 46 | A column's meaning appears in a version but its table was built from an older column set | Not possible: a version's design is immutable and a clean table is built from exactly one version. |

### Where the design document and the data disagree

DESIGN section 3 says `attendance -> students` on `student_id` is many-to-one and safe because "the
clean students table has a unique ID". With the approvals the public test fixtures make for Green
Valley `students` (ID = `Roll_No` + `Section`, so both `000417` rows load), `student_id` is **not**
unique in the clean table. Attendance rows for `000417` do match two student rows, so the service
reports `double_counts: true` and `unsafe`. That is what R16 requires (the decision comes from the
data), and it agrees with the public test that expects `right_unique: false` for Green Valley
students. If the approver instead made `Roll_No` alone the ID, the later `000417` row would be rejected
as `duplicate_id` and the join would be safe. Sunrise `exam_marks -> students` is safe either way.

## openapi note (nothing in `openapi.yaml` was changed)

Things I would change or clarify in the contract, in rough order of importance. Read, not scored.

1. **`POST /suggestions` is synchronous (201).** Fine at the seed size; at about 10x it takes minutes
   (`docs/OPEN_ISSUES.md`). A `202` check job, or an allowance for sampled counts, would scale.
2. **`503` is not documented.** Every request can get it, with `Retry-After`, when the service is busy or a
   query hits its time limit. Nothing has been changed then, so a client can simply retry.
3. **Undocumented responses.** The text says every request can get 401, but most operations list only
   404/409/422. Also missing: `422` on `POST builds` (bad body), on `GET rows` and `GET rejected`
   (`limit` out of range, bad `cursor`, missing `version`), and on non-integer `{version}` path values.
4. **`rejected` for `duplicate_id`:** the contract says `column` is null but not what `value` is. I
   return the repeated ID.
5. **Approving a `rejected` suggestion:** only "already approved is 409" is stated. I return 409.
6. **Dataset path parameter has no pattern**, though the body `dataset` does. A path value that breaks
   the pattern is simply a dataset that does not exist (404).
7. **Date strictness:** it says "must match the format exactly". Fixed widths (`5/7/2026` fails) and a
   case-insensitive `Mon` are my reading; worth stating.
8. **`rows_rejected` vs `/rejected`:** one counts rows, the other values. A sentence on the `Job` schema
   would stop confusion.
9. **Joins:** the match rate with no non-empty left values (I return 0), and the order of 404/422/409
   when several apply, are unstated.
10. **`Problem.type`:** "a URI or tag ending in a short code". I use `https://schoolsync.example/problems/<code>`.

## Optional Redis

Added after the first review round; it is off unless `REDIS_URL` is set, and every use falls back to the
earlier behaviour when it is unset or down. Why a new library: `redis` (client only), used in
`app/infra/`. No RabbitMQ: the jobs are rows in PostgreSQL and workers run inside the API process, so a
broker would only shave up to 0.5 s of start-up from builds that take 10 s or more.

- **Slow-request limits shared across processes** (closes open issue 6 when Redis is on): checks and
  join/activation scans count in Redis with an atomic script. A crashed process gives its place back when
  its lease runs out (twice the request's own timeout, plus 60 s). Activations still count per process:
  they guard that process's request threads.
- **Cached profiles** (open issue 1, option 3): per column, keyed by a dataset fingerprint, so an approval
  that changes one column reads one column, and an identical re-check reads none.
- **Cached join results**: keyed by both clean tables' id and `built_at`, so a rebuild cannot serve an old
  answer.
- **Assumption:** raw rows are reloaded (delete and insert), never edited in place. Fingerprint =
  count + max(id) + max(received_at) + newest migration. An in-place edit would go unnoticed until the
  cache entry expires (`CACHE_TTL_SECONDS`, 1 hour).
- **Unsure:** the lease length (too short lets a very slow request lose its place; too long keeps a
  crashed process's place for that long), and whether a cached profile of thousands of failing values per
  column (compressed, up to a few hundred KB) is acceptable in your Redis.
- Tests: `tests/unit/test_slots.py` always runs; `tests/integration/test_redis_slots.py` and
  `test_result_cache.py` run when `TEST_REDIS_URL` is set (a throwaway Redis; never `REDIS_URL`).
