"""End-to-end: a real dbt project seed → run → test against a live DuckHaven.

Beyond the conformance suites, this proves the whole loop on a hand-written project and
verifies rows actually land in the Iceberg tables and that an incremental re-run appends
rather than duplicates.
"""

import os

import httpx
import pytest
from dbt.tests.util import get_connection, run_dbt

from duckhaven_sql_connector import connect

_SEED = """id,name
1,alice
2,bob
"""

# A table (not a view): DuckDB's Iceberg REST catalog does not implement CREATE VIEW.
_TABLE = """
{{ config(materialized='table') }}
select * from {{ ref('people') }}
"""

_INCREMENTAL = """
{{ config(materialized='incremental') }}
select * from {{ ref('people') }}
{% if is_incremental() %}
where id > (select max(id) from {{ this }})
{% endif %}
"""

_SCHEMA_YML = """
version: 2
models:
  - name: people_tbl
    columns:
      - name: id
        data_tests: [not_null, unique]
"""

# The `merge` strategy: the second run must update alice in place, not append a duplicate.
_MERGE = """
{{ config(materialized='incremental', incremental_strategy='merge', unique_key='id') }}
{% if is_incremental() %}
select 1 as id, 'alice-updated' as name
{% else %}
select * from {{ ref('people') }}
{% endif %}
"""

_SNAPSHOT = """
{% snapshot people_snap %}
{{ config(target_schema=schema, unique_key='id', strategy='check', check_cols=['name']) }}
select * from {{ ref('people_tbl') }}
{% endsnapshot %}
"""


class TestDuckHavenEndToEnd:
    @pytest.fixture(scope="class")
    def seeds(self):
        return {"people.csv": _SEED}

    @pytest.fixture(scope="class")
    def models(self):
        return {
            "people_tbl.sql": _TABLE,
            "people_incr.sql": _INCREMENTAL,
            "people_merge.sql": _MERGE,
            "schema.yml": _SCHEMA_YML,
        }

    @pytest.fixture(scope="class")
    def snapshots(self):
        return {"people_snap.sql": _SNAPSHOT}

    def test_seed_reruns_over_an_existing_seed(self, project):
        """`dbt seed` twice over the same seed, without `--full-refresh`.

        dbt's seed reset emits `TRUNCATE TABLE`, which the statement policy used to
        reject, making this the documented "use --full-refresh" caveat. The policy now
        admits it, so the plain re-run must work. Runs first so it owns a fresh seed,
        before the shared-project tests below build on it.
        """
        assert len(run_dbt(["seed"])) == 1
        assert len(run_dbt(["seed"])) == 1
        count = project.run_sql("select count(*) from {schema}.people", fetch="one")
        assert count[0] == 2

    def test_seed_run_test(self, project):
        assert len(run_dbt(["seed"])) == 1
        assert len(run_dbt(["run"])) == 3
        run_dbt(["test"])

        tbl_count = project.run_sql("select count(*) from {schema}.people_tbl", fetch="one")
        assert tbl_count[0] == 2

        # A second run rebuilds the `table` model, which exercises the rename path:
        # dbt renames the existing relation to a backup (ALTER ... RENAME TO), renames the
        # freshly built temp relation into place, then drops the backup. This is the
        # end-to-end verification that ALTER ... RENAME TO and drop_relation (without
        # CASCADE) both work on the Iceberg REST catalog. It also re-runs the incremental,
        # which must not duplicate rows.
        run_dbt(["run"])

        # people_tbl survived the rename/drop cycle with its rows intact.
        tbl_count = project.run_sql("select count(*) from {schema}.people_tbl", fetch="one")
        assert tbl_count[0] == 2

        incr_count = project.run_sql("select count(*) from {schema}.people_incr", fetch="one")
        assert incr_count[0] == 2

        # The merge model's second run updates id=1 in place rather than appending it.
        merge_rows = project.run_sql(
            "select id, name from {schema}.people_merge order by id", fetch="all"
        )
        assert merge_rows == [(1, "alice-updated"), (2, "bob")]

        # No stale backup/temp relations left behind. This also catches the snapshot staging
        # table regressing from a session-local temp table to a real Iceberg one.
        #
        # information_schema.tables is 403'd outright on a workspace with any scoped
        # catalog attached, same as the engine-side enumeration the adapter itself avoids
        # (see DuckHavenAdapter.list_relation_names) -- so this reads the same grant-filtered
        # REST listing the adapter uses, rather than querying the engine directly.
        with get_connection(project.adapter):
            relations = project.adapter.list_relation_names(project.database, project.test_schema)
        leftovers = [
            r["table_name"]
            for r in relations
            if r["table_name"].endswith("__dbt_backup") or "__dbt_tmp" in r["table_name"]
        ]
        assert leftovers == []

    def test_incremental_full_refresh_rebuilds(self, project):
        """`dbt run --full-refresh` over an *existing* incremental model.

        dbt-duckdb's incremental materialization rebuilds via a rename swap (rename target to
        backup, rename the intermediate into place). On an Iceberg REST catalog a rename moves
        the catalog entry but not the storage location — the same failure the `table`
        materialization is overridden to avoid. Nothing exercised this path before, so it is
        unproven rather than known-broken; this pins whichever way it actually behaves.

        Relies on test_seed_run_test having built the project — the tests in this class share
        one schema and run in definition order.
        """
        run_dbt(["run", "--select", "people_incr", "--full-refresh"])

        count = project.run_sql("select count(*) from {schema}.people_incr", fetch="one")
        assert count[0] == 2

    def test_snapshot_captures_changes(self, project):
        # Builds on the project from test_seed_run_test (shared class schema, definition
        # order).
        assert len(run_dbt(["snapshot"])) == 1
        current = project.run_sql(
            "select count(*) from {schema}.people_snap where dbt_valid_to is null", fetch="one"
        )
        assert current[0] == 2

        # Change a tracked column at the source, then re-snapshot: the old row must be closed
        # out (dbt_valid_to set) and a new current row inserted. This is what proves dbt-core's
        # MERGE-based snapshot_merge_sql actually runs against Iceberg.
        project.run_sql("update {schema}.people_tbl set name = 'alice2' where id = 1")
        run_dbt(["snapshot"])

        current = project.run_sql(
            "select count(*) from {schema}.people_snap where dbt_valid_to is null", fetch="one"
        )
        assert current[0] == 2
        closed = project.run_sql(
            "select count(*) from {schema}.people_snap where dbt_valid_to is not null", fetch="one"
        )
        assert closed[0] == 1


