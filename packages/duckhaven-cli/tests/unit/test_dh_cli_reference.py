"""The generated CLI reference, held to the DuckHaven docs' reference template.

The page is published by the DuckHaven docs, whose tests reject a reference page without
its type, a summary under 180 characters and a short ``## Related`` list. Failing here is
cheaper than finding out when the regenerated page is copied over.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from dh.introspect import describe
from dh.main import app

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "generate_cli_reference.py"
_spec = importlib.util.spec_from_file_location("generate_cli_reference", SCRIPT)
generator = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(generator)

PAGE = generator.render()
NODES = {node["path"]: node for node in describe(app)}
ROOT = NODES.pop("dh")


def _section(heading: str) -> str:
    return PAGE.split(f"\n## {heading}\n")[1].split("\n## ")[0]


def test_the_page_declares_its_type():
    assert PAGE.startswith("---\ntype: reference\n---\n\n# CLI reference\n")


def test_the_lead_sentence_fits_the_docs_index():
    lead = PAGE.split("# CLI reference\n\n")[1].split("\n\n")[0].replace("\n", " ")
    assert len(lead.split(". ")[0] + ".") < 180


def test_every_command_has_its_own_section_in_tree_order():
    headings = re.findall(r"^(#{2,}) `(dh [^`]+)`$", PAGE, re.MULTILINE)
    assert [path for _, path in headings] == list(NODES)
    assert all(len(hashes) == len(path.split()) for hashes, path in headings)


def test_a_command_lists_its_arguments_and_flags():
    assert (
        "### `dh workspace member add`\n\nAdd a member to the workspace.\n\n"
        "```text\n<user_id>\n--role\n```\n"
    ) in PAGE


def test_every_global_option_is_in_the_table():
    """The table is written by hand, so a new root option must be added to it."""
    completion = {"--install-completion", "--show-completion"}
    table = _section("Global options")
    missing = [p for p in ROOT["params"] if p not in completion and f"| `{p}` |" not in table]
    assert missing == []


def test_the_page_ends_with_a_short_related_list():
    assert PAGE.rstrip("\n").split("\n## ")[-1].startswith("Related\n")
    assert 2 <= len(re.findall(r"^- \[", _section("Related"), re.MULTILINE)) <= 5


@pytest.mark.parametrize("to_file", [True, False])
def test_the_page_goes_to_the_named_file_or_stdout(to_file, tmp_path, capsys):
    target = tmp_path / "cli.md"
    generator.main([str(target)] if to_file else [])
    printed = capsys.readouterr().out
    assert (target.read_text(encoding="utf-8") if to_file else printed) == PAGE
    assert bool(printed) is not to_file
