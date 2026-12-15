# SchoolSync. On a machine with only Python 3.11+ and PostgreSQL 16:
#   make setup migrate seed run   starts the service, and   make test   runs all tests.
# Settings come from the environment (see .env.example); a local .env is loaded if present.
# Use another interpreter with:  make setup PYTHON="py -3.12"

.PHONY: setup migrate seed run test lint

PYTHON ?= python
PORT ?= 8000
ifeq ($(OS),Windows_NT)
VENV_BIN := .venv/Scripts
else
VENV_BIN := .venv/bin
endif
PY := $(VENV_BIN)/python

-include .env
export

setup:    ## create a virtual environment and install dependencies
	$(PYTHON) -m venv .venv
	$(PY) -m pip install --upgrade pip
	$(PY) -m pip install -r requirements.txt

migrate:  ## create every table the service needs, on an empty database
	$(PY) -m app.db.migrate

seed:     ## load the raw rows (term 1)
	$(PY) seed/load_seed.py

run:      ## start the API on http://localhost:$(PORT) (make run PORT=8011 if 8000 is taken)
	$(PY) -m uvicorn app.main:app --host 0.0.0.0 --port $(PORT)

lint:
	$(PY) -m ruff check . && $(PY) -m ruff format --check .

# Unit + integration (TEST_DATABASE_URL), then tests/public against a service started just for the run.
test:     ## run unit, database and public tests
	$(PY) -m pytest
	$(PY) scripts/run_public_tests.py
