"""The PyPI package, the MCP registry entry and the README must agree, or a release half-publishes."""

import json
import re
from pathlib import Path

from chicago_transit import __version__

ROOT = Path(__file__).resolve().parent.parent


def test_versions_and_registry_name_match():
    server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    package = server["packages"][0]
    assert re.search(r'^version = "(.+)"$', pyproject, re.M).group(1) == __version__
    assert server["version"] == package["version"] == __version__
    assert f"<!-- mcp-name: {server['name']} -->" in readme
    assert f'\n{package["identifier"]} = "chicago_transit.cli:main"\n' in pyproject
    assert len(server["description"]) <= 100
