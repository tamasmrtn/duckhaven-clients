# Changelog

All notable changes to `dbt-duckhaven` are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/), and the project adheres to
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.7.0] - 2026-12-28

### Changed

- Against a DuckHaven server that lists views, `dbt docs generate` includes them. A view it
  cannot describe is left out with a warning. A DuckLake view model is still replaced in one
  statement, so readers never find it missing.
- With `dbt-duckdb` 1.12, a statement's response reads `OK <rows>` instead of `OK`, and
  `run_results.json` records `rows_affected`.
- `--full-refresh` of an incremental model now drops the table and creates it again, as
  `table` models already do, where it used to build a copy and rename it into place. A
  failed rebuild leaves no table until a later run succeeds.
- Requires `duckhaven-sql-connector` 0.10.0 or newer.

### Fixed

- `--full-refresh` of an incremental model failed on a workspace with any scoped catalog
  attached (``[403] `duckdb_indexes()` cannot be called``).
- The second `--full-refresh` of an incremental model on an Iceberg catalog failed with a
  storage location conflict.
- View models on DuckLake failed from the second run on, and a model could not change
  between `view` and `table`. Dropping a DuckLake schema that held views failed too.
- `persist_docs` failed every model with `Statement type Comment is not permitted`. On an
  agent with DuckDB 1.5, Iceberg column descriptions are skipped with a warning.
- `partitioned_by` and `sorted_by` were ignored on DuckLake catalogs, with a warning that
  they apply to DuckLake only.
- Works with `dbt-duckdb` 1.12, which is allowed by this package's version range. With it,
  every profile failed to load (`'DuckHavenCredentials' object has no attribute 'remote'`).
- A column type change under `on_schema_change: sync_all_columns` now works on Iceberg,
  where it failed with `CASCADE is not implemented for Iceberg table DROP COLUMN`. The
  column is still copied rather than altered in place, as `dbt-duckdb` 1.12 would do,
  because an in-place change only allows widenings such as `INTEGER` to `BIGINT`.
- No longer queries `duckdb_databases()` to work out what a catalog supports. DuckHaven
  rejects that query on a workspace with any scoped catalog attached, and `dbt-duckdb`
  has sent it since 1.11.1.

## [0.6.0] - 2026-10-28

### Fixed

