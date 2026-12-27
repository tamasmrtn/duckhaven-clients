"""Render-level coverage for the DuckHaven macro overrides.

These macros are the DuckHaven-specific SQL and otherwise only run in the env-gated
integration suites. Here we render each one through a minimal Jinja environment with
stubbed dbt context helpers and assert on what it emits — no live server, so it runs in
normal CI.

Scope note: for the merge and snapshot overrides these tests prove *dispatch wiring* — that
we delegate to the dbt-core macro rather than dbt-duckdb's, with the arguments in the right
order — not that the resulting SQL is valid against Iceberg. Only the live suites can prove
the latter.

The dbt ``{% call statement(...) %}`` block needs a real Jinja macro as its target (so
``caller()`` is defined), so we prepend a tiny ``statement`` macro that forwards the
rendered block body to a Python recorder. Everything else is a plain global stub.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import jinja2
import pytest

_MACROS_DIR = Path(__file__).parents[2] / "src/dbt/include/duckhaven/macros"

# A real Jinja macro target for `{% call statement(...) %}` — inside a macro, `caller()`
# yields the block body, which we hand to a Python recorder.
_PREAMBLE = (
    "{% macro statement(name, fetch_result=False, auto_begin=True) %}"
    "{% do _record_statement(name, caller()) %}"
    "{% endmacro %}\n"
)


class _Relation:
    """A stand-in for a dbt relation covering every attribute the macros touch."""

    database = "sales"
    schema = "analytics"
    type = "table"

    def __str__(self) -> str:
        return '"sales"."analytics"."people"'

    def render(self) -> str:
        return str(self)

    def without_identifier(self) -> str:
        return '"sales"."analytics"'


class _Adapter:
    def __init__(
        self,
        recorder: _Recorder,
        relations: list[dict] | None = None,
        schemas: list[str] | None = None,
        ducklake: bool = False,
        column_comments: bool = True,
    ) -> None:
        self._ducklake = ducklake
        self._column_comments = column_comments
        self._recorder = recorder
        self._relations = relations or []
        self._schemas = schemas or []

    @staticmethod
    def quote(value: str) -> str:
        return f'"{value}"'

    def is_ducklake(self, relation):
        return self._ducklake

    def has_iceberg_column_comments(self):
        return self._column_comments

    def run_one_shot(self, sql):
        self._recorder.one_shot.append(sql)

    def warn_once(self, msg):
        self._recorder.warnings.append(msg)

    def get_columns_in_relation(self, relation):
        return [SimpleNamespace(name="Id"), SimpleNamespace(name="name")]

    def add_query(self, sql, bindings=None, abridge_sql_log=False):
        self._recorder.queries.append((str(sql), list(bindings or [])))

    def list_relation_names(self, database, schema):
        self._recorder.listed.append((database, schema))
        return self._relations

    def list_schema_names(self, database):
        self._recorder.schema_listed.append(database)
        return self._schemas

    def get_catalog_rows(self, database, schemas):
        self._recorder.catalog_requested.append((database, list(schemas)))
        return "CATALOG_TABLE"


class _CompilerError(Exception):
    """Stands in for dbt's compiler error so tests can assert it was raised."""


class _Config:
    """A stand-in for dbt's model ``config`` context object."""

    def __init__(self, values: dict | None = None) -> None:
        self._values = values or {}

    def get(self, name, default=None):
        return self._values.get(name, default)

    def persist_relation_docs(self):
        return True

    def persist_column_docs(self):
        return True


class _Return(Exception):
    """dbt's ``return`` ends the macro; the stub has to as well."""


