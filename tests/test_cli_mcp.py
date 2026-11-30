import asyncio
import json

from mcp import Client

from chitransit import cli
from chitransit.mcp_server import server

from .conftest import load


def test_cli_stations_json(capsys):
    assert cli.main(["stations", "clark and lake", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["stations"][0]["map_id"] == "40380"


def test_cli_arrivals_table(http, capsys):
    http.add("/ttarrivals.aspx", load("tt_arrivals_clark_lake.json"))
    assert cli.main(["arrivals", "Clark/Lake"]) == 0
    out = capsys.readouterr().out
    assert "Clark/Lake" in out and "Kimball" in out and "15 min (scheduled)" in out


def test_cli_error_exit(no_keys, capsys):
    assert cli.main(["arrivals", "Clark/Lake"]) == 1
    assert "CTA_TRAIN_API_KEY" in capsys.readouterr().err


def test_cli_ambiguous(capsys):
    assert cli.main(["station", "western"]) == 1
    assert "40220" in capsys.readouterr().err


def _call(name, args):
    async def go():
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            result = await client.call_tool(name, args)
            return tools, result

    return asyncio.run(go())


def test_mcp_lists_tools_and_answers(http):
    http.add("/ttarrivals.aspx", load("tt_arrivals_clark_lake.json"))
    tools, result = _call("train_arrivals", {"station": "clark/lake", "line": "brown"})
    names = {t.name for t in tools}
    assert {"train_arrivals", "loop_status", "service_alerts", "bus_arrivals", "nearby", "station_headways"} <= names
    assert not result.is_error
    payload = result.structured_content
    assert payload["station"]["map_id"] == "40380"
    assert http.params("/ttarrivals.aspx")[0]["rt"] == "Brn"


def test_mcp_errors_are_tool_errors(http):
    _, result = _call("train_arrivals", {"station": "western"})
    assert result.is_error
    assert "40220" in result.content[0].text
