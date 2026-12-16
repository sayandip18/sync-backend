# ADR: SchoolSync schema registry and clean-table service

**Status:** accepted. **Context:** an AI suggests table designs; this service is the safety layer that
checks them against real rows, versions them, and builds typed clean tables without losing a row.

## Decisions (and what was decided against)

1. **"Convertible" is defined once, in SQL functions** (`registry.try_integer`, `parse_date`, ...). The
   check and the build both call them, so a suggestion cannot pass and then reject rows at build time.
   A pure-Python reference plus a parity test over a corpus of tricky values keeps them honest.
   *Against:* converting in Python (row loops, two definitions that drift).
2. **Client names are data.** Physical tables and columns are generated (`clean.ct_<id>`, `c1..cN`,
   mapped by `column_map`); a `source_name` is only ever a bound JSONB key. *Against:* sanitising or
   quoting client names into identifiers.
3. **Build to a side table, swap in one transaction.** One set-based staging pass, indexes after the
   load, then drop-and-rename plus catalog and rejected-values updates commit together. Readers see the
   old complete table or `not_built`. Switching the active version (bonus) works the same way: a view
   `clean.cv_<dataset id>` is dropped and re-created with the pointer update in one transaction, after
   guards on rejected rows and column sums. *Against:* updating in place or loading from a Python loop.
4. **Jobs live in PostgreSQL, run by in-process threads.** A worker holds an advisory lock on its job, so a
   dead worker's job is recognised and queued again, with any number of processes. Groups take turns, at
   most `BUILD_MAX_PER_TENANT` running each. *Against:* RabbitMQ/Celery: the slow part is work inside
   PostgreSQL, not passing jobs around, and a broker would only save up to 0.5 s of start-up on a build
   that takes 10 s or more. Redis is used only for the optional extras below, never for jobs.
5. **Tenant isolation at one point.** One dependency maps key to tenant; repositories need the
   `TenantContext` it makes; another tenant's id is always 404. *Against:* per-tenant schemas or
   row-level security (more moving parts for the same guarantee).
6. **Ordered SQL migrations with a small runner.** The DDL is mostly PostgreSQL-specific (two schemas,
   an immutability trigger, partial indexes). *Against:* Alembic or `create_all()`.

## 50 school groups, 10x bigger files

- **More groups** add rows and catalog entries, not code paths: tables are keyed by `tenant_id` first. Slow
  requests (checks, joins, activations) have a few places each, with a limit per group; over it the answer
  is 503 with `Retry-After`. Checks have their own connections, so quick requests stay quick.
- **10x rows** scale linearly (below). One round for 50 groups the size of Green Valley is then about 50
  minutes of builds on 2 workers (an estimate). `work_mem` of 128 MB applies to each sort or materialize
  step, in builds and in checks, so count several per running query.
- **Still limited:** one very large check is slow for its caller, and a new file rebuilds its whole
  dataset. See `docs/OPEN_ISSUES.md`.

## Production: queue and cache

- **Queue:** move builds to separate worker processes pulling from the same table first (safe, see
  point 4; the request limits above are per process); if load grows, a managed queue (for example SQS) with autoscaled
  workers, keeping PostgreSQL as the source of truth for job status.
- **Cache:** none is needed for correctness. For read load, serve `/rows` from a read replica and add
  `ETag` keyed on the clean table's `built_at`. A rebuild changes a version's contents, so a cache that
  ignores `built_at` would serve stale rows.

## Redis (optional: set `REDIS_URL`)

Off by default. Unset, or down, the service behaves as before: calls time out in 0.25 s, then Redis is
skipped for 5 s so an outage costs one timeout, not one per request. PostgreSQL stays the source of truth.

- **Limits shared across processes.** Checks and join/activation scans count in Redis (atomic script, a
  lease per place so a crashed process gives it back). Without it, N processes allow N times the limit.
  The waiting queue and the activation limit stay per process: they guard that process's request threads.
- **Profile cache**, per column, keyed by a dataset fingerprint (count, max id, max `received_at`, newest
  migration). An approval that changes one column reads one column. Assumes raw rows are reloaded, never
  edited in place; otherwise a stale entry lives until `CACHE_TTL_SECONDS` (1 h). A first check of new
  data is as slow as before.
- **Join cache**, keyed by both clean tables' id and `built_at`: a rebuild cannot serve an old answer.

Load test (`scripts/loadtest.py --groups 20 --big-groups 3 --processes 2 --repeats 2`, one run each,
laptop):

| | no Redis | Redis | Redis killed at 25 s |
|---|---|---|---|
| Most checks at once in PostgreSQL (cap 3) | 6 | 3 | 5 |
| Re-check p50 / p95 | 856 / 7,717 ms | 84 / 345 ms | 118 / 6,848 ms |
| All 20 groups done | 38.7 s | 23.6 s | 39.6 s |

No 500s in any run. With the shared limit, more callers are told to retry (503: 5 against 1), which is the
limit working. After the kill the numbers drift back to the no-Redis column, as intended.

## Benchmark (laptop, `python scripts/benchmark.py`, +/-20%)

| Green Valley attendance | Check | Build |
|---|---|---|
| 250,000 rows (the seed) | 8-10 s | 10-13 s (target < 60 s) |
| 2,500,000 rows (`--scale 10`) | ~101 s | ~115 s |

## Run notes

`make setup migrate seed run test` needs only Python 3.11+ and PostgreSQL 16 (on Windows with another
default Python: `make setup PYTHON="py -3.12"`). Settings come from `.env` (see `.env.example`).
`make test` runs unit, database (`TEST_DATABASE_URL`) and public tests; `make lint` checks style.
