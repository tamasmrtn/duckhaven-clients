"""The ``duckhaven`` adapter.

Subclasses dbt-duckdb's adapter and swaps only the connection manager. The DuckDB
dialect, Relation/Column classes, and (via macro dispatch) the materializations and
macros are all inherited.
"""

from __future__ import annotations

from collections.abc import Sequence

from dbt_common.contracts.constraints import ConstraintType
from dbt_common.exceptions import DbtRuntimeError
from packaging.version import Version

from dbt.adapters.base.impl import ConstraintSupport, available
from dbt.adapters.capability import (
    Capability,
    CapabilityDict,
    CapabilitySupport,
    Support,
)
from dbt.adapters.duckdb.column import DuckDBColumn
from dbt.adapters.duckdb.connections import DuckDBConnectionManager
from dbt.adapters.duckdb.impl import DuckDBAdapter
from dbt.adapters.events.logging import AdapterLogger
from duckhaven_sql_connector import Error, ProgrammingError

from .connections import DuckHavenConnectionManager

# `merge` and `microbatch` write to Iceberg through duckdb-iceberg, which only gained
# MERGE INTO in 1.5.3 (UPDATE/DELETE landed in 1.4.2). dbt-duckdb's own gate is 1.4.0-dev0,
# which is a *core DuckDB* MERGE gate, not an Iceberg one — inheriting it would advertise
# `merge` on an agent that then dies with a raw binder error mid-run, after the temp table
# was already built. Gate on the version that can actually serve the statement.
DUCKHAVEN_MERGE_MIN_VERSION = "1.5.3"

# duckdb-iceberg takes `COMMENT ON COLUMN` from DuckDB 2.0; before that it fails the statement.
DUCKHAVEN_ICEBERG_COLUMN_COMMENT_MIN_VERSION = "2.0.0"

logger = AdapterLogger("DuckHaven")


