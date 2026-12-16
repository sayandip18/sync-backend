# SchoolSync: Schema Registry & Clean-Table Service

## Design Document

|                     |                                                                                                                                        |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| **Source of truth** | Zenalyst take-home brief "SchoolSync: Schema Registry & Clean-Table Service", and `openapi.yaml` (the API contract; it wins on detail) |
| **Stack**           | Python 3.11+, FastAPI, PostgreSQL 16 (no Docker; Redis optional, see ADR)                                                              |
| **Status**          | Draft for implementation                                                                                                               |
| **Rule numbers**    | `R1`–`R18` refer to the numbered rules in section 04 of the brief                                                                      |

> **Reading note.** Sections 1–13 follow the brief and `openapi.yaml`. Where the two differ on detail, `openapi.yaml` wins. Choices that neither settles are marked **[Assumption]** and collected in section 15.

---

## 1. Purpose

Schools send data in their own shapes. An AI model suggests what each column means and what type it should be. Some suggestions are quietly wrong, and wrong ones corrupt data (for example `000123` becomes `123`, an "ID" that repeats double-counts students, `"AB"` in a numeric column becomes `0`).

This service is the **safety layer**. It:

1. Checks every AI suggestion against the real raw rows.
2. Saves approved designs as immutable, numbered versions.
3. Builds typed clean tables from raw rows using a saved version, losing no rows.
4. Checks whether two clean tables can be joined without double-counting.

