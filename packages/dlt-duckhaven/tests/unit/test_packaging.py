"""The package installs what a load needs.

The destination stages Parquet, and dlt writes Parquet with pyarrow. The workspace's dev
group installs pyarrow anyway, so a missing dependency never shows in this repo's tests:
only a plain ``pip install dlt-duckhaven`` hits it, at the first normalize. Check the
published metadata instead.
"""

from importlib.metadata import requires

from packaging.requirements import Requirement


def _unconditional_requirements() -> list[Requirement]:
    # Requirements behind an extra carry a marker; the core install skips them.
    parsed = [Requirement(r) for r in requires("dlt-duckhaven") or []]
    return [r for r in parsed if r.marker is None]


def test_core_install_brings_pyarrow():
    core = _unconditional_requirements()
    assert any(r.name == "pyarrow" for r in core) or any(
        r.name == "dlt" and "parquet" in r.extras for r in core
    ), f"pyarrow is not a core dependency: {[str(r) for r in core]}"