class DuckHavenAdapter(DuckDBAdapter):
    ConnectionManager = DuckHavenConnectionManager

    # dbt-duckdb inherits all-ENFORCED, which assumes a local DuckDB. Polaris/Iceberg
    # enforces no relational constraints except NOT NULL on write, so advertise the truth
    # (model contracts must not promise enforcement the backend does not provide).
    CONSTRAINT_SUPPORT = {
        ConstraintType.check: ConstraintSupport.NOT_SUPPORTED,
        ConstraintType.not_null: ConstraintSupport.ENFORCED,
        ConstraintType.unique: ConstraintSupport.NOT_ENFORCED,
        ConstraintType.primary_key: ConstraintSupport.NOT_ENFORCED,
        ConstraintType.foreign_key: ConstraintSupport.NOT_ENFORCED,
    }

    # dbt-duckdb advertises MicrobatchConcurrency=Full, which assumes a local DuckDB file.
    # Here each concurrent batch would take its own DuckHaven session (an agent admission
    # slot), and those sessions would race to commit to the same Iceberg table — Iceberg's
    # optimistic concurrency turns that into commit conflicts. Batches run serially.
    _capabilities = CapabilityDict(
        {
            Capability.MicrobatchConcurrency: CapabilitySupport(support=Support.NotImplemented),
        }
    )

    # ``{catalog: kind}``, read on first use.
    _catalogs: dict[str, str] | None = None

    def _workspace_catalogs(self) -> dict[str, str]:
        """The workspace's catalogs, from DuckHaven's metadata route.

        Nothing in SQL can say this on every workspace: ``duckdb_databases()``, where
        dbt-duckdb looks, is rejected once any scoped catalog is attached.
        """
        if self._catalogs is None:
            connection = self.connections.get_if_exists()
            if connection is None:
                return {}
            try:
                # The schema filter only keeps the response small.
                listed = connection.handle.metadata(schema=self.config.credentials.schema)
            except ProgrammingError as exc:
                if exc.status_code != 404:
                    raise
                listed = []  # DuckHaven older than 0.9.0 has no such route.
            self._catalogs = {c["name"].casefold(): c["kind"] for c in listed}
        return self._catalogs

    def _catalog_type(self, database: str) -> str | None:
        """``"ducklake"`` for a DuckLake catalog, else ``None``.

        dbt-duckdb switches behaviour on this. An Iceberg catalog has no type of its own
        there, so it keeps the default capabilities.
        """
        kind = self._workspace_catalogs().get(database.casefold())
        return "ducklake" if kind == "ducklake" else None

    @available
    def is_ducklake(self, relation) -> bool:
        # dbt-duckdb reads this off the profile's attachments, and there are none here.
        if not relation or not relation.database:
            return False
        return self._catalog_type(relation.database) == "ducklake"

    @available
    def has_iceberg_column_comments(self) -> bool:
        return self.duckdb_version >= Version(DUCKHAVEN_ICEBERG_COLUMN_COMMENT_MIN_VERSION)

    @available
    def run_one_shot(self, sql: str) -> None:
        """Run ``sql`` outside the dbt session, as a one-shot DuckHaven query.

        DuckHaven's sessions refuse ``COMMENT ON``, and up to 0.11.0 also ``ALTER TABLE ...
        SET SORTED BY``; its one-shot queries run both.
        """
        logger.debug(f"DuckHaven one-shot query: {sql}")
        try:
            DuckDBConnectionManager.env().run_one_shot(sql)
        except Error as exc:
            raise DbtRuntimeError(str(exc)) from exc

    def valid_incremental_strategies(self) -> Sequence[str]:
        # `duckdb_version` is inherited from dbt-duckdb: a cached `select version()` against
        # the agent, so this reflects the compute actually serving the statements.
        strategies = ["append", "delete+insert"]
        if self.duckdb_version >= Version(DUCKHAVEN_MERGE_MIN_VERSION):
            strategies += ["merge", "microbatch"]
        return strategies

    @available.parse_list
    def list_relation_names(self, database: str, schema: str) -> list[dict[str, str]]:
        """Relations in a schema, as ``{"table_name", "table_type"}`` dicts.

        Listing them in SQL is not possible on a workspace that has any scoped catalog
        attached: ``information_schema.tables``, ``duckdb_tables()``, ``SHOW TABLES`` and
        ``PRAGMA show_tables`` are all rejected there, because DuckDB computes those
        listings across every attachment and cannot narrow them to the caller's grants.
        The connector's ``tables()`` reads DuckHaven's REST browse endpoint, which does
        filter by grant and behaves the same on an open catalog.

        Used by ``duckhaven__drop_schema``, which has to enumerate a schema's relations to
        drop them one by one (the Iceberg REST catalog rejects ``DROP SCHEMA … CASCADE``).
        """
        connection = self.connections.get_thread_connection()
        cursor = connection.handle.cursor()
        try:
            cursor.tables(catalog=database, schema_name=schema)
            return [{"table_name": row[2], "table_type": row[3]} for row in cursor.fetchall()]
        finally:
            cursor.close()

    @available.parse_list
    def list_schema_names(self, database: str) -> list[str]:
        """Schema names in a catalog, via DuckHaven's REST browse endpoint.

        Same reasoning as ``list_relation_names``: ``information_schema.schemata`` is
        engine-side enumeration, rejected outright on a workspace with any scoped catalog
        attached. Backs ``duckhaven__list_schemas`` and ``duckhaven__check_schema_exists``.
        """
        connection = self.connections.get_thread_connection()
        cursor = connection.handle.cursor()
        try:
            cursor.schemas(catalog=database)
            return [row[1] for row in cursor.fetchall()]
        finally:
            cursor.close()

    @available
    def get_catalog_rows(self, database: str, schemas):
        """``dbt docs generate``'s catalog listing, via the workspace catalog API + DESCRIBE.

        dbt-duckdb's duckdb__get_catalog joins duckdb_tables()/duckdb_views()/duckdb_columns(),
        all engine-side enumeration and all rejected outright on a workspace with any scoped
        catalog attached. There is no single REST listing that returns columns, so this
        composes the two paths DuckHaven does grant-filter: list_relation_names for the
        table/view listing, and one DESCRIBE per relation for its columns. dbt-core requires
        the result as a real ``agate.Table`` (``_catalog_filter_table`` reads
        ``table.column_names``), which is why this is a Python method rather than a macro
        assembling plain rows. DuckHaven's DESCRIBE reports no comments or owner, so
        table_comment/column_comment/table_owner are NULL.
        """
        from dbt_common.clients.agate_helper import table_from_rows

        relations = [
            (schema, relation["table_name"], relation["table_type"])
            for schema in schemas
            for relation in self.list_relation_names(database, schema)
        ]

        connection = self.connections.get_thread_connection()
        cursor = connection.handle.cursor()
        try:
            rows: list[tuple] = []
            for schema, table_name, raw_type in relations:
                table_type = "VIEW" if raw_type == "VIEW" else "BASE TABLE"
                qualified = f"{self.quote(database)}.{self.quote(schema)}.{self.quote(table_name)}"
                try:
                    cursor.execute(f"select column_name, column_type from (describe {qualified})")
                    columns = cursor.fetchall()
                except Error as exc:
                    # A view can stop binding when a table under it changes, and an agent on
                    # DuckDB 1.5 cannot read an Iceberg view. One must not end the listing.
                    if table_type != "VIEW":
                        raise
                    logger.warning(f"Leaving view {qualified} out of the catalog: {exc}")
                    continue
                for index, (column_name, column_type) in enumerate(columns, start=1):
                    rows.append(
                        (
                            database,
                            schema,
                            table_name,
                            table_type,
                            None,
                            column_name,
                            index,
                            column_type,
                            None,
                            None,
                        )
                    )
        finally:
            cursor.close()

        column_names = (
            "table_database",
            "table_schema",
            "table_name",
            "table_type",
            "table_comment",
            "column_name",
            "column_index",
            "column_type",
            "column_comment",
            "table_owner",
        )
        return table_from_rows(rows, column_names)

    @available.parse(lambda *a, **k: [])
    def get_column_schema_from_query(self, sql: str) -> list[DuckDBColumn]:
        """Describe a query's result columns, wrapping DESCRIBE in a SELECT.

        dbt-duckdb issues a bare ``DESCRIBE (<sql>)``. A current DuckHaven materializes
        that fine, but the wrapped form is the one to keep: it is the only spelling that
        also works against an older agent, which materialized results as
        ``COPY (<sql>) TO … (FORMAT PARQUET)`` — and ``COPY (DESCRIBE …)`` is a parser
        error. It is also what DuckHaven grant-checks as metadata-only on a scoped
        catalog. Columns come back in the same (name, type, …) order, so the rest matches
        dbt-duckdb, and it is the same shape duckhaven__get_columns_in_relation relies on.

        Snapshots reach this on every run via check_time_data_types.
        """
        describe_sql = f"select * from (describe ({sql}))"
        _, cursor = self.connections.add_select_query(describe_sql)
        flattened_columns: list[DuckDBColumn] = []
        for row in cursor.fetchall():
            name, dtype = row[0], row[1]
            column = DuckDBColumn(column=name, dtype=dtype)
            flattened_columns.extend(column.flatten())
        return flattened_columns