class _Recorder:
    def __init__(self) -> None:
        self.statements: list[tuple[str, str]] = []
        self.queries: list[tuple[str, list]] = []
        self.calls: list[tuple] = []
        # (database, schema) pairs adapter.list_relation_names was asked for.
        self.listed: list[tuple[str, str]] = []
        # database values adapter.list_schema_names was asked for.
        self.schema_listed: list[str] = []
        # (database, schemas) pairs adapter.get_catalog_rows was asked for.
        self.catalog_requested: list[tuple[str, list[str]]] = []
        self.returned = None
        self.rendered = ""
        self.one_shot: list[str] = []
        self.warnings: list[str] = []
        # keyword arguments of the last delegated create_table_as.
        self.kwargs: dict = {}

    @property
    def statement_sql(self) -> str:
        return "\n".join(sql for _, sql in self.statements)

    def record(self, name, *args):
        """Record a delegated macro call and return a recognisable marker."""
        self.calls.append((name, *args))
        return f"<{name}>"


def _render(
    macro: str,
    *args,
    run_query_rows=None,
    config=None,
    relations=None,
    schemas=None,
    ducklake=False,
    column_comments=True,
    extra="",
) -> _Recorder:
    """Render one macro and return the recorder holding the SQL it emitted."""
    recorder = _Recorder()
    env = jinja2.Environment(extensions=["jinja2.ext.do"])

    def _raise_compiler_error(msg):
        raise _CompilerError(str(msg))

    def _return(value):
        recorder.returned = value
        raise _Return

    def _duckdb_create_table_as(*args, **kwargs):
        recorder.kwargs = kwargs
        return recorder.record("duckdb__create_table_as", *args)

    env.globals.update(
        {
            "_record_statement": lambda name, sql: recorder.statements.append((name, str(sql))),
            "execute": True,
            "run_query": lambda sql: run_query_rows or [],
            "load_result": lambda name: type("R", (), {"table": "COLUMNS_TABLE"}),
            "sql_convert_columns_in_relation": lambda table: table,
            "return": _return,
            "adapter": _Adapter(recorder, relations, schemas, ducklake, column_comments),
            "duckdb__create_table_as": _duckdb_create_table_as,
            "duckdb_escape_comment": lambda comment: f"$c${comment}$c$",
            "validate_doc_columns": lambda relation, columns, existing: columns,
            "this": _Relation(),
            "config": _Config(config),
            "exceptions": type(
                "E", (), {"raise_compiler_error": staticmethod(_raise_compiler_error)}
            ),
            "get_batch_size": lambda: 2,
            "get_binding_char": lambda: "?",
            "get_seed_column_quoted_csv": lambda model, names: ", ".join(f'"{n}"' for n in names),
            # Delegation targets — recorded so tests can assert which macro we routed to.
            "default__get_merge_sql": lambda *a: recorder.record("default__get_merge_sql", *a),
            "default__snapshot_merge_sql": lambda *a: recorder.record(
                "default__snapshot_merge_sql", *a
            ),
            # Mirrors dbt-duckdb's normalize_incremental_predicates: none -> [], a bare
            # string -> [string], a sequence -> list.
            "normalize_incremental_predicates": lambda p: (
                [] if p is None else ([p] if isinstance(p, str) else list(p))
            ),
            "make_temp_relation": lambda rel: "TEMP_RELATION",
            "snapshot_staging_table": lambda *a: "STAGING_SELECT",
            "create_table_as": lambda *a: recorder.record("create_table_as", *a),
        }
    )
    source = (
        _PREAMBLE
        + (_MACROS_DIR / "adapters.sql").read_text()
        + (_MACROS_DIR / "seed.sql").read_text()
        + (_MACROS_DIR / "materializations/incremental_strategy/merge.sql").read_text()
        + (_MACROS_DIR / "materializations/snapshot.sql").read_text()
        + (_MACROS_DIR / "persist_docs.sql").read_text()
        + extra
    )
    template = env.from_string(source)
    try:
        rendered = getattr(template.module, macro)(*args)
    except _Return:
        return recorder
    recorder.rendered = str(rendered)
    return recorder


def test_get_columns_in_relation_uses_describe_not_information_schema():
    rec = _render("duckhaven__get_columns_in_relation", _Relation())
    sql = rec.statement_sql.lower()
    assert "describe" in sql
    assert "information_schema" not in sql
    assert "column_type as data_type" in sql