- A run now keeps one DuckHaven session per dbt thread instead of opening and deleting
  one for every node. dbt-core closes the connection after each node, which for this
  adapter meant a full session open per model and per test. The README already promised
  one session per thread. `threads: N` now holds at most N + 1 sessions (one more for
  dbt's main thread), and all of them close when the invocation ends. On a local
  DuckHaven with 40 tiny table models plus their tests (80 nodes, `threads: 4`), a
  `dbt build` went from 84 sessions to 5, and from 30.5 s to 8.1 s on an Iceberg catalog
  and from 48.4 s to 10.5 s on a DuckLake catalog. (#101)
- A statement whose session the server has closed (idle timeout, maximum lifetime,
  agent restart) now opens a new session and is sent once more, instead of failing the
  node. This matters more now that sessions live for the whole run.

### Changed

- Documentation only: the README now says that the adapter suite was run against both an Iceberg
  and a DuckLake catalog on a DuckHaven server with the result cache and on-demand catalog
  attach, and passed unchanged. No code changed.

## [0.5.0] - 2026-09-09

### Changed

- Drop support for Python 3.10; the minimum supported version is now 3.11.

## [0.4.1] - 2026-08-06

### Fixed

- `dbt run`/`dbt build` no longer log a spurious `DbtInternalError` ("Tried to commit
  transaction on connection ..., but it does not have one open!") after most models.
  `BaseConnectionManager.commit_if_has_connection` calls `commit()` unconditionally
  whenever a connection exists, but `SQLConnectionManager.commit` raises whenever
  `transaction_open` is False — which DuckDB routinely already is by the time this
  cleanup pass runs, under dbt's threaded execution. dbt-duckdb's own
  `DuckDBAdapter.commit_if_has_connection` only downgrades this to a warning log rather
  than avoiding it. `DuckHavenConnectionManager.commit_if_has_connection` now checks
  `transaction_open` itself before calling `commit()`, the same flag `commit()` checks,
  so the benign case is silent and a commit that fails for a genuinely different reason
  still surfaces through the existing warning path unchanged.

## [0.4.0] - 2026-08-01

### Fixed

- `create schema`, `list schemas`/`check_schema_exists`, and the adapter's relation cache
  (`list_relations_without_caching`) no longer query DuckDB's engine-side enumeration
  (`duckdb_databases()`, `information_schema.schemata`, `information_schema.tables`).
  DuckHaven rejects all of those (403) once *any* catalog in the workspace is attached
  scoped — the denial applies to every session in that workspace, so a `dbt run` against an
  unrelated open catalog could fail too. They now read the workspace catalog API through
  the connector's `schemas()`/`tables()` cursor methods instead (new
  `DuckHavenAdapter.list_schema_names`, alongside the existing `list_relation_names`), the
  same approach `duckhaven__get_columns_in_relation` and `duckhaven__drop_schema` already
  used for column and relation introspection.
- `dbt docs generate` no longer fails on a workspace with a scoped catalog attached. It
  joined `duckdb_tables()`/`duckdb_views()`/`duckdb_columns()`, the same class of
  engine-side enumeration as above. The catalog listing now comes from
  `DuckHavenAdapter.get_catalog_rows`, which composes `list_relation_names` with one
  `DESCRIBE` per relation; DuckHaven reports no comments or owner, so those fields are
  `NULL` in the generated `catalog.json`.

## [0.3.0] - 2026-08-01

### Changed

- Require `duckhaven-sql-connector>=0.4.0`: the cold-start behaviour below is entirely that
  version's doing. Against an older connector a `dbt run` still fails outright on an idle
  elastic deployment, so the floor is what makes the claim true rather than aspirational.
- A `dbt run` against a DuckHaven deployment whose elastic compute has scaled to zero now waits
  for an agent to start rather than failing on the first model with `Failed to connect`. This
  comes from `duckhaven-sql-connector` and needs no profile change; the wait is bounded (five
  minutes by default) and paid once per run, since later threads reuse the warm agent.

### Documentation

- The `agent:` profile option now documents what a per-agent access denial looks like from
  dbt. Both shapes fail the run at connection time as `Failed to connect`: *"Agent not
  found"* can mean the id is correct but restricted to people who have been granted it
  (a restricted agent you hold no grant on is hidden, not reported as forbidden, so it
  reads identically to a deleted one), while *"requires the 'use' tier"* means the agent is
  visible to you but your grant is too low. Omitting `agent:` narrows auto-pick to agents
  you may use rather than falling back to one you cannot run on.

## [0.2.0] - 2026-07-23

### Fixed

- `drop_schema` no longer fails on a workspace with a scoped catalog attached. It listed a
  schema's relations with `information_schema.tables`, which DuckHaven rejects there
  (the engine cannot filter those listings by grant) — and the rejection applies to every
  session in the workspace, including models on an open catalog. The listing now comes from
  the new `adapter.list_relation_names`, which reads DuckHaven's grant-filtered REST browse
  endpoint. dbt drops its test schemas this way, so this affected ordinary runs.

### Changed

- Require `duckhaven-sql-connector>=0.3.0`: the scoped-catalog `drop_schema` fix relies on
  that version's REST-backed `cursor.tables()`. Against an older connector, `tables()` runs
  over `information_schema`, which is exactly what the fix routes around.
- Re-running `dbt seed` over an existing seed now works against a server whose statement
  policy admits `TRUNCATE TABLE`, and is covered by the e2e suite. The README caveat is now
  conditional: on an older server the reset is still rejected and `--full-refresh` is still
  needed. The adapter does not detect which case applies — `GET /api/version` reports a
  build version and a coarse API-contract number, but the `TRUNCATE` allowance was additive
  and moves neither, and there is no feature registry to check.

## [0.1.0] - 2026-07-17

### Added

- Initial `dbt-duckhaven` adapter: registers `type: duckhaven`, subclasses `dbt-duckdb`,
  and routes every statement through the DuckHaven session API via
  `duckhaven-sql-connector`. Materializations: table, seed, incremental, ephemeral, and
  snapshots. Views and Python models are not supported.
- `merge` and `microbatch` incremental strategies, gated on the agent's DuckDB being
  ≥ 1.5.3 — the release where `duckdb-iceberg` gained `MERGE INTO` for Iceberg tables.
  dbt-duckdb's own gate is 1.4.0-dev0, a core-DuckDB gate that would advertise `merge` on
  an agent that then fails mid-run.
- `duckhaven__get_incremental_merge_sql` emits dbt-core's explicit
  `UPDATE SET` / `INSERT … VALUES` MERGE instead of dbt-duckdb's `UPDATE BY NAME` /
  `INSERT BY NAME`, which duckdb-iceberg does not document. dbt-duckdb's DuckDB-only merge
  configs (`merge_clauses`, `merge_returning_columns`, `merge_on_using_columns`,
  `merge_update_condition`, `merge_insert_condition`, `merge_update_set_expressions`) now
  raise a compile-time error rather than being silently dropped.
- Snapshots: `duckhaven__snapshot_merge_sql` uses the documented Iceberg `MERGE INTO`
  instead of dbt-duckdb's joined `UPDATE … FROM`, and snapshot staging goes back to
  dbt-core's session-local temp table (dbt-duckdb makes it a real table for MotherDuck,
  which on DuckHaven would land an unqualified Iceberg table in the session's default
  namespace).
- `duckhaven__drop_relation` drops without `CASCADE` (the Iceberg REST catalog rejects it,
  as it already does for `DROP SCHEMA`); the `table` materialization hits this on rebuild.
- Custom `table` materialization: rebuilds a table by dropping and recreating it in place
  rather than dbt-duckdb's `__dbt_tmp` build-and-`ALTER … RENAME` swap. Iceberg rename keeps
  the old storage location, so the swap left the table at the `__dbt_tmp` path and the next
  run's `CREATE … __dbt_tmp` failed with a Polaris location conflict.
- `dbt run` identifies dbt to the server via the connector User-Agent
  (`dbt-duckhaven/<version>`), for governed attribution.
- Query cancellation: aborting a run (Ctrl-C / `--fail-fast`) cancels each session's
  in-flight statement, freeing the agent's admission slots instead of leaving abandoned
  queries to run to completion. `is_cancelable()` now returns `True`.
- `profile_template.yml` so `dbt init` scaffolds the connection prompts.

### Changed

- `duckhaven-sql-connector` dependency now requires `>=0.1.0`, its first published release,
  instead of an unpinned floor.
- `catalog` is now a required profile field (previously it silently fell back to an
  in-memory sentinel catalog).
- `CONSTRAINT_SUPPORT` reflects Iceberg: only `not_null` is enforced; `primary_key` /
  `foreign_key` / `unique` are not enforced and `check` is unsupported (was all-enforced,
  inherited from dbt-duckdb).
- `MicrobatchConcurrency` capability is no longer advertised as fully supported. Microbatch
  itself is supported; concurrent batches are not, because each would take its own session
  (an agent admission slot) and race the others to commit to the same Iceberg table.

### Fixed

- `get_column_schema_from_query` wraps its `DESCRIBE` in a `select * from (describe (…))`.
  dbt-duckdb issues a bare `DESCRIBE (<sql>)`; DuckDB reports DESCRIBE as a SELECT, so the
  agent materializes it with `COPY (<sql>) TO … (FORMAT PARQUET)` — and `COPY (DESCRIBE …)`
  is a parser error. Snapshots reach this on every run, so `dbt snapshot` failed outright.
