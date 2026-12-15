# SchoolSync: starter repository

This is the starting point for the SchoolSync take-home assignment. Read the assignment brief (the PDF that came with this) first. This README covers what's in the repository and how to load the data.

To start: put this folder in a new Git repository and commit it unchanged to `main`. Do your work on a branch and open a pull request into `main` (see "What to submit" in the brief).

Replace this README with your own when you submit: a new teammate should be able to set up and run your service from it.

## What's here

```
schoolsync-assignment/
├── README.md            this file
├── .env.example         DATABASE_URL, TEST_DATABASE_URL and BASE_URL
├── Makefile             empty targets: setup, migrate, seed, run, test
├── openapi.yaml         the API you must build (paths and shapes are fixed)
├── seed/
│   ├── green_valley.sql.gz       term 1 raw rows for Green Valley Schools
│   ├── sunrise.sql.gz            term 1 raw rows for Sunrise Academy
│   ├── term_2/green_valley.sql.gz  new rows that arrive in term 2
│   ├── load_seed.py              creates raw_records and loads the files
│   └── tenants.json              API key for each school group
├── suggestions/
│   ├── term_1/          one AI suggestion per table, some wrong on purpose
│   └── term_2/          next term's suggestions, after the schools change their files
└── tests/public/        22 tests you can run against your running service
```

## You need

- Python 3.11 or later
- PostgreSQL 16, running locally, with an empty database for the service and another for your tests
- No Docker

## Load the data

```bash
python -m venv .venv && source .venv/bin/activate
pip install "psycopg[binary]>=3.1"
export DATABASE_URL=postgresql://schoolsync:schoolsync@localhost:5432/schoolsync
python seed/load_seed.py
```

This creates `raw_records` (the table described in the brief) and loads about 3,71,000 rows. Running it again replaces the same files rather than duplicating them. Don't change `raw_records` or the loader; your service reads `raw_records` and creates its own tables.

| School group | Table | Rows (term 1) | Source files |
| --- | --- | ---: | --- |
| green_valley | students | 2,001 | gv_students_2026.xlsx |
| green_valley | classes | 40 | gv_classes.csv |
| green_valley | attendance | 2,50,000 | gv_attendance_term1.csv |
| green_valley | exam_marks | 20,000 | gv_marks_term1.xlsx |
| sunrise | students | 720 | Sunrise Student List.xlsx |
| sunrise | classes | 14 | sunrise_classes.csv |
| sunrise | attendance | 90,000 | Sunrise Attendance Jun-Nov.csv |
| sunrise | exam_marks | 8,640 | Sunrise Results.xlsx |

Every value in `row_data` is a string, exactly as the school sent it. Look at the data before you trust any suggestion:

```sql
SELECT source_row, row_data FROM raw_records
WHERE tenant_id = 'green_valley' AND dataset = 'exam_marks' ORDER BY source_row LIMIT 5;
```

### Term 2

Later in the year, Green Valley sends more files: Term 2 exam marks (some with half marks, such as `78.5`) and a list of new admissions with a new `House` column. Load them when you're ready to work on term 2:

```bash
python seed/load_seed.py --term 2
```

The new rows join the same tables (`exam_marks` and `students`). Then try the suggestions in `suggestions/term_2/`.

## API keys

`seed/tenants.json` maps each API key to its school group. Send the key in the `X-Api-Key` header:

```bash
curl -s -X POST http://localhost:8000/v1/tenants/green_valley/suggestions \
  -H "X-Api-Key: gv_live_7f3a9c51e2" -H "Content-Type: application/json" \
  -d @suggestions/term_1/green_valley_exam_marks.json
```

## Public tests

The public tests call your running service over HTTP. Some of them add small datasets of their own to `raw_records` (their names start with `zz_`), so point `DATABASE_URL` at the database your service uses.

```bash
pip install -r tests/public/requirements.txt
make run   # in another terminal
BASE_URL=http://localhost:8000 DATABASE_URL=$DATABASE_URL pytest tests/public -v
```

- Tests marked `term1` check exact numbers from the term 1 data. They're skipped once term 2 is loaded.
- Tests marked `term2` run only after `python seed/load_seed.py --term 2`.
- The tests can be run again and again: saving the same design twice returns the same version.

So the full cycle is: load term 1, run the tests, load term 2, run them again. We run the same cycle, with many more tests, when we review your work.

Don't change the public tests. Write your own unit and database tests too; `make test` should run all of them.