def test_drop_schema_drops_relations_then_schema_without_cascade():
    relations = [
        {"table_name": "orders", "table_type": "MANAGED"},
        {"table_name": "orders_view", "table_type": "VIEW"},
    ]
    rec = _render("duckhaven__drop_schema", _Relation(), relations=relations)
    names = [name for name, _ in rec.statements]
    # One drop per relation, then the schema drop.
    assert names == ["drop_1", "drop_2", "drop_schema"]
    per_relation = rec.statement_sql.lower()
    assert "drop table if exists" in per_relation
    assert "drop view if exists" in per_relation
    schema_drop = dict(rec.statements)["drop_schema"].lower()
    assert "drop schema if exists" in schema_drop
    assert "cascade" not in rec.statement_sql.lower()


def test_drop_schema_lists_relations_via_the_adapter_not_information_schema():
    """information_schema.tables is rejected outright on a workspace with any scoped
    catalog attached, which made this macro fail on every drop_schema there."""
    rec = _render(
        "duckhaven__drop_schema",
        _Relation(),
        relations=[{"table_name": "orders", "table_type": "MANAGED"}],
    )
    assert rec.listed == [("sales", "analytics")]
    assert "information_schema" not in rec.statement_sql.lower()


def test_drop_schema_of_an_empty_schema_only_drops_the_schema():
    rec = _render("duckhaven__drop_schema", _Relation(), relations=[])
    assert [name for name, _ in rec.statements] == ["drop_schema"]


def test_get_catalog_delegates_to_the_adapter_method():
    """duckdb__get_catalog joins duckdb_tables()/duckdb_views()/duckdb_columns(), all
    rejected outright on a workspace with any scoped catalog attached, and dbt-core needs a
    real agate.Table back — beyond what a macro built from plain adapter calls can return —
    so this must delegate to a Python adapter method rather than emit SQL itself."""
    rec = _render("duckhaven__get_catalog", _Relation(), ["analytics", "raw"])
    assert rec.catalog_requested == [("sales", ["analytics", "raw"])]
    assert rec.returned == "CATALOG_TABLE"


def test_create_schema_skips_the_sqlite_probe():
    """dbt-duckdb's duckdb__create_schema probes duckdb_databases() to detect a
    sqlite-attached database, which is engine-side enumeration and 403s the same as
    information_schema. DuckHaven never attaches sqlite, so the probe is skipped."""
    rec = _render("duckhaven__create_schema", _Relation())
    sql = rec.statement_sql.lower()
    assert "create schema if not exists" in sql
    assert "duckdb_databases" not in sql


def test_list_schemas_uses_the_connector_browse_listing():
    rec = _render("duckhaven__list_schemas", "sales", schemas=["analytics", "raw"])
    assert rec.schema_listed == ["sales"]
    assert rec.returned == [["analytics"], ["raw"]]


def test_list_schemas_strips_dbt_applied_quoting():
    """dbt-core's own required-schema check (dbt/task/runnable.py) calls list_schemas with
    `database` already rendered through the relation's quote policy — str(relation), not the
    raw .database attribute — so a catalog like `sales` arrives as `"sales"`. The workspace
    catalog API wants the bare slug."""
    rec = _render("duckhaven__list_schemas", '"sales"', schemas=[])
    assert rec.schema_listed == ["sales"]


def test_check_schema_exists_true_when_schema_listed():
    rec = _render("duckhaven__check_schema_exists", _Relation(), "analytics", schemas=["analytics"])
    assert rec.schema_listed == ["sales"]
    assert rec.returned == [[1]]


def test_check_schema_exists_false_when_schema_missing():
    rec = _render("duckhaven__check_schema_exists", _Relation(), "analytics", schemas=["raw"])
    assert rec.returned == [[0]]


