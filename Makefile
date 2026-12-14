UV ?= uv
test_dsn ?= postgresql://vlooper:vlooper@127.0.0.1:5433/vlooper_test

.PHONY: lint type test ci db-up db-down up down

lint:
	$(UV) run ruff check .
	$(UV) run ruff format --check .

type:
	$(UV) run mypy src tests

test:
	VLOOPER_TEST_DB_DSN="$${VLOOPER_TEST_DB_DSN:-$(test_dsn)}" $(UV) run pytest

ci: lint type test

db-up:
	docker compose -f deploy/compose.yml up -d --wait postgres
	@docker compose -f deploy/compose.yml exec -T postgres psql -U vlooper -d postgres -tAc \
		"SELECT 1 FROM pg_database WHERE datname = 'vlooper_test'" | grep -q 1 || \
		docker compose -f deploy/compose.yml exec -T postgres psql -U vlooper -d postgres -c \
		"CREATE DATABASE vlooper_test OWNER vlooper"

db-down:
	docker compose -f deploy/compose.yml down

up:
	docker compose -f deploy/compose.yml up -d --build

down:
	docker compose -f deploy/compose.yml down