# The second run changes `amount` from INTEGER to VARCHAR. Neither Iceberg nor DuckLake can
# alter that in place, so the adapter has to copy the column.
_RETYPE = """
{{ config(materialized='incremental', on_schema_change='sync_all_columns') }}
{% if is_incremental() %}
select 2 as id, 'twenty' as amount
{% else %}
select 1 as id, 10 as amount
{% endif %}
"""


class TestColumnTypeChange:
    @pytest.fixture(scope="class")
    def models(self):
        return {"retyped.sql": _RETYPE}

    def test_sync_all_columns_changes_a_column_type(self, project):
        run_dbt(["run"])
        run_dbt(["run"])

        rows = project.run_sql("select id, amount from {schema}.retyped order by id", fetch="all")
        assert rows == [(1, "10"), (2, "twenty")]


_REFRESHED = """
{{ config(materialized='incremental') }}
select 1 as id
"""


def _on_scoped_catalog(target):
    workspace = os.environ.get("DUCKHAVEN_TEST_SCOPED_WORKSPACE")
    catalog = os.environ.get("DUCKHAVEN_TEST_SCOPED_CATALOG")
    if not (workspace and catalog):
        pytest.skip("set DUCKHAVEN_TEST_SCOPED_WORKSPACE/CATALOG to run this")
    return {**target, "workspace": workspace, "catalog": catalog}


class TestRepeatedFullRefresh:
    """The second rebuild is the one that collided with the first on Iceberg."""

    @pytest.fixture(scope="class")
    def models(self):
        return {"refreshed.sql": _REFRESHED}

    def test_full_refresh_twice_over_an_existing_model(self, project):
        run_dbt(["run"])
        run_dbt(["run", "--full-refresh"])
        run_dbt(["run", "--full-refresh"])

        assert project.run_sql("select count(*) from {schema}.refreshed", fetch="one")[0] == 1


class TestRepeatedFullRefreshOnAScopedCatalog(TestRepeatedFullRefresh):
    """A full refresh listed indexes with duckdb_indexes(), which a scoped catalog refuses."""

    @pytest.fixture(scope="class")
    def dbt_profile_target(self, dbt_profile_target):
        return _on_scoped_catalog(dbt_profile_target)