def test_list_relations_without_caching_uses_the_connector_browse_listing():
    """information_schema.tables is rejected outright on a workspace with any scoped
    catalog attached — the same denial duckhaven__drop_schema already works around."""
    relations = [
        {"table_name": "orders", "table_type": "MANAGED"},
        {"table_name": "orders_view", "table_type": "VIEW"},
    ]
    rec = _render("duckhaven__list_relations_without_caching", _Relation(), relations=relations)
    assert rec.listed == [("sales", "analytics")]
    assert rec.returned == [
        ["sales", "orders", "analytics", "table"],
        ["sales", "orders_view", "analytics", "view"],
    ]


def test_drop_relation_has_no_cascade():
    rec = _render("duckhaven__drop_relation", _Relation())
    sql = rec.statement_sql.lower()
    assert "drop table if exists" in sql
    assert "cascade" not in sql


def test_load_csv_rows_batches_parameterized_inserts():
    columns = ["id", "name"]
    rows = [(1, "a"), (2, "b"), (3, "c")]
    agate = type("Agate", (), {"rows": rows, "column_names": columns})()
    rec = _render("duckhaven__load_csv_rows", {"name": "seed"}, agate)

    # batch_size 2 over 3 rows → two INSERT statements.
    assert len(rec.queries) == 2
    first_sql, first_bindings = rec.queries[0]
    assert "insert into" in first_sql.lower()
    assert "?" in first_sql
    # First batch binds the first two rows, flattened.
    assert first_bindings == [1, "a", 2, "b"]
    second_sql, second_bindings = rec.queries[1]
    assert second_bindings == [3, "c"]


def _merge_args(**overrides):
    args = {
        "target_relation": "TARGET",
        "temp_relation": "TEMP",
        "unique_key": "id",
        "dest_columns": ["id", "name"],
        "incremental_predicates": None,
    }
    args.update(overrides)
    return args


def test_merge_delegates_to_dbt_core_default_not_duckdb_by_name():
    # dbt-duckdb's duckdb__get_merge_sql emits UPDATE BY NAME / INSERT BY NAME, which
    # duckdb-iceberg does not document. We must route to dbt-core's explicit-column form.
    rec = _render("duckhaven__get_incremental_merge_sql", _merge_args())
    assert rec.calls == [("default__get_merge_sql", "TARGET", "TEMP", "id", ["id", "name"], [])]
    assert rec.returned == "<default__get_merge_sql>"


def test_merge_override_targets_the_dispatched_macro():
    # duckdb__get_incremental_merge_sql calls duckdb__get_merge_sql directly rather than
    # through adapter.dispatch, so only get_INCREMENTAL_merge_sql is a live override point.
    # Renaming ours to duckhaven__get_merge_sql would make it dead code and silently
    # restore the BY NAME form.
    source = (_MACROS_DIR / "materializations/incremental_strategy/merge.sql").read_text()
    assert "macro duckhaven__get_incremental_merge_sql" in source


def test_merge_normalizes_incremental_predicates_before_delegating():
    # dbt-core's default__get_merge_sql does `[] + incremental_predicates`, which raises on a
    # bare string — so the string must be normalized to a list first, as dbt-duckdb does.
    rec = _render("duckhaven__get_incremental_merge_sql", _merge_args(incremental_predicates="a=1"))
    assert rec.calls[0][-1] == ["a=1"]


@pytest.mark.parametrize(
    "unsupported",
    [
        "merge_clauses",
        "merge_returning_columns",
        "merge_on_using_columns",
        "merge_update_condition",
        "merge_insert_condition",
        "merge_update_set_expressions",
    ],
)
def test_merge_rejects_duckdb_only_configs(unsupported):
    # Routing through dbt-core's default drops these. Silently ignoring them would write
    # wrong data (merge_update_condition would widen the merge to every matched row).
    with pytest.raises(_CompilerError) as excinfo:
        _render(
            "duckhaven__get_incremental_merge_sql",
            _merge_args(),
            config={unsupported: ["x"]},
        )
    assert unsupported in str(excinfo.value)


