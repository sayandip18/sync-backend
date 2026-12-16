# AGENTS.md

Instructions for AI coding agents working in this repository.

## Project

SchoolSync Schema Registry & Clean-Table Service. A backend that is the **safety layer** between AI-suggested table designs and the data dashboards read:

1. Checks each AI suggestion against the real rows in `raw_records`.
2. Saves approved designs as immutable, numbered versions.
3. Builds typed clean tables from raw rows using a saved version. No row is lost.
4. Checks whether two clean tables can be joined without double-counting.

There is **no AI model in this service**. Suggestions are given as input (`suggestions/`). All validation is deterministic code that tests claims against data.

Sources of truth: `openapi.yaml` (API) and `DESIGN.md` (design). If this file conflicts with them, stop and ask.

## Stack and hard constraints

- Python 3.11+, FastAPI, PostgreSQL 16. Other libraries are fine, but say why in the PR.
- **No Docker or containers for the service, and PostgreSQL is the only required service.** Redis is optional (`REDIS_URL`; see ADR "Redis"): without it, or when it is down, the service behaves as it did before. It must never be needed for correctness or for `make test`. No RabbitMQ or other broker: queues are PostgreSQL tables (ADR point 4).
- **Do not modify** `openapi.yaml`, `tests/public/`, or `seed/`. If the API looks wrong, add it to the openapi note in the PR description. When ordered to change `openapi.yaml` or the public tests, record what changed and why in `docs/OPENAPI_NOTE.md`.
- No secrets in the repo. Config comes from environment variables only (`.env.example` lists them).

## Commands

```
make setup      # create venv, install dependencies
make migrate    # run migrations (must work on an empty database)
make seed       # run seed/load_seed.py (creates and fills raw_records)
make run        # start the service
make test       # unit + integration + public tests

pytest tests/unit -q                         # unit tests only (no database)
pytest tests/unit/test_conversion.py -k zero # one file / one test
ruff check . && ruff format --check .        # lint
```

Env vars: `DATABASE_URL`, `TEST_DATABASE_URL` (tests must use the test database, never `DATABASE_URL`).

## Layout and layering

```
app/api/        routers, deps (tenant resolution), errors (problem+json), middleware
app/services/   use-cases; own transactions (suggestion, version, build, join, job runner)
app/domain/     PURE functions: conversion, dates, ids, checks/decision, diff, joins, identifiers
app/db/         pool, repositories, SQL builders
migrations/     every table comes from a migration
tests/unit/  tests/integration/  tests/public/ (given, read-only)
```

- `app/domain/` imports **nothing** from FastAPI, the database, or I/O. Rules are plain functions that can be tested without a database.
- Routers parse input and call services. They contain no business rules and no SQL.
- Services own transactions. Repositories never commit.
- Add new rules to `domain/` first, with unit tests, then wire them in.

## Safety rules (non-negotiable)

These are scored heavily. Breaking one can cap the review score or zero a test group.

1. **Never build SQL with f-strings, `%`, or `.format()`.** Use `psycopg.sql.Identifier` for names and bound parameters for every value, including JSONB keys (`row_data ->> %s`).
2. **Client names are hostile.** Table and column names come from school files. Physical clean-table and column names are _generated_ (`clean.ct_<id>`, `c1…cN`) and mapped to logical names through `column_map`. Never use a client name as a physical identifier.
3. **Tenant isolation lives in one place**: the auth dependency in `app/api/deps.py`. Repositories take a tenant context produced only by that dependency. Never hand-roll a tenant check inside a router or query.
4. **Cross-tenant access returns 404**, never 403, and never the data. This applies to suggestions, versions, jobs, rows, rejected values, and joins.
5. **Never approve silently.** An automatic `approved` means every check passed and nothing was flagged. Only an explicit person approval (`/approve`) may accept `leading_zeros`, `date_ambiguous` or a person-needed change, and data checks must still pass (else 409). Model `confidence` never skips or overrides a check.
6. **Versions are immutable.** Never `UPDATE` or `DELETE` a version row. A change is a new version.
7. **No half-built tables.** Build to a side table, then swap in one transaction.
8. **Errors are `application/problem+json`** with a message a person can act on. No stack traces in responses (they go to logs only).

## Domain rules (from the brief)