The service does **not** call an AI model. Suggestions are given as input (the brief's FAQ is explicit on this).

## 2. Goals and non-goals

### Goals

- Catch every wrong suggestion with **deterministic checks that report numbers**, not just pass/fail.
- Never approve and build a wrong suggestion without a flag ("silent wrong data" scores zero).
- Immutable versions; reproducible builds; `rows received = rows loaded + rows rejected`, always.
- Strict isolation between school groups (tenants).
- Treat all table and column names from client files as hostile.
- Build Green Valley `attendance` (~250,000 rows) in **under 60 seconds**.

### Non-goals

- Producing AI suggestions, or any school or finance domain logic.
- Docker, containers, or external queues. The service must run with PostgreSQL alone. An optional Redis (limits shared across processes, cached profiles and joins) is allowed because nothing depends on it for correctness; see the ADR.
- Modifying `openapi.yaml`, `tests/public/`, or `seed/`. These must not be modified. If the API looks wrong, put it in a note (the openapi note in the PR description) instead. Only an explicit order from the human owner overrides this; any such change is then recorded in `docs/OPENAPI_NOTE.md`.
- Dashboards or reports. This service only makes data safe for them.

## 3. Context: the pipeline

```
 school file ──► raw_records ──► AI suggestion ──► CHECK ──► VERSION ──► BUILD ──► clean table
                 (given)         (given, JSON)     (build)   (build)     (build)   (typed, reports read this)
                                                      │
                                                      └──► JOIN CHECK (any two clean tables)
```

| Step                     | Owner     | Notes                                                                               |
| ------------------------ | --------- | ----------------------------------------------------------------------------------- |
| 1. Rows arrive           | Given     | Stored exactly as received in `raw_records`, `row_data` JSONB, every value a string |
| 2. AI suggests a design  | Given     | Files in `suggestions/term_1/` and `term_2/`                                        |
| 3. Check the suggestion  | **Build** | Result: `approved`, `needs_review` or `rejected`, with numbers                      |
| 4. Save as a version     | **Build** | Version 1, 2, 3 per table; never edited                                             |
| 5. Build the clean table | **Build** | Every raw row is loaded or rejected with a reason                                   |
| + Join check             | **Build** | Decided from the data, never from column names                                      |

### Given inputs

- `raw_records(id, tenant_id, dataset, source_file, source_row, row_data, received_at)`, created and loaded by `seed/load_seed.py`. The script runs `CREATE TABLE IF NOT EXISTS raw_records` and `CREATE INDEX IF NOT EXISTS raw_records_tenant_dataset_idx ON raw_records (tenant_id, dataset, source_file, source_row)`, then `ANALYZE`. Re-seeding is safe: it deletes each tenant, dataset and file's rows before reloading. The `seed/*.sql.gz` files hold only `COPY` data, no DDL.
- Two tenants: **Green Valley Schools** (`students`, `classes`, `attendance` ~250k rows, `exam_marks`) and **Sunrise Academy** (same four tables, different column names and formats, `attendance` ~90k rows).
- `seed/tenants.json` holds one API key per tenant.
- A suggestion is a dataset and list of columns (and an optional `tenant_id`, which must match the path tenant), each column with `source_name`, `meaning`, `type`, `format` (required for `date`), `can_be_empty`, `part_of_id`, `empty_values` and `confidence`. `confidence` is kept on the column and stored, but never used in a decision.
- `meaning` comes from a fixed list in `openapi.yaml`. Allowed `type` values: `text`, `integer`, `decimal`, `date`, `boolean`. A dataset exists for a tenant when it has at least one `raw_records` row.

### Seed data findings

Read from the decompressed `seed/green_valley.sql.gz` and `seed/sunrise.sql.gz`. The values below are facts to build fixtures and tests from.

| Tenant       | Dataset    | Rows    | Source columns (exact `row_data` keys)                                   |
| ------------ | ---------- | ------- | ------------------------------------------------------------------------ |
| green_valley | attendance | 250,000 | `Roll_No`, `Date`, `Status`                                              |
| green_valley | exam_marks | 20,000  | `Roll_No`, `Subject`, `Exam`, `Marks`, `Max_Marks`                       |
| green_valley | students   | 2,001   | `Roll_No`, `Name`, `Class`, `Section`, `Date_of_Birth`, `Admission_Date` |
| green_valley | classes    | 40      | `Class`, `Section`, `Class_Teacher`, `Room`                              |
| sunrise      | attendance | 90,000  | `Admission No`, `Att_Date`, `Present?`                                   |
| sunrise      | exam_marks | 8,640   | `Admission No`, `Subject`, `Exam`, `Exam_Date`, `Score`, `Remarks`       |
| sunrise      | students   | 720     | `Admission No`, `Student Name`, `Std`, `Div`, `DOB`                      |
| sunrise      | classes    | 14      | `Std`, `Class Teacher`, `Strength`                                       |

Each dataset comes from one source file (for example `gv_attendance_term1.csv`, `Sunrise Results.xlsx`). Sunrise column names contain spaces and a `?`, which is why names are only ever data (section 9.1).

Traps in the data that the checks and tests must handle:

- **`AB` marks.** Green Valley `Marks` has 160 `AB` values in 20,000 rows (0.80%), over the 0.1% limit. Typed as integer it needs review; with `empty_values: ["AB"]` it passes.
- **Leading zeros.** Every Green Valley `Roll_No` is a six-digit zero-padded text value (`000001`). Typed as a number it must be flagged; typed as text it passes.
- **Composite ID.** In `exam_marks`, `Roll_No` alone repeats (2,000 students, up to 10 rows each). `Roll_No + Subject + Exam` has no repeats.
- **Duplicate student.** Green Valley `students` has 2,001 rows but 2,000 distinct `Roll_No` values. `000417` (Anika Patel) appears twice, in Class 3 sections A and C. With `Roll_No` as the ID, `id_unique` reports 1 failed row. A build rejects the later row as `duplicate_id`, so the clean table has a unique ID.
- **Mixed date formats.** Green Valley `attendance.Date` has 249,875 `DD/MM/YYYY` values and 125 `YYYY-MM-DD` values. With format `DD/MM/YYYY`, `type_cast` fails 125 of 250,000 (0.05%), which is **under** the 0.1% limit, so it passes. A build then rejects those 125 rows as `cannot_convert`, and they must appear in `/rejected`. The check result shows the numbers, so nothing is silent.
- **Date ambiguity.** Sunrise `Exam_Date` is `DD/MM/YYYY`-shaped and all 8,640 values have day and month both ≤ 12, so `date_ambiguous` fails and the column needs review. Sunrise `Att_Date`, Green Valley `Date`, `Date_of_Birth` and `DOB` all contain days above 12, so they are not ambiguous. Green Valley `Admission_Date` has a second part of at most 6 and a first part up to 21, so it is not ambiguous either.
- **Empty values.** Sunrise `Score` has 95 empty strings (1.1%) and `Remarks` has 4,943. These are empty by the contract, not conversion failures. `Score` as integer passes only with `can_be_empty: true`.
- **No repeated attendance keys.** No `(Roll_No, Date)` or `(Admission No, Att_Date)` pair repeats, so a composite ID on those passes.
- **Boolean forms.** Sunrise `Present?` is `Y`/`N`. Green Valley `Status` is `P`/`A`/`L`, so a boolean type would not fit; it should be text.

Join expectations, since checks run on the clean tables:

- `attendance` → `students` on `student_id` is many-to-one, and it is safe (when `match_rate` is at least 0.95) only if the clean students table has a unique `student_id`. That depends on the approved ID. With `Roll_No` alone as the ID, the later `000417` row is rejected as `duplicate_id` and the join is safe. With `Roll_No` + `Section` as the ID (what the public test fixtures approve), both `000417` rows load, `student_id` repeats, attendance rows for `000417` match two student rows, and the join is `unsafe` (`double_counts: true`). The data decides, never the table names (R15, R16).
- `students` → `exam_marks` on `student_id` double-counts (one student matches many marks rows), so it is `unsafe`. `exam_marks` → `students` is the safe direction.
- `students.class` → `classes.class` double-counts, since a class has several sections, so it is `unsafe`.

## 4. Features and expected outcomes

Each feature maps to a rule in the brief.

### F1. Suggestion checking (`POST /suggestions`)

Synchronous: returns **201** with a `SuggestionResult` (`suggestion_id`, `dataset`, `decision`, `version`, `change_type`, `checks`). `decision` is `approved` / `needs_review` / `rejected`, with **every check and its numbers**. An approved suggestion is saved as a new version immediately. `version` is the saved version when approved, otherwise null. `change_type` is compared with the latest version, and is null when nothing changed (for example an identical design).

| Check            | Rule | Expected behaviour                                                                                                                                                                                                                                                                                                |
| ---------------- | ---- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Type conversion  | R1   | Pass if ≤ **0.1%** (1 in 1,000) of **non-empty** values fail to convert. Otherwise `needs_review`. Always record the failing values and their rows.                                                                                                                                                               |
| Leading-zero IDs | R2   | If a column with leading-zero values (such as `000123`) is typed as a number, the suggestion can **never** be auto-approved. The `leading_zeros` check counts non-empty values with a leading zero followed by a digit (`000123`, `07.5`; not `0` or `0.5`). A person may still accept the flag on approval (F2). |
| Dates            | R3   | The column's `format` must pass the same 0.1% rule (`type_cast`). `date_ambiguous` applies only to the formats `DD/MM/YYYY`, `MM/DD/YYYY`, `DD-MM-YYYY` and `MM-DD-YYYY` (never `YYYY-MM-DD` or `DD-Mon-YYYY`). It flags the column when it has checked values and **every** one is also a valid date with day and month swapped, so nothing in the data shows which order is right.                                                              |
| Empty values     | R4   | A column marked `can_be_empty: false` must have zero empties.                                                                                                                                                                                                                                                     |
| ID uniqueness    | R5   | Columns with `part_of_id: true` must be unique **together** and never empty.                                                                                                                                                                                                                                      |
| Numbers reported | R6   | Report counts failed or repeated and which rows, not just a boolean.                                                                                                                                                                                                                                              |

Worked example from the brief (`exam_marks`, Green Valley):

- `Marks` as integer: 0.8% are `"AB"`, over the limit, so the column needs review.
- `Roll_No` alone as ID repeats (many subjects per student), so it fails. `Roll_No + Subject + Exam` is the valid ID.
- `Roll_No` as text keeps its leading zeros, so it passes.

**Partial failure** (FAQ): if a suggestion is mostly right but one column fails, **do not reject it**. Send it to `needs_review` and make the failing column clear so a person can fix just that column.

### F2. Human approval (`POST /suggestions/{id}/approve`)

A person approves a `needs_review` suggestion. Column overrides are merged into the suggestion by `source_name`, and only the fields given change: `meaning`, `type`, `format`, `can_be_empty`, `part_of_id` (which columns form the **ID**) and `empty_values` (which **values mean empty**, for example `"AB"`). `approved_by` is recorded.

The suggestion is **re-checked** with the changes. The data checks (`column_exists`, `type_cast`, `not_empty`, `id_unique`, `id_not_empty`, `id_present`) must now pass, otherwise the answer is **409** with the new result and nothing is saved. The judgement checks (`leading_zeros`, `date_ambiguous`) and changes that need a person are accepted by the approval. Then the design is saved as a version, or the identical latest version is returned.

### F3. Versioning

| Capability                                                                                                                                                                  | Rule |
| --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---- |
| Numbered 1, 2, 3 per table; immutable                                                                                                                                       | R7   |
| Saving the same design twice creates no new version                                                                                                                         | R8   |
| Each version records its change from the previous: `first_version`, `column_added`, `type_widened`, `column_renamed`, `column_removed`, `other`                             | R9   |
| Removing a column whose `can_be_empty` was false, changing the set of ID columns, or an `other` change always needs a person (renaming an ID column keeps the ID unchanged) | R10  |

Endpoints: `GET /datasets/{dataset}/versions` (list; a dataset that has raw rows but no versions gives 200 with an empty list **[Assumption]**, a dataset with no raw rows gives 404) and `GET /datasets/{dataset}/versions/{n}` (full version: `dataset`, `version`, `change_type`, `columns`, `created_at`). The list is oldest first, each item `{version, change_type, created_at}`.

### F4. Clean-table builds

- `POST /datasets/{dataset}/builds` (body: `version`, required) returns **202** with a job ID; `GET /jobs/{id}` shows progress and row counts.
- **R11**: every raw row is counted. `rows_received = rows_loaded + rows_rejected`.
- **R12**: building the same version twice creates no duplicate rows.
- **R13**: clean tables for different versions exist side by side. Version 1 is still readable after version 2 is built.
- **R14**: Green Valley `attendance` (~250k rows) builds in **< 60 s** (full marks; < 120 s gets half).
- A half-built table is **never visible**: build to the side, then swap in.
- `GET /datasets/{dataset}/rows`: clean rows from a version, paged, ordered by `source_file` then `source_row`. Each row has `source_file`, `source_row` and one field per column named by its `meaning`, with typed values and nulls for empties. Without `version` it reads the active version, otherwise the highest completed build. 409 `not_built` if there is no completed build.
- `GET /datasets/{dataset}/rejected` (`version` required): every value that could not be loaded, with `source_file`, `source_row`, `column`, `value` and `reason` (`cannot_convert`, `empty_not_allowed`, `duplicate_id`), ordered by `source_file`, `source_row`, `column`.

### F5. Join safety (`POST /joins/check`)

Input: two sides, each `{dataset, column, version?}`, where `column` is named by `meaning`. Output: `left_rows`, `right_rows`, `left_unique`, `right_unique`, `match_rate`, `kind`, `double_counts` and `decision` (`safe` or `unsafe`).

- **R15**: decide from the data, never from column names.
- **R16**: a join that would count rows twice (the "one" side has repeats, such as a student listed twice) can **never** be marked safe. `decision` is `safe` only when `double_counts` is false **and** `match_rate` is at least 0.95.

### F6. Tenant isolation and errors

- **R17**: one tenant can never see another's data. If it asks, the answer is **404**, never the data and never a 403.
- **R18**: errors use `application/problem+json` with a message a person can act on. No stack traces in responses.

### F7. Bonus (+20): zero-downtime version switching

See section 13.

## 5. Architecture

### 5.1 Layers

```
┌──────────────────────────────────────────────────────────────┐
│ API layer (FastAPI)                                          │
│  routers · request/response models · auth dependency         │
│  request-ID middleware · problem+json error handlers         │
├──────────────────────────────────────────────────────────────┤
│ Service layer (use-cases, own the transactions)              │
│  SuggestionService · VersionService · BuildService           │
│  JoinService · JobRunner (in-process worker)                 │
├───────────────────────────────┬──────────────────────────────┤
│ Domain layer (PURE functions) │ Data layer                   │
│  conversion · dates · ids     │  repositories · SQL builders │
│  decision · version diff      │  identifier quoting          │
│  join classification          │  pool · migrations           │
│  identifier validation        │                              │
└───────────────────────────────┴──────────────────────────────┘
                             PostgreSQL 16
```

**Rule:** the domain layer imports nothing from FastAPI or the database. This makes "unit tests for every rule, without a database" straightforward.

### 5.2 Suggested repository layout

```
app/
  main.py                 app factory, middleware, routers
  config.py               env-based settings (pydantic-settings)
  api/
    routers/              suggestions, versions, builds, jobs, rows, rejected, joins
    deps.py               tenant resolution (single enforcement point)
    errors.py             problem+json handlers
    middleware.py         request ID, JSON access log
  domain/                 PURE, no I/O
    conversion.py         per-type conversion rules + 0.1% threshold
    dates.py              format parsing, day-first vs month-first ambiguity
    ids.py                leading-zero detection, uniqueness evaluation
    checks.py             check results and decision logic
    diff.py               version diff, widening rules
    joins.py              join kind and double-count classification
    identifiers.py        name validation and safe physical naming
  services/               suggestion, version, build, join, job_runner
  db/
    pool.py  migrate.py  repositories/  sql/ (SQL builders using psycopg.sql.Identifier)
migrations/               ordered SQL files (001_init.sql, 002_...), applied by db/migrate.py; runs on an empty DB
tests/
  unit/  integration/  public/ (given, unmodified)
docs/ADR.md   Makefile   .env.example   (README.md is given and stays unchanged)
```

### 5.3 Key design principle: one definition of "convertible"

Checking (F1) and building (F4) must agree on what "converts" means, or a suggestion could pass the check yet reject rows at build time (or the reverse).

- Conversion semantics per type are defined **once** and used by both the profiler and the builder. They are expressed as SQL expressions (regex guard plus cast) generated from a single type specification.
- The rules are fixed by `openapi.yaml`. Values are trimmed first. `integer`: optional sign then digits (`-12`, `0078`). `decimal`: optional sign, digits, optional fraction (`78.5`, `.5`, `100`). `boolean`: case-insensitive `y/yes/true/t/1` and `n/no/false/f/0`. `date`: must match the column's `format` exactly and be a real calendar date. `text` always converts. A value is **empty** if missing, whitespace only, or (after trimming) equal to one of the column's `empty_values`.
- A **pure-Python reference implementation** of the same rules is used in unit tests.
- **Parity tests** run a corpus of tricky values (`000123`, `AB`, `78.5`, `1,000`, whitespace, `31/04/2025`, and so on) through both and assert the same answer.

## 6. Data model

All service tables are created by migrations. `raw_records` is owned by the seed script, which creates the table and its index. A migration never creates, alters or indexes it, and nothing has a foreign key to it (see section 12). Service tables live in schema `registry`; clean tables live in schema `clean`.

### 6.1 Entity overview

```
registry.datasets 1───* registry.dataset_versions 1───* registry.clean_tables ───* clean.ct_<id>
        │                         ▲                            │
        │                         │                            ├───* registry.rejected_values
registry.suggestions ─────────────┘ (source)                   │
                                                  registry.build_jobs (per build run)
```

### 6.2 Tables

**`registry.datasets`**: one row per (tenant, dataset); also the lock target for version numbering.

| Column                 | Notes                                                                               |
| ---------------------- | ----------------------------------------------------------------------------------- |
| `tenant_id`, `dataset` | PK together                                                                         |
| `latest_version`       | integer, incremented inside the version-save transaction                            |
| `active_version`       | nullable; used by the bonus. `previous_active_version` (nullable) supports rollback |

**`registry.suggestions`**: every submitted suggestion and its outcome.

| Column                                   | Notes                                            |
| ---------------------------------------- | ------------------------------------------------ |
| `id` (uuid)                              | returned by `POST /suggestions`                  |
| `tenant_id`, `dataset`                   | scoped by tenant                                 |
| `payload` JSONB                          | the suggestion as received                       |
| `decision`                               | `approved` / `needs_review` / `rejected`         |
| `checks` JSONB                           | every check with its numbers and failing samples |
| `status`                                 | e.g. `open`, `approved`, `superseded`            |
| `resulting_version`                      | nullable FK to a version                         |
| `overrides` JSONB                        | what the person changed on approval              |
| `created_at`, `decided_at`, `decided_by` | audit                                            |

**`registry.dataset_versions`**: immutable.

| Column                            | Notes                                                                                                                 |
| --------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `tenant_id`, `dataset`, `version` | PK; `version` is 1, 2, 3 per table                                                                                    |
| `design` JSONB                    | final columns: `source_name`, `meaning`, `type`, `can_be_empty`, `part_of_id`, per-column `empty_values`, date format |
| `design_hash`                     | hash of the canonical form of `design`, used to detect "same design saved twice" (R8)                                 |
| `changes` JSONB                   | `change_type` (one value from the list in R9, see 8.3) plus the affected columns                                      |
| `source_suggestion_id`            | where it came from                                                                                                    |
| `created_at`                      |                                                                                                                       |

Immutability (R7) is enforced in the database with a trigger that rejects `UPDATE` and `DELETE`, not only by application convention.

**`registry.clean_tables`**: catalog of physical clean tables. Enables side-by-side versions (R13) and safe swap.

| Column                                          | Notes                                         |
| ----------------------------------------------- | --------------------------------------------- |
| `id`                                            | serial; the physical table is `clean.ct_<id>` |
| `tenant_id`, `dataset`, `version`               | unique together                               |
| `status`                                        | `building` / `ready` / `failed`               |
| `column_map` JSONB                              | logical column → physical column              |
| `rows_received`, `rows_loaded`, `rows_rejected` | last successful build                         |
| `built_at`                                      |                                               |

**`registry.build_jobs`**: the receipt for a background build.

| Column                                          | Notes                                         |
| ----------------------------------------------- | --------------------------------------------- |
| `id` (uuid)                                     | returned with the 202                         |
| `tenant_id`, `dataset`, `version`               |                                               |
| `status`                                        | `queued` → `running` → `succeeded` / `failed` |
| `rows_received`, `rows_loaded`, `rows_rejected` | filled in at the end of the build             |
| `error`                                         | readable message on failure                   |
| `created_at`, `started_at`, `finished_at`       | timing; supports the speed target             |

**`registry.rejected_values`**: one row per value that failed.

| Column                                       | Notes                                                                                         |
| -------------------------------------------- | --------------------------------------------------------------------------------------------- |
| `id`                                         |                                                                                               |
| `clean_table_id` (FK)                        | rejected values belong to a specific version build                                            |
| `tenant_id`, `dataset`, `version`            | denormalised for filtering                                                                    |
| `raw_record_id`, `source_row`, `source_file` | exactly which row; `raw_record_id` is a plain bigint with **no foreign key** to `raw_records` |
| `column_name`, `value`, `reason`             | `column_name` is null for `duplicate_id`; `reason` from a fixed set (see 8.5)                 |

### 6.3 Clean tables (`clean.ct_<id>`)

- One physical table **per (tenant, dataset, version)**. This is required because the column set and types can differ between versions, and versions must coexist (R13).
- Created from the version's design with real types (`text`, `bigint`, `numeric`, `date`, `boolean`).
- Always carries `raw_record_id`, `source_file` and `source_row` for traceability and for the `source_file`, `source_row` ordering that `/rows` uses.
- Primary or unique key on the ID columns, added **after** the bulk load.
- **Physical names are generated, never taken from client data.** The table name uses the numeric catalog id. Column names are generated positionally (`c1`, `c2`, …) and mapped to logical names via `column_map`. The API returns logical names. This makes names like `marks; DROP TABLE raw_records` inert by construction.

### 6.4 Indexes

| Index                                                                                                                                          | Why                                          |
| ---------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------- |
| `raw_records (tenant_id, dataset, source_file, source_row)`, created by the seed script (`raw_records_tenant_dataset_idx`), not by a migration | every check and build filters on it          |
| `dataset_versions (tenant_id, dataset, design_hash)`                                                                                           | same-design detection                        |
| `rejected_values (clean_table_id, source_file, source_row, column_name)`                                                                       | keyset pagination on `/rejected`             |
| `build_jobs (tenant_id, id)`, partial index on `status IN ('queued','running')`                                                                | job lookup and worker polling                |
| Clean table: PK on ID columns, unique `(source_file, source_row)`                                                                              | uniqueness plus keyset pagination on `/rows` |

## 7. API surface

All paths are under `/v1/tenants/{tenant}` and require `X-Api-Key`. Paths and shapes are **fixed by `openapi.yaml`**, which changes only when the human owner orders it (then the change is recorded in `docs/OPENAPI_NOTE.md`).

| Method and path                                                               | Purpose                                                                | Success                                                                     |
| ----------------------------------------------------------------------------- | ---------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| `POST /suggestions` | Check synchronously; auto-save a version if approved | **201** with `SuggestionResult` (404 no raw rows, 422 invalid) |
| `GET /suggestions/{id}` | Suggestion and its latest check result | 200 |
| `POST /suggestions/{id}/approve`                                              | Human approval with overrides; re-check; save                          | 200 with the result                                                         |
| `GET /datasets/{dataset}/versions`                                            | List versions                                                          | list                                                                        |
| `GET /datasets/{dataset}/versions/{n}` | One version in full (`VersionDetail`) | version |
| `POST /datasets/{dataset}/builds`                                             | Start build                                                            | **202** + job ID                                                            |
| `GET /jobs/{id}`                                                              | Job progress and counts                                                | job                                                                         |
| `GET /datasets/{dataset}/rows`                                                | Clean rows, paged                                                      | page                                                                        |
| `GET /datasets/{dataset}/rejected`                                            | Failed values with reasons                                             | page                                                                        |
| `POST /joins/check`                                                           | Join safety                                                            | verdict                                                                     |
| _(bonus)_ `POST /datasets/{dataset}/versions/{n}/activate` and `.../rollback` | Zero-downtime switching, synchronous (`{dataset, active_version}`) | 200 (409 when refused, on both endpoints) |

## 8. Core flows

### 8.1 Check a suggestion

```
POST /suggestions
 ├─ resolve tenant (dependency) ─► 404 if path tenant ≠ key's tenant
 ├─ validate payload (422): required fields and types, `dataset` matches `^[a-z][a-z0-9_]{0,62}$`, `columns` has at least one item, `source_name` is 1–200 characters, `confidence` is 0–1, known `meaning` and `type`, valid date `format`, no duplicate `source_name` or `meaning`, `tenant_id` matches the path. A `source_name` is data, never rejected for its characters
 ├─ 404 if the tenant has no raw rows for the dataset (this includes `raw_records` not existing yet, before seeding: a problem+json 404, never a 500)
 ├─ PROFILE (SQL, set-based, one pass per dataset)
 │     per column: total, empty, non-empty, convertible, failed, failing samples (value + source_row)
 │     per date column: values that also parse with day and month swapped
 │     leading-zero count for text-like values typed numeric
 │     ID group: duplicate groups and counts, empty parts
 ├─ EVALUATE (pure functions): profile + suggestion ─► list of CheckResult
 ├─ DIFF against latest version (pure) ─► changes; apply R10 forcing review
 ├─ DECIDE (pure): approved | needs_review | rejected
 ├─ persist suggestion + checks
 ├─ if approved: save version (8.3), same transaction
 └─ respond 201 with `SuggestionResult` (`version` null unless approved; `change_type` null when nothing changed)
```

Each `CheckResult` has the shape fixed by `openapi.yaml`: `check`, `column` (null for table checks), `passed`, `checked`, `failed`, `failure_rate` (`failed / checked`) and `sample_rows` (up to 10 failing `{source_file, source_row}`, lowest first). Checks are `column_exists` (every column, checked = 1), `type_cast` (type not text), `leading_zeros` (integer or decimal), `date_ambiguous` (date with a day/month format), `not_empty` (`can_be_empty` false) as column checks in suggestion column order, then `id_present`, `id_not_empty`, `id_unique` (table checks; the last two only when an ID column exists). `type_cast` passes at `failure_rate <= 0.001`. `id_unique` counts rows whose full ID repeats an earlier row in `source_file`, `source_row` order and leaves out rows with an empty ID value. The failing values themselves are also kept in the stored `checks` JSON.

### 8.2 Decision logic (pure function)

| Decision       | When                                                                                                                                                                                                                                                                                                                                                                                   |
| -------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `approved`     | Every check passes, no ambiguity flags, and the version diff does not force review                                                                                                                                                                                                                                                                                                     |
| `needs_review` | Any check other than `column_exists` fails: `type_cast` over threshold, `leading_zeros`, `date_ambiguous`, `not_empty`, `id_present`, `id_not_empty`, `id_unique`; or the change from the latest version needs a person (R10). The failing column(s) are identified explicitly                                                                                                         |
| `rejected`     | A suggested column (`source_name`) appears in none of the dataset's raw rows (`column_exists` fails). This is checked first. Malformed suggestions (unknown `meaning` or `type`, missing or invalid date `format`, duplicate `source_name` or `meaning`, mismatched `tenant_id`) are **422**, a tenant with no raw rows for the dataset is **404**, and neither is saved as a decision |

Safety invariant, covered by tests: **an automatic `approved` ⇒ every check passed and nothing was flagged.** A suggestion with a failed data check is never saved. The only way to save past a judgement flag (`leading_zeros`, `date_ambiguous`) or a change that needs a person is an explicit human approval (8.4), which is recorded in `overrides` and `decided_by`. Model `confidence` is kept on the column and stored, but never overrides or skips a check.

### 8.3 Save a version (one transaction)

1. Lock the `registry.datasets` row for (tenant, dataset), creating it if needed.
2. Compute `design_hash`; if it equals the **latest** version's hash, return the existing version (R8). This is compared to the latest version only, so reverting to an older design makes a new version.
3. Compute the diff (pure) against the latest version.
4. Insert version `latest_version + 1`, update `latest_version`, and mark the suggestion as approved with a link to the version.
5. Commit. Any failure rolls back everything, so there are no gaps and no half-saved versions.

**Change type** (pure `diff.py`; columns matched by `source_name`; compared with the latest version): `first_version`; `column_added` (only new columns); `column_removed` (only removals); `column_renamed` (exactly one removed and one added, same meaning and type); `type_widened` (same columns, and the only change is integer → decimal); `other` (anything else, including any other change to a column's fields). A change needs a person (`needs_review`) when it is `other`, when it removes a column whose `can_be_empty` was false, or when the set of ID columns changes. `confidence` is ignored by the diff and by `design_hash` (see section 15).

### 8.4 Approve with overrides

1. Load the suggestion (scoped by tenant, otherwise 404). Only `needs_review` is approvable. An already `approved` suggestion returns 409; a `rejected` one also returns 409 **[Assumption]**.
2. Merge overrides into the design by `source_name`; only the fields given change (`meaning`, `type`, `format`, `can_be_empty`, `part_of_id`, `empty_values`). An override naming a column not in the suggestion is a 422 **[Assumption]**. Record `approved_by` as `decided_by`.
3. **Re-run profile, evaluate, diff and decide** with overrides applied (empty markers are excluded from the conversion denominator and numerator).
4. If every data check passes, save the version (8.3). Remaining judgement flags and person-needed changes are accepted by this approval, and the suggestion becomes `approved`.
5. If any data check still fails, return **409** problem+json with the new `SuggestionResult` in `result`, and save nothing. A person can only accept judgement flags, never a failing data check, and the acceptance is explicit and recorded, so "silent wrong data" stays impossible.

### 8.5 Build a clean table

```
POST /datasets/{dataset}/builds  (body: `version`, required)
 ├─ verify tenant/dataset/version exist (404 otherwise)
 ├─ insert build_jobs row (queued) ─► return 202 + job id
 │     (if a build of this version is already queued, return that job's id instead of adding another)

JobRunner (in-process worker thread; picks jobs with FOR UPDATE SKIP LOCKED, fairly across tenants,
           at most BUILD_MAX_PER_TENANT running per tenant; see ADR point 4)
 ├─ take advisory lock on (tenant, dataset, version)  ─► serialises same-version builds
 ├─ mark running; count rows_received
 ├─ create side table clean.ct_<id>_b<job> with typed columns (no indexes yet)
 ├─ ONE set-based pass:
 │     stage typed values + per-column ok flags from raw_records.row_data
 │     INSERT ... SELECT   good rows   ─► side table
 │     INSERT ... SELECT   failed values ─► rejected staging
 ├─ add PK/unique + indexes, ANALYZE
 ├─ SWAP (single transaction):
 │     replace clean.ct_<id> with the side table
 │     replace rejected_values for this clean_table_id
 │     update catalog counts, mark job succeeded, write counts
 ├─ assert rows_received = rows_loaded + rows_rejected (else fail the job)
 └─ on any error: drop side table, mark job failed with a readable message
```

Row accounting:

- A raw row is **rejected** if any of its values fails conversion (`cannot_convert`), or a column that can't be empty or an ID column is empty (`empty_not_allowed`). Every such value is recorded.
- Among the rows left, a row whose ID repeats an earlier row's ID is rejected as `duplicate_id`, recorded once with `column` null. The row with the lowest `source_file`, `source_row` keeps the ID.
- A version whose columns appear in no raw row still builds: a missing value is simply empty.
- `rejected_values` has **one record per failing value** (a row can contribute several), while `rows_rejected` counts **distinct rows**. Both are documented in the API description.
- Reasons are a fixed set: `cannot_convert`, `empty_not_allowed`, `duplicate_id`.

Idempotency (R12): a rebuild produces a fresh side table and swaps it in, so repeats replace rather than append. Concurrent same-version builds are serialised by the advisory lock. While a build runs, readers of that version see the previous complete build, or 409 `not_built` if there is none.

Crash recovery: on startup, jobs left `running` are marked `failed` (or re-queued), and orphaned side tables are dropped.

### 8.6 Read clean rows and rejected values

- `GET .../rows?version=&limit=&cursor=` (limit default 100, max 1000): ordered by `source_file`, `source_row` with **keyset pagination** on that pair. It never uses OFFSET on large tables. Physical columns are mapped back to the column's `meaning`, with typed JSON values (integers and decimals as numbers, booleans as booleans, dates as `YYYY-MM-DD`, empties as null). Without `version`, read the active version if there is one, otherwise the highest version with a completed build. If the version has no completed build, return 409 `not_built`.
- `GET .../rejected?version=&limit=&cursor=` (`version` required): keyset pagination ordered by `source_file`, `source_row`, `column`. Each item has `source_file`, `source_row`, `column` (the source column name, null for `duplicate_id`), `value` and `reason`. 409 `not_built` if the version has no completed build.

### 8.7 Join check

Input: two sides, each `{dataset, column, version?}`, where `column` is named by `meaning`. A missing version uses the same default as `GET rows` (the active version if any, otherwise the highest completed build). 422 if a column is not in that version or the two columns have different types; 409 if a side has no completed build.

Computed by SQL aggregates, interpreted by a pure function:

- `left_rows`, `right_rows`, `left_unique`, `right_unique` (no non-empty value repeats on that side)
- `match_rate`: share of left rows (with a non-empty value) that find at least one right row. Empty values never match. With no non-empty left values the rate is 0 **[Assumption]**
- `kind`: `one_to_one`, `many_to_one`, `one_to_many` or `many_to_many`, from the two uniqueness flags (left unique and right unique is `one_to_one`; left repeats and right unique is `many_to_one`; left unique and right repeats is `one_to_many`; both repeat is `many_to_many`)
- `double_counts`: true when some left row matches more than one right row
- `decision`: `safe` only when `double_counts` is false **and** `match_rate` is at least 0.95; otherwise `unsafe`. **Never `safe` when `double_counts` is true** (R16)

Comparison is on the data and is type-aware. Text IDs compare as text, so `000123` ≠ `123`. No column-name heuristics (R15).

## 9. Safety and cross-cutting design

### 9.1 Identifiers from client data

| Control               | Detail                                                                                                                                                                      |
| --------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Validate              | `identifiers.py` checks only what the contract defines: the `dataset` pattern and `source_name` length (1–200). Other characters in a `source_name` are valid data (`Present?`, `Admission No`) and are never a 422 |
| Generate, don't reuse | Physical table and column names are **generated** (`ct_<id>`, `c1…cN`); client names are only ever data (in `column_map` and as JSONB lookup keys passed as parameters)     |
| Quote                 | Any identifier that must appear in SQL goes through `psycopg.sql.Identifier`                                                                                                |
| Parameterise          | All values (including JSONB keys such as `row_data ->> %s`) are bound parameters, never string-formatted                                                                    |
| Test                  | Hostile suggestion with a column named `marks; DROP TABLE raw_records` (and quote, backslash, unicode, very long and empty names) must do no harm and must not break builds |

### 9.2 Tenant isolation (one enforcement point)

- A single FastAPI dependency resolves `X-Api-Key` → tenant (from `tenants.json`, loaded at startup via env-configured path; keys compared in constant time).
- The dependency compares that tenant with `{tenant}` in the path. **A mismatch returns 404**, the same as a tenant or resource that does not exist, so existence is never confirmed (R17).
- Every repository method takes a `TenantContext` produced only by that dependency. Queries cannot be written without a tenant filter.
- Missing or unknown key → 401 problem+json (set by `openapi.yaml`).
- Cross-tenant IDs (a suggestion ID, a job ID, a version) from another tenant return 404.

### 9.3 Errors (R18)

- `application/problem+json` with `type` (ends with a short code such as `not_built` or `invalid_suggestion`), `title`, `status`, `detail` (actionable) and `request_id`. A 409 from approval also carries the new `SuggestionResult` in `result`.
- Handlers for validation errors, domain errors, 404, 409 and unexpected exceptions.
- Unexpected exceptions return a generic 500 with the request ID, with **no stack trace**. The trace goes to logs only.

### 9.4 Logging

- JSON logs, one line per event, always including `request_id` and `tenant`.
- Request-ID middleware accepts or generates `X-Request-ID`, stores it in a context variable, and echoes it in the response header.
- Job logs carry `job_id`, status transitions and durations.

### 9.5 Configuration

- Env vars only: `DATABASE_URL`, `TEST_DATABASE_URL`, tenants file path, log level, pool size, worker settings. `.env.example` is committed; no secrets in the repo.

## 10. Performance design (R14)

| Technique        | Detail                                                                                                 |
| ---------------- | ------------------------------------------------------------------------------------------------------ |
| Set-based SQL    | A single staged `INSERT ... SELECT` over `raw_records` for the (tenant, dataset). No row-by-row Python |
| Index            | `raw_records (tenant_id, dataset, source_file, source_row)`, from the seed script                      |
| Defer indexes    | Create the PK and secondary indexes after the bulk load                                                |
| Cheap conversion | Regex-guarded casts inside SQL; avoid per-row function-call overhead where possible                    |
| Stats            | `ANALYZE` the new table before swap                                                                    |
| Measure          | Integration benchmark on the full Green Valley seed, recorded in the ADR (README stays unchanged) |
| Target           | Attendance (~250k rows) **< 60 s**; **< 120 s** earns half the speed points                            |

## 11. Testing strategy

| Layer                                                     | What                                                                                                                                                                                                                                                                                                                                                                                                     |
| --------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Unit (no DB)**                                          | Every rule, including failing cases: conversion at exactly 0.1%, just over and just under; empty markers; leading zeros; date ambiguity (every checked value ambiguous versus only some); ID uniqueness and empties; decision logic and the `approved ⇒ all pass` invariant; every `change_type` including `other`; R10 triggers; join classification; identifier validation                             |
| **Parity**                                                | SQL conversion vs Python reference over a tricky-value corpus                                                                                                                                                                                                                                                                                                                                            |
| **Integration (real PostgreSQL via `TEST_DATABASE_URL`)** | Check → save → build end to end per table; saving the same design twice; build twice (no duplicates); v1 still readable after v2 is built; `rows_received = loaded + rejected`; rejected endpoint contents; pagination; join checks including double-counting; swap atomicity                                                                                                                            |
| **Security**                                              | Hostile column and dataset names; cross-tenant access to every endpoint returns 404; no stack traces in errors                                                                                                                                                                                                                                                                                           |
| **Public**                                                | `tests/public/` (~20 given tests) pass unmodified, unless the owner orders a change                                                                                                                                                                                                                                                                                                                      |
| **Performance**                                           | Full-size Green Valley attendance build timing                                                                                                                                                                                                                                                                                                                                                           |
| **Fixtures**                                              | Small `raw_records` fixtures in the test DB built from the cases in the seed data findings (`AB` marks, `000417` duplicate, 125 ISO dates, ambiguous `Exam_Date`, hostile names). `schoolsync_test` is a separate database, so a fixture creates `raw_records` with the same DDL as `seed/load_seed.py` (table and index) after the migrations run. The full seed is used only for the performance check |

`make test` runs everything.

## 12. Setup and operations

| Target         | Behaviour                                                            |
| -------------- | -------------------------------------------------------------------- |
| `make setup`   | Create venv, install dependencies                                    |
| `make migrate` | Run the ordered SQL migrations on an empty database (see Migrations) |
| `make seed`    | Run `seed/load_seed.py` (creates and fills `raw_records`)            |
| `make run`     | Start the service with Python (e.g. uvicorn)                         |
| `make test`    | Unit, integration and public tests                                   |

Must work on a machine with **only Python 3.11+ and PostgreSQL 16**. The sequence `make setup migrate seed run` starts everything. `migrate` runs before `seed`, and that is safe because no migration touches `raw_records` (see below).

### Migrations

**Approach: ordered SQL files plus a small runner.** Alembic and ORM `create_all()` were considered and rejected (see the ADR): most of our DDL is SQL-specific (two schemas, an immutability trigger, partial indexes), and the project should need only Python and PostgreSQL.

- **Files:** `migrations/001_init.sql`, `002_...sql`, applied in filename order. An applied file is never edited; a change is a new numbered file.
- **Runner (`db/migrate.py`):** records each applied filename in `registry.schema_migrations`, skips files already recorded, and runs each file in one transaction, so a failure leaves nothing half-applied. It takes a Postgres advisory lock so two concurrent `make migrate` runs cannot collide. Re-running is a no-op.
- **First file:** creates the `registry` and `clean` schemas, then every fixed service table in 6.2, their indexes, and the immutability trigger on `dataset_versions`.
- **Not migrations:** `raw_records` and its index (owned by the seed script), and the per-version `clean.ct_<id>` tables (created by the build job at runtime from the version's design, with generated names).
- **Before seeding:** the service must start and answer even when `raw_records` does not exist yet, returning problem+json 404 for a dataset with no rows. It checks with `to_regclass('raw_records')` or catches the undefined-table error, never leaking a 500 or a stack trace.
- **Tests:** the test database runs the same migrations, then the fixture creates `raw_records`.

## 13. Bonus design: switching versions without downtime (+20)

- **Stable read place**: one view per (tenant, dataset), for example `clean.cv_<dataset_id>`, always pointing at the active version's table. Dashboards and the default `/rows` read through it.
- **`POST .../versions/{n}/activate`**
  1. Synchronous: **200** `{dataset, active_version}` if `n` is already active (no-op). Otherwise build version `n` if it has no completed build, into its own table, through the normal build code and wait for it. Readers keep seeing the old version meanwhile. **404** if the version does not exist.
  2. **Guards** before switching: no row loaded by the currently active version is rejected by the new one, and, over rows loaded by both, the **sum of every integer or decimal column present in both (same `meaning`) is equal**. Failure answers **409** (problem type ending `activation_refused`) and leaves the active version untouched.
  3. **Atomic switch** in one transaction: redefine the view to the new table and update `active_version`. Postgres DDL is transactional, so readers see old or new, never a mix.
- **Caveat**: `CREATE OR REPLACE VIEW` cannot change a column's type (`Marks` integer → decimal). Use `DROP VIEW` + `CREATE VIEW` in the same transaction (a brief lock, readers wait rather than fail), or cast the view's columns to a common type.
- **`POST .../versions/{n}/rollback`**: switches readers back from the active version `n` to the one active before it, with the same atomic mechanism, and answers 200 `{dataset, active_version}` (409 if `n` is not active or there is no earlier one **[Assumption]**). The previous table is retained for this reason.
- **Test**: a steady stream of reads during activation and rollback; none may fail and every answer must come entirely from one version.

## 14. Deliverables (acceptance checklist)

- [ ] Git repo with work on a branch and a **pull request into `main`**
- [ ] PR description: what it does, how to test it, what you'd do next, what you're unsure about, assumptions made
- [ ] Commits that tell the story
- [ ] `README.md` left unchanged (it is given); the ADR carries the benchmark and run notes, and section 12 lists the commands
- [ ] **ADR** (one page or less): main design choices, what was decided against, how it copes with **50 school groups and 10× bigger files**, and the production choice for queue/cache
- [ ] Short note on anything in `openapi.yaml` to change, and why (read, not scored)
- [ ] Migrations for every table; `make migrate` works on an empty DB
- [ ] `make setup migrate seed run test` all work with only Python and PostgreSQL
- [ ] Unit tests for every rule plus integration tests; public tests pass
- [ ] Reply to the email with the repo link within **72 hours**

### How it is scored

| Area               | Points | This design's answer                                                                     |
| ------------------ | ------ | ---------------------------------------------------------------------------------------- |
| Hidden tests (~80) | 45     | Sections 4, 8, 11                                                                        |
| Speed              | 10     | Section 10                                                                               |
| Code review        | 35     | Sections 5, 6, 9; layers, transactions, safe names, tenant isolation, tests, logs, setup |
| PR and docs        | 10     | Section 14                                                                               |
| Bonus              | +20    | Section 13                                                                               |

**Caps and zeros to avoid**

- A name that can break the database, or any cross-tenant read, **caps the code review at half**. See 9.1 and 9.2.
- A wrong suggestion approved and built without a flag **zeros that test group**. See the invariant in 8.2.

## 15. Assumptions and open questions

`openapi.yaml` and the seed script and data have been read, and they settle most of the earlier questions. Anything still unsettled proceeds on the assumption below and is recorded in the PR description.

### 15.1 Settled (by `openapi.yaml` and the seed files)

| Topic                 | Resolution                                                                                                                                                                                               |
| --------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Meaning of `rejected` | A suggested column appears in no raw row. Malformed input is 422, no raw rows for the dataset is 404, a missing ID is the `id_present` data check.                                                       |
| Date format field     | `format` on each column, one of six listed formats; a date column without one is 422. `date_ambiguous` fails only when every checked value is also valid day/month swapped.                              |
| Approve with failures | Data checks must pass (else 409 with `result`). `leading_zeros`, `date_ambiguous` and person-needed changes are accepted by the approval. Already `approved` is 409.                                     |
| Type widening         | Only integer → decimal is `type_widened`. Every other type change is `other` and needs review.                                                                                                           |
| Rename detection      | Match by `source_name`; exactly one removed and one added with the same meaning and type.                                                                                                                |
| Duplicate IDs         | Lowest `source_file`, `source_row` keeps the ID; later rows are rejected as `duplicate_id` with `column` null.                                                                                           |
| Same design           | Identical to the latest version creates no new version and returns the existing number.                                                                                                                  |
| Defaults              | A build requires `version`. Join and `GET rows` without a version use the active version, otherwise the highest completed build.                                                                         |
| Auth failures         | Missing or unknown key is 401.                                                                                                                                                                           |
| Bonus totals          | Generic: the sum of every integer or decimal column present in both versions (same meaning) must match over rows loaded by both, and no row loaded by the active version may be rejected by the new one. |
| Migrate-before-seed   | `load_seed.py` creates `raw_records` and its index itself, so migrations never touch it. No foreign key points at it, the service tolerates it being missing, and the test fixture creates it.           |
| Migration tool        | Ordered SQL files and a small runner (`db/migrate.py`) with a `registry.schema_migrations` table, one transaction per file and an advisory lock. See section 12.                                         |

### 15.2 Still open

1. **`confidence`.** Decision: keep the field on every column, store it, and return it in version detail, but never use it in a decision. **[Assumption]** It is excluded from `design_hash` and from the diff, so a change in confidence alone creates no new version and is not an `other` change. The contract calls "any other change to a column's fields" `other`, so revisit this if a hidden test expects otherwise.
2. **Approve edge cases.** Approving a `rejected` suggestion is assumed to be 409, and an override naming an unknown `source_name` is assumed to be 422.
3. **Empty version list.** `GET versions` for a dataset with raw rows but no saved version is assumed to be 200 with `versions: []`; no raw rows is 404.
4. **Rollback edge cases.** Rolling back a version that is not active, or one with no earlier active version, is assumed to be 409.
5. **Empty left side in a join.** With no non-empty left values, `match_rate` is 0 and the decision is `unsafe`.

## 16. Suggested sequencing (from the brief)

| When     | Focus                                                                                                | Done when                                                    |
| -------- | ---------------------------------------------------------------------------------------------------- | ------------------------------------------------------------ |
| Day 1    | Read API and seed data; design storage; migrations; checking rules as pure functions with unit tests | Every wrong suggestion you can find is caught by a unit test |
| Day 2    | Suggestion, version and build endpoints; version diff; full-size attendance                          | Public tests pass; attendance builds in < 60 s               |
| Day 3 AM | Join checks, tenant isolation, errors, logging, hostile-name tests                                   | Another tenant's key sees nothing; hostile names do no harm  |
| Day 3 PM | ADR, PR description; then the bonus if time allows                                           | Everything in section 14 is ready                            |

**Guiding principle:** get **one table fully through** check → save → build, with tests, before widening. A well-tested slice beats a complete service held together with shortcuts.
