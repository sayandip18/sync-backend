# SchoolSync: fill in every target. On a machine with only Python 3.11+ and PostgreSQL 16,
#   make setup migrate seed run   starts the service, and   make test   runs all your tests.
# Settings come from the environment (see .env.example). Keep these targets; add more if you like.

.PHONY: setup migrate seed run test

setup:    ## create a virtual environment and install dependencies
	@echo "TODO: make setup" && exit 1

migrate:  ## create every table your service needs, on an empty database
	@echo "TODO: make migrate" && exit 1

seed:     ## load the raw rows (hint: python seed/load_seed.py)
	@echo "TODO: make seed" && exit 1

run:      ## start the API on http://localhost:8000
	@echo "TODO: make run" && exit 1

test:     ## run your unit and database tests, then tests/public against the running service
	@echo "TODO: make test" && exit 1