@pytest.mark.parametrize("supported", ["merge_update_columns", "merge_exclude_columns"])
def test_merge_allows_configs_dbt_core_default_honours(supported):
    rec = _render("duckhaven__get_incremental_merge_sql", _merge_args(), config={supported: ["a"]})
    assert rec.calls[0][0] == "default__get_merge_sql"


def test_snapshot_merge_delegates_to_dbt_core_merge_not_duckdb_update_from():
    # dbt-duckdb's duckdb__snapshot_merge_sql uses a joined UPDATE ... FROM, undocumented on
    # Iceberg. dbt-core's default uses MERGE INTO, which duckdb-iceberg documents since 1.5.3.
    rec = _render("duckhaven__snapshot_merge_sql", "TARGET", "SOURCE", ["id", "name"])
    assert rec.calls == [("default__snapshot_merge_sql", "TARGET", "SOURCE", ["id", "name"])]


def test_snapshot_staging_table_is_a_local_temp_table():
    # dbt-duckdb builds a REAL table here for MotherDuck; on DuckHaven the staging relation
    # renders unqualified, so that would land Iceberg churn in the session's default
    # namespace. The first create_table_as arg is `temporary` and must stay True.
    rec = _render("build_snapshot_staging_table", "STRATEGY", "SQL", "TARGET")
    create_calls = [c for c in rec.calls if c[0] == "create_table_as"]
    assert len(create_calls) == 1
    assert create_calls[0][1] is True
    assert rec.returned == "TEMP_RELATION"


def test_alter_column_type_copies_the_column_without_cascade():
    """An in-place ALTER only widens, and Iceberg refuses DROP COLUMN ... CASCADE."""
    rec = _render("duckhaven__alter_column_type", _Relation(), "total", "VARCHAR")
    steps = [step.strip() for step in rec.statement_sql.split(";")]
    table = '"sales"."analytics"."people"'
    assert steps == [
        f'alter table {table} add column "total__dbt_alter" VARCHAR',
        f'update {table} set "total__dbt_alter" = "total"',
        f'alter table {table} drop column "total"',
        f'alter table {table} rename column "total__dbt_alter" to "total"',
    ]


def test_drop_schema_cascades_on_ducklake_to_reach_unlisted_views():
    rec = _render("duckhaven__drop_schema", _Relation(), ducklake=True)
    assert [name for name, _ in rec.statements] == ["drop_schema"]
    assert rec.statement_sql.strip().endswith("cascade")
    assert rec.listed == []


def _view_statements(existing_type: str | None) -> list[str]:
    """The relations the DuckLake view materialization drops, given what is there."""
    source = (_MACROS_DIR / "materializations/view.sql").read_text()
    # The materialization tag is dbt's own, so run its body as a macro.
    head = "{% materialization view, adapter='duckhaven', supported_languages=['sql'] %}"
    source = source.replace(head, "{% macro view_materialization() %}")
    source = source.replace("{% endmaterialization %}", "{% endmacro %}")
    existing = None
    if existing_type:
        existing = _Relation()
        existing.is_view = existing_type == "view"
    dropped: list[str] = []
    env = jinja2.Environment(extensions=["jinja2.ext.do"])
    adapter = SimpleNamespace(
        is_ducklake=lambda relation: True,
        drop_relation=lambda relation: dropped.append(existing_type) or "",
    )
    env.globals.update(
        {
            "adapter": adapter,
            "this": SimpleNamespace(incorporate=lambda **k: _Relation()),
            "load_cached_relation": lambda relation: existing,
            "config": SimpleNamespace(
                get=lambda name, default=None: (
                    SimpleNamespace(enforced=False) if name == "contract" else default
                )
            ),
            "sql": "select 1",
            "pre_hooks": [],
            "post_hooks": [],
            "run_hooks": lambda hooks: "",
            "statement": lambda name, caller: caller(),
            "should_revoke": lambda *a, **k: False,
            "apply_grants": lambda *a, **k: "",
            "persist_docs": lambda *a: "",
            "return": lambda value: "",
            "model": None,
        }
    )
    env.from_string(source).module.view_materialization()
    return dropped


