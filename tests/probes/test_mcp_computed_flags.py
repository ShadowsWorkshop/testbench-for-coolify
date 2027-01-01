"""Check computed flags in the JSON returned by real MCP tools on a disposable instance."""

import json

from ..bench import check, name
from .test_image_reports import quoted, row_id, sql
from .test_mcp import _tool
from .test_runtime_mcp_rows import _expect_field
from .test_servers import _server
from .test_status import _app


def _enable(bench):
    # The usual MCP setup also validates localhost. These cases need no live host.
    bench.step = "Enable MCP for the fixture team"
    bench.api("POST", "mcp/enable", 200, {})


def test_PRSX_70(bench):
    """Report a reachable server that cannot run resources as unusable, with the correct reason and flags."""
    _enable(bench)
    route, server = _server(bench, 170)
    uuid = server["uuid"]
    owner = row_id("servers", uuid)
    check(owner > 0 and server["name"] != "localhost", "Expected a new fixture server")
    bench.step = "Set and verify the two flags on the new server only"
    sql(f"UPDATE server_settings SET is_reachable=TRUE, is_usable=FALSE WHERE server_id={owner}")
    settings = bench.api("GET", route)["settings"]
    _expect_field(settings, "REST.settings", "is_reachable", True)
    _expect_field(settings, "REST.settings", "is_usable", False)

    data = _tool(bench, "list_unhealthy_resources", dict(sample_only=True, sample_per_type=20))["data"]
    matches = [r for r in data["samples"]["servers"] if r["uuid"] == uuid]
    check(len(matches) == 1, "Expected one entry for the reachable but unusable server")
    row = matches[0]
    expected = dict(status="unreachable_or_unusable", reason="server_not_usable", is_reachable=True, is_usable=False)
    check(all(k in row for k in expected), "Missing server status, reason or flags")
    actual = {k: row[k] for k in expected}
    # Python treats 1 as equal to True. JSON keeps the two types distinct.
    check(json.dumps(actual) == json.dumps(expected),
          "Expected server_not_usable, got " + json.dumps(actual, separators=(",", ":")))


def test_PRSX_71(bench):
    """Return all six application variable flags as JSON booleans in production and preview."""
    _enable(bench)
    _, server = _server(bench, 171)
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    route = _app(bench, dict(name=name(), project_uuid=project, environment_uuid=env, server_uuid=server["uuid"]))
    app = route.split("/")[-1]
    owner = row_id("applications", app)
    bench.step = "Seed opposite application flags in preview and production"
    sql(rf"""INSERT INTO environment_variables
        (uuid,key,resourceable_type,resourceable_id,is_preview,is_literal,is_multiline,is_runtime,is_buildtime,is_shown_once)
        VALUES ({quoted(name())},'SX_PREVIEW','App\Models\Application',{owner},TRUE,FALSE,TRUE,FALSE,TRUE,FALSE),
               ({quoted(name())},'SX_PROD','App\Models\Application',{owner},FALSE,TRUE,FALSE,TRUE,FALSE,TRUE)""")
    data = _tool(bench, "list_env_keys", dict(resource="application", uuid=app))["data"]
    rows = [r for r in data["keys"] if r["key"] in ("SX_PROD", "SX_PREVIEW")]
    check([r["key"] for r in rows] == ["SX_PROD", "SX_PREVIEW"], "Expected production then preview")
    expected = dict(is_preview=[False, True], is_literal=[True, False], is_multiline=[False, True],
                    is_runtime=[True, False], is_buildtime=[False, True], is_shown_once=[True, False])
    check(all(k in row for row in rows for k in expected), "Missing application variable flag")
    actual = {k: [r[k] for r in rows] for k in expected}
    check(json.dumps(actual) == json.dumps(expected),
          "prod,preview " + json.dumps(actual, separators=(",", ":")))


def test_PRSX_72(bench):
    """Match the current team's personal flag and JSON type between the REST API and MCP."""
    _enable(bench)
    bench.step = "Read the current team through REST"
    rest = bench.api("GET", "teams/current")
    check(type(rest["personal_team"]) is bool, "Expected a REST personal_team boolean")
    data = _tool(bench, "get_current_team", {})["data"]
    check(data["name"] == rest["name"], "MCP returned another team")
    _expect_field(data, "data", "personal_team", rest["personal_team"], "REST.personal_team")