- API behaviour that must match `openapi.yaml`: `POST /suggestions` is synchronous and returns **201** (no `pending`); activate and rollback are synchronous (200, or 409 when refused); a `source_name` may contain any characters (1–200 long) and is never a 422 for its characters. Only `dataset` has a name pattern.

- A column passes conversion if **≤ 0.1%** of its **non-empty** values fail. Above that, `needs_review`. Always record every failing value and its row.
- An ID with leading zeros (e.g. `000123`) typed as a number can **never** be auto-approved.
- Dates: the suggested format must meet the 0.1% rule. `date_ambiguous` applies only to the four `DD/MM`-style formats: it fails when every value that converts is also a valid date with day and month swapped.
- A column marked `can_be_empty: false` must have no empty values.
- Columns with `part_of_id: true` must be unique **together** and never empty.
- Always report numbers (failed count, duplicate count, which rows), never just pass or fail.
- One failing column does **not** reject a suggestion. Send it to `needs_review` and make the failing column clear.
- Versions are numbered 1, 2, 3 per table. Saving the same design twice creates no new version.
- Version change types: `first_version`, `column_added`, `type_widened`, `column_renamed`, `column_removed`, `other`. `change_type` in a suggestion result is null when nothing changed.
- A change needs a person (`needs_review`) when it is `other`, removes a column whose `can_be_empty` was false, or changes the set of ID columns.
- Builds: `rows received = rows loaded + rows rejected`. Rebuilding the same version creates no duplicates. Versions coexist side by side.
- Joins: decide from the data, never from column names. A join that would double-count rows is **never** safe.

## Database conventions

- Service tables live in schema `registry`; clean tables in schema `clean`.
- Saving a version is **one transaction** (lock the dataset row, hash-check, diff, insert, update).
- Builds use **set-based SQL** (`INSERT ... SELECT` or `COPY`). Never loop over rows in Python.
- Add primary keys and indexes **after** the bulk load.
- Use keyset pagination for `/rows` and `/rejected`, not OFFSET.
- Checking and building must share **one definition of "convertible"**. Change it in one place, and keep the SQL-vs-Python parity tests passing.
- `raw_records` is created by the seed script. Don't change its structure, and don't assume it exists when `make migrate` runs.
- Performance target: Green Valley `attendance` (~250,000 rows) builds in **under 60 seconds**.

## Testing

- Every rule gets unit tests, **including failing cases and boundaries** (exactly 0.1%, just over, just under).
- Integration tests run against real PostgreSQL via `TEST_DATABASE_URL` using **small fixtures**. Use the full seed only for the performance check.
- Required test areas: hostile names (e.g. a column called `marks; DROP TABLE raw_records`), cross-tenant 404s on every endpoint, build twice, version coexistence, row-count identity, same design saved twice.
- Done means: `make test` passes, the public tests are untouched (unless the owner ordered a change) and passing, new behaviour has tests, and lint is clean.

## Code style

- Type hints on all functions. Pydantic models for request and response bodies.
- No bare `except`, no `print`. Use the JSON logger; every log line carries `request_id` and `tenant`.
- Prefer small, pure, well-named functions. Comment _why_, not _what_.

## Git and PRs

- Work on a single branch from main called `feat/sync-service`; never commit to `main`.
- Small commits with messages that tell the story.
- PR description: what it does, how to test it, what you'd do next, what you're unsure about, and every assumption made.
- Keep `README.md` unchanged (it is given); put the benchmark and run notes in the ADR (one page max) and keep it in sync with design changes. If the architecture or plan drifts away from README, ask for human review.

## How to work

- Plan before large changes. Keep diffs small and focused on the task.
- Get one table fully through check → save → build, with tests, before widening scope.
- If the spec is ambiguous, state the assumption in the PR description instead of silently choosing.
- Don't add features that weren't asked for.
- The human owner must be able to explain every line, so explain non-obvious choices in commit messages or comments.
- Run `make test` before saying a task is done.

## Known gotchas

- `make migrate` runs **before** `make seed`, but the seed creates `raw_records`. Migrations can't depend on it.
- `CREATE OR REPLACE VIEW` cannot change a column's type (relevant to the bonus integer → decimal switch). Use `DROP VIEW` + `CREATE VIEW` in one transaction.
- `rows_rejected` counts distinct rows; `rejected_values` has one record per failing value. Don't conflate them.
- Raw values are all strings. A blank or a marker like `AB` is an _empty-value_ decision, not a conversion failure, once an approver declares it.