@pytest.mark.parametrize(("existing", "dropped"), [(None, []), ("view", []), ("table", ["table"])])
def test_a_ducklake_view_model_drops_only_a_table(existing, dropped):
    """A listed view is replaced by `create or replace`, so it is never missing."""
    assert _view_statements(existing) == dropped


def test_drop_unlisted_view_drops_only_a_view():
    rec = _render("duckhaven__drop_unlisted_view", _Relation())
    assert rec.statement_sql.strip() == 'drop view if exists "sales"."analytics"."people"'


def _render_create(partitioned_by=None, sorted_by=None, **render_kwargs):
    # Keyword arguments reach the macro the way dbt-duckdb's create_table_as passes them.
    macro = (
        "{% macro call_create(temporary, relation, code) %}"
        "{{ duckhaven__create_table_as(temporary, relation, code, 'sql',"
        f" partitioned_by={partitioned_by!r}, sorted_by={sorted_by!r}) }}}}"
        "{% endmacro %}"
    )
    return _render("call_create", False, _Relation(), "select 1", extra=macro, **render_kwargs)


def test_create_table_without_a_layout_is_left_to_dbt_duckdb():
    rec = _render_create(ducklake=True)
    assert rec.calls[0][0] == "duckdb__create_table_as"
    assert rec.statements == []
    assert rec.one_shot == []


def test_create_table_sets_the_layout_before_loading_it():
    rec = _render_create("grp", '"id"', ducklake=True)
    assert [name for name, _ in rec.statements] == ["create_empty_table", "set_partitioned_by"]
    create, partition = (sql for _, sql in rec.statements)
    assert "limit 0" in create
    assert "set partitioned by (grp)" in partition
    assert rec.one_shot == ['alter table "sales"."analytics"."people" set sorted by ("id")']
    assert rec.rendered.split()[:2] == ["insert", "into"]


_DOCS = {
    "description": "a table",
    "columns": {"ID": {"description": "the id", "quote": False}},
}


def _docs(relation, **kwargs):
    model = SimpleNamespace(**_DOCS)
    return _render("duckhaven__persist_docs", relation, model, True, True, **kwargs)


def test_persist_docs_sends_ducklake_comments_as_one_shot_queries():
    rec = _docs(_Relation(), ducklake=True)
    assert rec.statements == []
    assert rec.one_shot == [
        'comment on table "sales"."analytics"."people" is $c$a table$c$',
        'comment on column "sales"."analytics"."people"."Id" is $c$the id$c$',
    ]


def test_persist_docs_sets_an_iceberg_table_comment_as_a_property():
    rec = _docs(_Relation())
    assert "set ('comment' = $c$a table$c$)" in rec.statement_sql
    assert [sql.split()[:3] for sql in rec.one_shot] == [["comment", "on", "column"]]


def test_persist_docs_skips_iceberg_column_comments_before_duckdb_2():
    rec = _docs(_Relation(), column_comments=False)
    assert "set ('comment' = $c$a table$c$)" in rec.statement_sql
    assert rec.one_shot == []
    assert "DuckDB 2.0" in rec.warnings[0]


def test_persist_docs_skips_column_comments_on_a_ducklake_view():
    view = _Relation()
    view.type = "view"
    rec = _docs(view, ducklake=True)
    assert [sql.split()[:3] for sql in rec.one_shot] == [["comment", "on", "view"]]
    assert "Column comments are skipped" in rec.warnings[0]


def test_persist_docs_skips_an_iceberg_view_altogether():
    view = _Relation()
    view.type = "view"
    rec = _docs(view)
    assert rec.one_shot == []
    assert rec.statements == []
    assert "Iceberg" in rec.warnings[0]