_DOCUMENTED = """
{{ config(materialized='table', partitioned_by='grp', sorted_by='id',
          persist_docs={'relation': true, 'columns': true}) }}
select * from (values (3, 'a'), (1, 'a'), (2, 'a')) as t(id, grp)
"""

_DOCUMENTED_YML = """
version: 2
models:
  - name: documented
    description: "the table's description"
    columns:
      - name: id
        description: "the id's description"
"""


def _is_ducklake(project, target) -> bool:
    # Asked of the server, not the adapter, so a test cannot skip because detection broke.
    with connect(
        host=target["host"], workspace=target["workspace"], token=target["token"], mode="auto"
    ) as connection:
        catalogs = connection.metadata(schema=project.test_schema)
    return any(c["name"] == project.database and c["kind"] == "ducklake" for c in catalogs)


class TestDocsAndLayout:
    @pytest.fixture(scope="class")
    def models(self):
        return {"documented.sql": _DOCUMENTED, "schema.yml": _DOCUMENTED_YML}

    def test_persist_docs_writes_the_comments(self, project, dbt_profile_target):
        run_dbt(["run"])

        if _is_ducklake(project, dbt_profile_target):
            table = project.run_sql(
                "select comment from duckdb_tables() "
                "where schema_name = '{schema}' and table_name = 'documented'",
                fetch="one",
            )
            column = project.run_sql(
                "select comment from duckdb_columns() where schema_name = '{schema}' "
                "and table_name = 'documented' and column_name = 'id'",
                fetch="one",
            )
            assert (table[0], column[0]) == ("the table's description", "the id's description")
        else:
            # DuckDB's own listings are unreliable for Iceberg; DuckHaven's are not.
            detail = httpx.get(
                f"{dbt_profile_target['host']}/api/workspaces/{dbt_profile_target['workspace']}"
                f"/catalogs/{project.database}/schemas/{project.test_schema}/tables/documented",
                headers={"Authorization": f"Bearer {dbt_profile_target['token']}"},
                timeout=60,
            ).json()
            columns = {c["name"]: c.get("description") for c in detail["columns"]}
            assert detail["properties"]["comment"] == "the table's description"
            # The agent's DuckDB writes Iceberg column comments from 2.0.
            if project.run_sql("select version()", fetch="one")[0] >= "v2":
                assert columns["id"] == "the id's description"

    def test_sorted_by_orders_the_rows_on_ducklake(self, project, dbt_profile_target):
        if not _is_ducklake(project, dbt_profile_target):
            pytest.skip("sorted_by applies to DuckLake catalogs only")
        run_dbt(["run"])

        rows = project.run_sql("select id from {schema}.documented", fetch="all")
        assert [row[0] for row in rows] == [1, 2, 3]


class TestSortOrderOnAScopedCatalog:
    @pytest.fixture(scope="class")
    def dbt_profile_target(self, dbt_profile_target):
        return _on_scoped_catalog(dbt_profile_target)

    @pytest.fixture(scope="class")
    def models(self):
        return {"documented.sql": _DOCUMENTED, "schema.yml": _DOCUMENTED_YML}

    def test_sorted_by_orders_the_rows(self, project, dbt_profile_target):
        if not _is_ducklake(project, dbt_profile_target):
            pytest.skip("sorted_by applies to DuckLake catalogs only")
        run_dbt(["run"])

        rows = project.run_sql("select id from {schema}.documented", fetch="all")
        assert [row[0] for row in rows] == [1, 2, 3]


_SWITCHING = """
{{ config(materialized=var('as', 'view'), persist_docs={'relation': true, 'columns': true}) }}
select {{ var('value', 1) }} as id
"""


class TestDuckLakeViews:
    @pytest.fixture(scope="class")
    def models(self):
        return {"switching.sql": _SWITCHING}

    def test_views_rebuild_and_switch_with_tables(self, project, dbt_profile_target):
        if not _is_ducklake(project, dbt_profile_target):
            pytest.skip("Iceberg catalogs do not support dbt views")

        for materialized, value in [
            ("view", 1),
            ("view", 2),
            ("table", 3),
            ("view", 4),
            ("incremental", 5),
        ]:
            run_dbt(["run", "--vars", f"{{as: {materialized}, value: {value}}}"])
            row = project.run_sql("select id from {schema}.switching", fetch="one")
            assert row[0] == value, materialized

        # An older server lists no views, so dropping the schema has to reach them anyway.
        run_dbt(["run", "--vars", "{as: view}", "--full-refresh"])
