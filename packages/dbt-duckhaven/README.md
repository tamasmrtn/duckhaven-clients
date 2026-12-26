# dbt-duckhaven

A [dbt](https://www.getdbt.com/) adapter that runs your DuckDB models on **DuckHaven**
compute through the DuckHaven API. Instead of dbt
opening its own in-process DuckDB, every statement is routed through the DuckHaven
session API, which dispatches it to an agent. dbt authenticates as a DuckHaven
service-account personal access token (PAT), and identifies itself to the server via the
connector's User-Agent (`dbt-duckhaven/<version>`), so a `dbt run` is fully governed and
attributable.

It reuses [`dbt-duckdb`](https://github.com/duckdb/dbt-duckdb) wholesale — the DuckDB
dialect, the macros, and the Iceberg-aware materializations — and swaps **only** the
connection layer for the [`duckhaven-sql-connector`](../duckhaven-sql-connector) session
client.

## Install

```bash
pip install dbt-duckhaven
```

## Configure (`profiles.yml`)

```yaml
my_project:
  target: dev
  outputs:
    dev:
      type: duckhaven
      host: https://duckhaven.internal        # DuckHaven API base URL
      workspace: analytics                     # DuckHaven workspace slug
      token: "{{ env_var('DUCKHAVEN_PAT') }}"  # a DuckHaven PAT (dh_pat_…)
      agent: 00000000-0000-0000-0000-000000000000  # optional agent UUID; omit to auto-pick
      catalog: sales                           # required — dbt "database" → Polaris catalog
      schema: analytics                        # dbt "schema"   → Polaris namespace
      threads: 4
```

`host`, `workspace`, `token`, and `catalog` are required; `agent` is optional (omit to let
the API pick a compatible connected agent). `dbt init` scaffolds these prompts for you.

If the DuckHaven deployment runs elastic compute and has scaled to zero, the first
connection of a run now waits while an agent starts — up to five minutes — instead of
failing with `Failed to connect`. Later connections in the same run reuse the warm agent,
so the cost is paid once. A run against a deployment that cannot start compute at all
still fails immediately rather than waiting out that budget.

A DuckHaven server can restrict which agents a profile may target, and a denial fails the
run at connection time with `Failed to connect`. If you named an `agent` and see *"Agent
not found"*, the id may be right but restricted to people who have been granted it —
a restricted agent you hold no grant on is hidden rather than reported as forbidden, so it
reads identically to a deleted one. *"requires the 'use' tier"* means the opposite: the
agent is visible to you but your grant is too low. Omitting `agent` narrows auto-pick to
agents you may use, so it can report no agent available rather than falling back to one
you cannot run on.

## What works

Materializations: **table, seed, incremental, ephemeral**, **view** (on DuckLake catalogs),
and **snapshots** (both the `timestamp` and `check` strategies). Generic and singular tests.

### Rebuilding a table

A `table` model on every run, and an incremental model on `--full-refresh`, is dropped and
then created again under its own name. The usual dbt approach, building a copy and renaming
it into place, does not work here: an Iceberg rename leaves the table at the copy's storage
location, so the next rebuild collides with it. The cost is that **a failed rebuild leaves
no table** until a later run succeeds.

### Descriptions (`persist_docs`)

`persist_docs` stores model and column descriptions in the catalog:

| Relation       | Model description           | Column descriptions   |
|----------------|-----------------------------|-----------------------|
| DuckLake table | comment                     | comments              |
| DuckLake view  | comment                     | skipped, with warning |
| Iceberg table  | `comment` table property    | comments              |

DuckLake 1.0 has no column comments on views. DuckHaven's sessions refuse `COMMENT ON`, so
the adapter sends each model's comments as a separate one-shot query, which appears in the
query history next to the run. On DuckLake you can read them back with `duckdb_tables()` and
`duckdb_columns()` (in a workspace with no scoped catalog), but DuckHaven's table API does
not return them.

### `partitioned_by` and `sorted_by` (DuckLake)

```sql
{{ config(materialized='table', partitioned_by=['region'], sorted_by=['id']) }}
```

Both affect only rows written after they are set, so the adapter creates the table empty,
sets them, then loads it. An incremental model picks up a change to either on its next
`--full-refresh`. Seeds are neither partitioned nor sorted.

`sorted_by` needs a workspace with **no scoped catalog attached**: DuckHaven cannot set a
sort order in one, so the adapter warns and builds the table unsorted. On Iceberg catalogs
both options are ignored with a warning.

### Views (DuckLake)

A view model is built with `create or replace view`, and a model can change between `view`,
`table` and `incremental` from one run to the next.

`dbt docs generate` lists views when the DuckHaven server does; an older server lists tables
only. A view it cannot describe, such as one whose table lost a column, is left out with a
warning.

### Incremental strategies

`append`, `delete+insert`, `merge`, and `microbatch`.

`merge` and `microbatch` require the **agent's DuckDB to be 1.5.3 or newer** — that is when
`duckdb-iceberg` gained `MERGE INTO` for Iceberg tables. The adapter checks the agent's
version and simply won't offer the strategies below that, so you get a clear dbt error
instead of a mid-run failure.

`merge` emits the explicit `MERGE INTO … WHEN MATCHED THEN UPDATE SET … WHEN NOT MATCHED
THEN INSERT …` form that duckdb-iceberg documents, rather than dbt-duckdb's DuckDB-native
`UPDATE BY NAME` / `INSERT BY NAME`. `merge_update_columns`, `merge_exclude_columns`, and
`incremental_predicates` work as usual. dbt-duckdb's DuckDB-only extras — `merge_clauses`,
`merge_returning_columns`, `merge_on_using_columns`, `merge_update_condition`,
`merge_insert_condition`, `merge_update_set_expressions` — **raise a compile-time error**
rather than being silently ignored, because they depend on syntax Iceberg does not support.

Because Iceberg writes are merge-on-read, a `merge` target must leave `write.update.mode` /
`write.delete.mode` at `merge-on-read`; DuckDB fails the statement otherwise.

**Microbatch** batches run **serially**, by design: concurrent batches would each take their
own session (an agent admission slot) and race each other to commit to the same Iceberg
table. Size `batch_size` so one batch finishes inside the server's 600s per-statement
limit. Note that each batch leaves a session-local temp table behind for the life of the
run (dbt-duckdb's incremental materialization only cleans those up on MotherDuck). Because
a thread keeps one session for the whole run (see [Concurrency](#concurrency)), those temp
tables add up across every microbatch model the thread runs, and a session has a fixed
256 MiB budget, so very high batch counts in one run are untested.

### Not supported (yet)

- **`view` materialization on Iceberg catalogs** — DuckDB cannot rename or replace a view
  there, so a view model builds once and fails on every run after. Use `table` instead.
- **Python models** — DuckHaven agents execute SQL only; a Python model fails clearly.
- **Re-running `dbt seed` over an existing seed, on an older server** — dbt's seed reset
  emits `TRUNCATE TABLE`. DuckHaven's statement policy admits it, but only since the
  release that added it; against a server predating that, the statement is rejected and
  you need `dbt seed --full-refresh`, which drops and recreates instead. The adapter does
  not detect which case you are in: the server's `GET /api/version` reports a build version
  and a coarse API-contract number, but `TRUNCATE` admission was an additive change that
  moves neither, and there is no feature registry to check — so the adapter cannot choose
  for you. Note that on Iceberg `TRUNCATE` is not the cheap metadata-only operation the name
  suggests — it writes positional delete files just as the equivalent `DELETE` would.
- **`on-schema-change` for incremental models** — the ALTER-driven flow is untested here.
  (Snapshots *do* handle a new column: that path is covered.)
- **`external` materialization / dbt-duckdb source plugins** — out of scope.

### DuckLake catalogs

A DuckHaven catalog is either Iceberg (Polaris) or [DuckLake](https://ducklake.select). The
notes on this page about Iceberg (merge-on-read, `TRUNCATE`, views) describe Iceberg
catalogs. The adapter reads a catalog's kind from DuckHaven's workspace metadata, which
needs **DuckHaven 0.9.0 or newer**; against an older server every catalog is treated as
Iceberg. The adapter's functional and end-to-end suites pass against both kinds.

### Model constraints

Polaris/Iceberg does not enforce relational constraints. In model contracts, `not_null` is
enforced (rejected on write), while `primary_key`, `foreign_key`, and `unique` are
**documentation-only** (not enforced), and `check` constraints are not supported. The
adapter advertises this to dbt so contracts don't promise enforcement the backend can't
provide.

> **Server requirement.** The adapter needs a DuckHaven build whose SQL session/statement
> API is enabled and whose statement policy admits `DESCRIBE` (used for column metadata).

## Concurrency

Opening a DuckHaven session is the most expensive thing a small model does, so a run opens
as few as it can. Each dbt thread opens one session the first time it needs one and keeps
it for every node it runs after that. dbt's main thread holds one more, for the work it
does between nodes, such as creating schemas. So `threads: N` holds at most **N + 1**
sessions, whatever the node count, and closes all of them when the invocation ends. Each
session holds one agent admission slot for the whole run. There is no deadlock, but keep
`threads ≤` the agent's admission capacity to avoid queueing/starvation. `threads: 2–4` is
a good default.

A long run can outlast a session: the server closes sessions that sit idle too long or
reach their maximum lifetime, and an agent restart ends its sessions. When a statement
finds its session gone, the adapter opens a new one and sends the statement again, once.
This is safe because the server refuses a statement for a closed session before running
any of it. Anything that lived only in the old session is lost, such as a temp table an
earlier statement of the same model created, so a model caught mid-way like that fails
and runs cleanly on the next invocation.

Reusing a session also means session-local state outlives the node that created it: a
`SET` in a hook, or a temp table a failed model left behind, is still there for the next
node that thread runs.

Cancelling a run (Ctrl-C, or a failure with `--fail-fast`) cancels the in-flight statement
on each session, so the agent's admission slots are freed promptly instead of running the
abandoned queries to completion.

## License

Apache-2.0.
