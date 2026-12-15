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
4. **Jobs live in PostgreSQL, run by in-process threads.** `FOR UPDATE SKIP LOCKED`, an advisory lock per
   (tenant, dataset, version), at most `BUILD_MAX_PER_TENANT` running per tenant, and tenants with fewer
   running builds claimed first. *Against:* Redis/Celery (no extra services allowed, and not needed yet).
5. **Tenant isolation at one point.** One dependency maps key to tenant; repositories need the
   `TenantContext` it makes; another tenant's id is always 404. *Against:* per-tenant schemas or
   row-level security (more moving parts for the same guarantee).
6. **Ordered SQL migrations with a small runner.** The DDL is mostly PostgreSQL-specific (two schemas,
   an immutability trigger, partial indexes). *Against:* Alembic or `create_all()`.

## 50 school groups, 10x bigger files

- **More tenants** adds rows and catalog entries, not code paths: every table is keyed or indexed by
  `tenant_id` first, each (tenant, dataset, version) has its own clean table (hundreds, not millions),
  and the per-tenant cap plus fair claiming stop one group's backlog starving the rest. Throughput is
  `worker threads x 250k rows / ~10 s`; each running build can use 128 MB of `work_mem`.
- **10x rows** scales linearly (below), and keyset pages stay at a few ms. The one thing that does not
  fit is the synchronous suggestion check (about 100 s at 2.5M rows): see `docs/OPEN_ISSUES.md`.

## Production: queue and cache

- **Queue:** move builds to separate worker processes pulling from the same table first (the code is
  already safe for many workers); if load grows, a managed queue (for example SQS) with autoscaled
  workers, keeping PostgreSQL as the source of truth for job status.
- **Cache:** none is needed for correctness. For read load, serve `/rows` from a read replica and add
  `ETag` keyed on the clean table's `built_at`. A rebuild changes a version's contents, so a cache that
  ignores `built_at` would serve stale rows.

## Benchmark (laptop, `python scripts/benchmark.py`, +/-20%)

| Green Valley attendance | Check | Build |
|---|---|---|
| 250,000 rows (the seed) | 8-10 s | 10-13 s (target < 60 s) |
| 2,500,000 rows (`--scale 10`) | ~101 s | ~115 s |

## Run notes

`make setup migrate seed run test` needs only Python 3.11+ and PostgreSQL 16 (on Windows with another
default Python: `make setup PYTHON="py -3.12"`). Settings come from `.env` (see `.env.example`).
`make test` runs unit, database (`TEST_DATABASE_URL`) and public tests; `make lint` checks style.
