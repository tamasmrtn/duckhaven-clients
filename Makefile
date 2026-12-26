.PHONY: sync lint fmt fmt-check test test-cov test-cli build check-dist clean cli-reference

sync:
	uv sync

lint:
	uv run ruff check .

fmt:
	uv run ruff format .

fmt-check:
	uv run ruff format --check .

test:
	uv run pytest

test-cov:
	uv run pytest --cov=duckhaven_sql_connector --cov-report=term-missing --cov-fail-under=90

test-cli:
	uv run pytest packages/duckhaven-cli/tests/unit \
		--cov=dh --cov-report=term-missing --cov-fail-under=90

# Live tests against a real DuckHaven; needs DUCKHAVEN_TEST_HOST/WORKSPACE/PAT.
test-integration:
	uv run pytest packages/duckhaven-sql-connector/tests/integration -m integration

# dbt-duckhaven conformance (dbt-tests-adapter) + e2e against a live DuckHaven; needs
# DUCKHAVEN_TEST_HOST/WORKSPACE/PAT/CATALOG.
test-dbt-integration:
	uv run pytest packages/dbt-duckhaven/tests/functional packages/dbt-duckhaven/tests/e2e \
		-p dbt.tests.fixtures.project -m integration

# dlt-duckhaven e2e: a real dlt pipeline (append + merge) against a live DuckHaven; needs
# DUCKHAVEN_TEST_HOST/WORKSPACE/PAT/CATALOG.
test-dlt-integration:
	uv run pytest packages/dlt-duckhaven/tests/e2e -m integration

# Refresh the pinned OpenAPI contracts from a running server (or a local
# openapi.json, which the server repo can generate without booting anything):
#   make refresh-contract HOST=https://duckhaven.internal
refresh-contract:
	uv run python packages/duckhaven-sql-connector/scripts/refresh_contract.py $(HOST)
	uv run python packages/duckhaven-cli/scripts/refresh_contract.py $(HOST)

# Regenerate the CLI reference the DuckHaven docs publish, from the command tree. Run it
# from the released tag, so the page matches what users install:
#   make cli-reference OUT=../duckhaven/docs/reference/cli.md
cli-reference:
	uv run python packages/duckhaven-cli/scripts/generate_cli_reference.py $(OUT)

# Build a single member: make build PKG=duckhaven-sql-connector
build:
	uv build --package $(PKG)

# Validate built wheel/sdist metadata before publishing.
check-dist:
	uv run twine check dist/*

clean:
	rm -rf dist build .pytest_cache .ruff_cache .coverage
	find . -name '_version.py' -delete
