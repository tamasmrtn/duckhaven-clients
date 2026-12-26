#!/usr/bin/env python
"""Write DuckHaven's `docs/reference/cli.md` from `dh`'s command tree.

The DuckHaven docs publish the page, so it is written straight into a server checkout:

    make cli-reference OUT=../duckhaven/docs/reference/cli.md

Without a path it goes to stdout. The next run replaces the whole page, so the text around
the command sections is changed here, in ``HEADER`` and ``FOOTER``.

The DuckHaven docs tests hold the page to their reference template: the ``type`` in front
matter, a first sentence under 180 characters (it is the page's summary in the assistant's
docs index) and a closing ``## Related`` list. Links are relative to ``docs/reference/``.
"""

from __future__ import annotations

import sys
from pathlib import Path

from dh.introspect import describe
from dh.main import app

HEADER = """\
---
type: reference
---

# CLI reference

Every `dh` command, its summary and its flags. Generated from the CLI's own command tree, so it
cannot drift from the binary it documents. New here? Start with
[the quickstart](../getting-started/cli-quickstart.md).

## Global options

Accepted before or after the subcommand, on every command.

| Option | Purpose |
|---|---|
| `--profile` | Named profile to use. |
| `--host` | DuckHaven base URL. |
| `--workspace/-w` | Workspace slug or UUID. |
| `--catalog` | Catalog to resolve names in. |
| `--format` | `json`, `table` or `csv`. Defaults to a table on a terminal, JSON otherwise. |
| `--output` | Write the payload to a file instead of stdout. |
| `--quiet` | Suppress progress and warnings on stderr. |
| `--no-color` | Disable colour. `NO_COLOR` does the same. |
| `--debug` | Trace settings resolution on stderr. |
| `--version` | Print the `dh` version and exit. |
"""

FOOTER = """\
## Related

- [Command-line quickstart](../getting-started/cli-quickstart.md): installing, signing in and exit
  codes.
- [Service accounts & tokens](../access/service-accounts.md): a token for scripts and CI.
- [Manage dashboards in git](../querying/manage-dashboards-in-git.md): `dh dashboard` in a
  pipeline.
- [REST API](rest-api.md): the endpoints `dh api` calls.
"""


def render() -> str:
    """The whole page: one section a command, headed as deep as its path is long."""
    blocks = [HEADER.rstrip("\n")]
    for node in describe(app):
        path = node["path"]
        if path == "dh":
            continue
        blocks.append(f"{'#' * len(path.split())} `{path}`")
        blocks.append(node["help"])
        if node["params"]:
            blocks.append("\n".join(["```text", *node["params"], "```"]))
    blocks.append(FOOTER.rstrip("\n"))
    return "\n\n".join(blocks) + "\n"


def main(argv: list[str]) -> None:
    if argv:
        Path(argv[0]).write_text(render(), encoding="utf-8")
    else:
        sys.stdout.write(render())


if __name__ == "__main__":
    main(sys.argv[1:])
