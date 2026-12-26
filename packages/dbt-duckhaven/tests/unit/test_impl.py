"""Adapter-level overrides that correct dbt-duckdb defaults for a remote Iceberg backend."""

from types import SimpleNamespace

import pytest
from dbt.adapters.base.impl import ConstraintSupport
from dbt.adapters.capability import Capability, Support
from dbt.adapters.duckhaven.credentials import DuckHavenCredentials
from dbt.adapters.duckhaven.impl import DuckHavenAdapter
from dbt_common.contracts.constraints import ConstraintType
from packaging.version import Version

from duckhaven_sql_connector import ProgrammingError


def _adapter_on(duckdb_version: str):
    """A stand-in for an adapter bound to an agent running ``duckdb_version``.

    ``valid_incremental_strategies`` only reads ``self.duckdb_version`` (dbt-duckdb resolves
    that with a live ``select version()``), so a namespace is enough to exercise the gate
    without a server.
    """
    return SimpleNamespace(duckdb_version=Version(duckdb_version))


def test_constraints_reflect_iceberg_reality():
    # Polaris/Iceberg enforces NOT NULL on write but not unique/pk/fk; check is unsupported.
    cs = DuckHavenAdapter.CONSTRAINT_SUPPORT
    assert cs[ConstraintType.not_null] == ConstraintSupport.ENFORCED
    assert cs[ConstraintType.check] == ConstraintSupport.NOT_SUPPORTED
    assert cs[ConstraintType.unique] == ConstraintSupport.NOT_ENFORCED
    assert cs[ConstraintType.primary_key] == ConstraintSupport.NOT_ENFORCED
    assert cs[ConstraintType.foreign_key] == ConstraintSupport.NOT_ENFORCED


def test_does_not_advertise_concurrent_microbatch():
    # Inherited dbt-duckdb value is Support.Full. Microbatch IS supported here, but each
    # concurrent batch would take its own session (admission slot) and race the others to
    # commit to the same Iceberg table, so batches must stay serial.
    support = DuckHavenAdapter._capabilities[Capability.MicrobatchConcurrency].support
    assert support == Support.NotImplemented


def test_catalog_capabilities_are_resolved_without_querying_the_engine():
    # dbt-duckdb reads the catalog type from duckdb_databases(), which is rejected on a
    # workspace with any scoped catalog attached. The adapter must not send that query.
    def execute(*args, **kwargs):
        raise AssertionError(f"queried the engine: {args}")

    adapter, _ = _adapter_listing(("sales", "iceberg_polaris", "open"))
    adapter.execute = execute

    assert adapter.catalog_supports_foreign_keys("sales") is False


class _Handle:
    """A connector connection answering ``metadata()``."""

    def __init__(self, catalogs, error=None):
        self.catalogs = catalogs
        self.error = error
        self.calls = []

    def metadata(self, **filters):
        self.calls.append(filters)
        if self.error:
            raise self.error
        return [{"name": n, "kind": k, "access_mode": m} for n, k, m in self.catalogs]


def _adapter_listing(*catalogs, error=None):
    credentials = DuckHavenCredentials.from_dict(
        {
            "host": "https://dh.internal",
            "workspace": "analytics",
            "token": "dh_pat_x",
            "catalog": "sales",
            "schema": "analytics",
        }
    )
    handle = _Handle(catalogs, error)
    connection = SimpleNamespace(handle=handle)
    adapter = object.__new__(DuckHavenAdapter)
    adapter.config = SimpleNamespace(credentials=credentials)
    adapter.connections = SimpleNamespace(get_if_exists=lambda: connection)
    return adapter, handle


def _relation(database):
    return SimpleNamespace(database=database)


def test_a_ducklake_catalog_is_recognised_from_the_workspace_metadata():
    adapter, handle = _adapter_listing(
        ("lake", "ducklake", "open"), ("sales", "iceberg_polaris", "open")
    )

    assert adapter.is_ducklake(_relation("Lake")) is True
    assert adapter.is_ducklake(_relation("sales")) is False
    assert adapter.is_ducklake(_relation(None)) is False
    # dbt-duckdb 1.12 picks a DuckLake catalog's capabilities from the same answer.
    if hasattr(DuckHavenAdapter, "catalog_supports_rename"):
        assert adapter.catalog_supports_rename(_relation("lake")) is False
    # Read once, narrowed to the target schema so the answer stays small.
    assert handle.calls == [{"schema": "analytics"}]


def test_a_server_without_the_metadata_route_reports_no_ducklake():
    adapter, _ = _adapter_listing(error=ProgrammingError("not found", status_code=404))
    assert adapter.is_ducklake(_relation("sales")) is False


def test_a_refused_metadata_request_is_not_swallowed():
    adapter, _ = _adapter_listing(error=ProgrammingError("forbidden", status_code=403))
    with pytest.raises(ProgrammingError):
        adapter.is_ducklake(_relation("sales"))


def test_nothing_is_cached_before_there_is_a_connection():
    adapter, handle = _adapter_listing(("sales", "ducklake", "open"))
    connected = adapter.connections
    adapter.connections = SimpleNamespace(get_if_exists=lambda: None)
    assert adapter.is_ducklake(_relation("sales")) is False

    adapter.connections = connected
    assert adapter.is_ducklake(_relation("sales")) is True
