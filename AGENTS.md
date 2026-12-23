# chicago-transit-cli

Public repo: no keys, private notes or personal data. Check with `uv run ruff check` and `uv run pytest -q`.

- Keys travel in query strings: never log or print a request URL or put one in an error.
- All network calls go through `net.get_json` or `net.download`.
- Feed text is untrusted: print with `cli._safe`; validate it before SoQL, SQL or paths.
- CTA JSON returns one-item lists as objects: use `net.as_list`. CTA times are local without offset: use `timeutil.parse_cta`.
- Only `record` writes history; everything else opens it read-only.
- Station matching: add to `stations.ALIASES`, don't tune the scorer for one query.
- MCP tools are read-only and return plain dicts, with errors as `ToolError` via `_run`. Describe the default output, when to use
  another tool, errors, keys and every parameter.
- Data source facts go in `docs/DATA_SOURCES.md` with the date checked.
- Release: bump `pyproject.toml`, `__init__.py` and both versions in `server.json`, then push a `v*` tag.
  Keep the `mcp-name` comment in `README.md`.
