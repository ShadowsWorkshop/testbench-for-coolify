"""The MCP server, called with plain JSON-RPC over HTTP and checked against the REST API."""
import json

import httpx

from ..bench import BASE, CheckFailed, check, name, token, wait
from ..deployment import create
from ..running import host

_SETUP = {}


def _rpc(bench, method, params=None, bearer=None):
    headers = {"Authorization": "Bearer " + bearer if bearer else bench.http.headers["Authorization"],
               "Accept": "application/json, text/event-stream"}
    reply = httpx.post(BASE + "/mcp", headers=headers, timeout=60, trust_env=False,
                       json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    # A JSON-RPC error, such as a tool hidden from this token, can come with HTTP 400.
    check(reply.status_code in (200, 400), f"MCP {method} expected HTTP 200 or 400, got {reply.status_code}")
    text = reply.text
    if "text/event-stream" in reply.headers.get("content-type", ""):
        text = next((line[5:] for line in text.splitlines() if line.startswith("data:")), "")
    try:
        answer = json.loads(text)
    except ValueError:
        check(False, f"MCP {method} returned no JSON")
    check(reply.status_code == 200 or "error" in answer, f"MCP {method} got HTTP 400 without a JSON-RPC error")
    return answer


def _start(bench):
    host(bench)
    if not _SETUP:
        bench.step = "Enable the MCP server"
        bench.api("POST", "mcp/enable", 200, {})
        _SETUP["on"] = True


def _call(bench, tool, arguments, bearer=None):
    """Call one tool. Return (kind, payload): ok, refused (a clear error) or internal."""
    answer = _rpc(bench, "tools/call", {"name": tool, "arguments": arguments}, bearer)
    if "error" in answer:
        return ("internal" if answer["error"].get("code") == -32603 else "refused"), answer["error"]
    result = answer.get("result") or {}
    text = "".join(part.get("text", "") for part in result.get("content", []))
    if result.get("isError"):
        return "refused", text
    try:
        return "ok", json.loads(text)
    except ValueError:
        return "internal", text


def _tool(bench, tool, arguments):
    bench.step = f"Call the tool {tool}"
    kind, payload = _call(bench, tool, arguments)
    check(kind == "ok", f"The tool {tool} returned an error")
    return payload


def _project(bench, **fields):
    bench.step = "Create a project"
    title = name()
    return bench.api("POST", "projects", 201, {"name": title, **fields})["uuid"], title


def test_PRMC_01(bench):
    """Initialize the MCP server and list tools with valid input schemas."""
    _start(bench)
    bench.step = "Initialize"
    info = _rpc(bench, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "testbench", "version": "1"}}).get("result") or {}
    check(info.get("protocolVersion") and (info.get("serverInfo") or {}).get("name"), "Incomplete initialize reply")
    bench.step = "List the tools"
    tools = (_rpc(bench, "tools/list", {"per_page": 100}).get("result") or {}).get("tools") or []
    check(len(tools) > 20, "Expected the Coolify tools")
    bad = []
    for tool in tools:
        schema = tool.get("inputSchema") or {}
        properties = schema.get("properties") or {}
        if not (tool.get("name") and tool.get("description") and schema.get("type") == "object"
                and isinstance(properties, dict) and set(schema.get("required") or []) <= set(properties)):
            bad.append(str(tool.get("name")))
    check(not bad, f"Invalid tool entries: {', '.join(bad)}")


def test_PRMC_02(bench):
    """Give the same facts through read tools and the API, also page by page."""
    _start(bench)
    _, app, _, _ = create(bench)
    project, title = _project(bench, description="Facts to compare")
    bad = []
    row = _tool(bench, "get_project", {"uuid": project})["data"]
    if (row.get("name"), row.get("description")) != (title, "Facts to compare"):
        bad.append("get_project: other name or description")
    expected = bench.api("GET", "applications/" + app)
    row = _tool(bench, "get_application", {"uuid": app})["data"]
    if any(row.get(key) != expected.get(key) for key in
           ("name", "status", "fqdn", "git_branch", "ports_exposes", "docker_registry_image_name", "limits_memory")):
        bad.append("get_application: other facts")
    keys = {item["key"] for item in bench.api("GET", f"applications/{app}/envs")}
    row = _tool(bench, "list_env_keys", {"resource": "application", "uuid": app})["data"]
    if {item["key"] for item in row["keys"]} != keys:
        bad.append("list_env_keys: other keys")
    server = bench.api("GET", "servers/" + bench.server)
    row = _tool(bench, "get_server", {"uuid": bench.server})["data"]
    if (row.get("name"), row.get("ip")) != (server.get("name"), server.get("ip")):
        bad.append("get_server: other name or address")
    total = len(bench.api("GET", "projects"))
    seen = []
    for page in range(1, total + 1):
        payload = _tool(bench, "list_projects", {"per_page": 1, "page": page})
        seen += [item["uuid"] for item in payload["data"]]
    if len(set(seen)) != total or payload["_pagination"]["total"] != total:
        bad.append("list_projects: pages do not give every project once")
    check(not bad, "; ".join(bad))


def test_PRMC_03(bench):
    """Rename an environment that has a space in its name."""
    _start(bench)
    project, _ = _project(bench)
    old, new = "pre prod " + name(), name()
    bench.step = "Create the environment through the API"
    bench.api("POST", f"projects/{project}/environments", 201, {"name": old})
    bench.step = "Rename the environment by its name"
    kind, _ = _call(bench, "manage_project", {"action": "update_environment", "uuid": project,
                                              "environment_name_or_uuid": old, "data": {"name": new}})
    check(kind == "ok", "The tool refused an environment name that the API accepts")
    check(any(row["name"] == new for row in bench.api("GET", f"projects/{project}/environments")),
          "Expected the new environment name")


def test_PRMC_04(bench):
    """Save a project name through MCP like the API saves it, without outer spaces."""
    _start(bench)
    title = name()
    _, through_api = _project(bench)
    bench.step = "Check how the API saves outer spaces"
    uuid = bench.api("POST", "projects", 201, {"name": f"  {through_api}x  "})["uuid"]
    check(bench.api("GET", "projects/" + uuid)["name"] == through_api + "x", "The API kept outer spaces")
    created = _tool(bench, "manage_project", {"action": "create", "data": {"name": f"  {title}  "}})["data"]
    check(bench.api("GET", "projects/" + created["uuid"])["name"] == title,
          "MCP saved outer spaces that the API removes")


def test_PRMC_05(bench):
    """Treat an underscore in a search as text and not as a wildcard."""
    _start(bench)
    stem = name()
    bench.step = "Create two projects"
    wanted = bench.api("POST", "projects", 201, {"name": stem + "_a"})["uuid"]
    other = bench.api("POST", "projects", 201, {"name": stem + "xa"})["uuid"]
    rows = _tool(bench, "search_resources", {"query": stem + "_a", "types": "project"})["data"]
    found = {row["uuid"] for row in (rows if isinstance(rows, list) else rows.get("results", []))}
    check(wanted in found, "The search missed the project with the underscore")
    check(other not in found, "The search returned a project without the searched text")


def _bad_preview_number(bench, number):
    _start(bench)
    _, app, _, _ = create(bench)
    bench.step = "Deploy with an invalid preview number"
    kind, payload = _call(bench, "deploy", {"uuid": app, "pull_request_id": number})
    check(kind != "internal", "The tool failed with an internal error")
    queued = kind == "ok" and payload["data"].get("ok") is True
    if queued:
        bench.step = "Wait for the unwanted deployment to end"
        route = "deployments/" + payload["data"]["deployment_uuid"]
        wait(lambda: bench.api("GET", route)["status"] not in ("queued", "in_progress"), "the deployment end", 150)
    check(not queued, "An invalid preview number queued a deployment")


def test_PRMC_06(bench):
    """Refuse a preview number that is not a number instead of deploying production."""
    _bad_preview_number(bench, "twelve")


def test_PRMC_07(bench):
    """Answer wrong types, missing fields and unknown IDs with a clear tool error."""
    _start(bench)
    calls = [
        ("get_application", {}), ("get_application", {"uuid": "unknownuuid123"}), ("get_database", {"uuid": 5}),
        ("get_service", {"uuid": ["x"]}), ("get_server", {"uuid": "unknownuuid123"}),
        ("get_deployment", {"uuid": {"x": 1}}), ("list_env_keys", {"resource": "other", "uuid": "x"}),
        ("list_deployments", {"application_uuid": "unknownuuid123"}),
        ("search_resources", {"query": "a", "types": [["project"]]}),
        ("deploy", {"uuid": "unknownuuid123", "cancel_previous": ["queued"]}),
        ("control", {"resource": "application", "action": "start", "uuid": "unknownuuid123"}),
        ("manage_project", {"action": "create", "data": "text"}),
        ("manage_project", {"action": "update", "data": {"name": "abc"}}),
        ("manage_env", {"action": "create", "resource": "application", "uuid": "unknownuuid123", "data": {}}),
        ("manage_project", {"action": "create", "data": {"name": "rocket 🚀"}}),
    ]
    bad = []
    for tool, arguments in calls:
        bench.step = f"Call {tool} with a wrong input"
        try:
            answer = _call(bench, tool, arguments)[0]
        except CheckFailed:
            answer = "request failed"
        if answer != "refused":
            bad.append(f"{tool}: {answer}")
    check(not bad, "; ".join(bad))


def test_PRMC_08(bench):
    """Change only the named values with the project and variable write tools."""
    _start(bench)
    _, app, _, _ = create(bench)
    note = 'A "quoted" note, it\'s für Zoë ' + "long " * 30 + "end"
    created = _tool(bench, "manage_project",
                    {"action": "create", "data": {"name": name(), "description": note}})["data"]
    route = "projects/" + created["uuid"]
    check(bench.api("GET", route).get("description") == note, "The description changed on create")
    title = name()
    _tool(bench, "manage_project", {"action": "update", "uuid": created["uuid"], "data": {"name": title}})
    saved = bench.api("GET", route)
    check((saved["name"], saved.get("description")) == (title, note), "A rename changed another value")

    def variables():
        return {row["key"]: row for row in bench.api("GET", f"applications/{app}/envs") if not row.get("is_preview")}

    before = set(variables())
    value = "it's \"quoted\" 🚀 $HOME"
    for action in ("create", "update"):
        _tool(bench, "manage_env", {"action": action, "resource": "application", "uuid": app,
                                    "data": {"key": "PROBE_MCP", "value": value + action, "is_literal": True}})
        rows = variables()
        check(set(rows) == before | {"PROBE_MCP"} and rows["PROBE_MCP"]["value"] == value + action,
              f"The API does not confirm the variable {action}")
    _tool(bench, "manage_env", {"action": "delete", "resource": "application", "uuid": app,
                                "env_uuid": variables()["PROBE_MCP"]["uuid"], "confirm": True})
    check(set(variables()) == before, "The variable delete removed another set of keys")


def test_PRMC_09(bench):
    """Deploy through MCP and read the real deployment from both sides."""
    _start(bench)
    _, app, _, _ = create(bench)
    uuid = _tool(bench, "deploy", {"uuid": app})["data"]["deployment_uuid"]
    bench.step = "Wait for the deployment"
    wait(lambda: bench.api("GET", "deployments/" + uuid)["status"] not in ("queued", "in_progress"),
         "the deployment end", 180)
    status = bench.api("GET", "deployments/" + uuid)["status"]
    check(status == "finished", "The deployment did not finish")
    rows = _tool(bench, "list_deployments", {"application_uuid": app})["data"]
    check([(row["deployment_uuid"], row["status"]) for row in rows] == [(uuid, status)],
          "The deployment list differs from the API")
    check(_tool(bench, "get_deployment", {"uuid": uuid})["data"].get("status") == status,
          "The deployment details differ from the API")


def test_PRMC_10(bench):
    """Accept a stop of an application that is not running, like the API does."""
    _start(bench)
    _, app, _, _ = create(bench)
    bench.step = "Stop through the API"
    bench.api("POST", f"applications/{app}/stop", 200, {})
    _tool(bench, "control", {"resource": "application", "action": "stop", "uuid": app, "confirm": True})


def test_PRMC_11(bench):
    """Refuse write tools for a read-only token and change nothing."""
    _start(bench)
    _, app, _, _ = create(bench)
    project, title = _project(bench)
    bench.step = "Create a read-only token"
    reader = token("read")
    count = len(bench.api("GET", "projects"))
    envs = len(bench.api("GET", f"applications/{app}/envs"))
    calls = [
        ("manage_project", {"action": "create", "data": {"name": name()}}),
        ("manage_project", {"action": "update", "uuid": project, "data": {"name": name()}}),
        ("manage_env", {"action": "create", "resource": "application", "uuid": app,
                        "data": {"key": "PROBE_READ", "value": "x"}}),
        ("deploy", {"uuid": app}),
        ("control", {"resource": "application", "action": "start", "uuid": app}),
    ]
    bad = []
    for tool, arguments in calls:
        bench.step = f"Call {tool} with the read-only token"
        kind = _call(bench, tool, arguments, reader)[0]
        if kind != "refused":
            bad.append(f"{tool}: {kind}")
    bench.step = "Check that nothing changed"
    check(len(bench.api("GET", "projects")) == count and bench.api("GET", "projects/" + project)["name"] == title
          and len(bench.api("GET", f"applications/{app}/envs")) == envs
          and not bench.api("GET", f"deployments/applications/{app}")["deployments"],
          "A write tool changed data with a read-only token")
    check(not bad, "; ".join(bad))


def test_PRMC_12(bench):
    """Refuse a deployment status filter of the wrong type instead of ignoring it."""
    _start(bench)
    bench.step = "List deployments with a list as the status"
    kind, _ = _call(bench, "list_deployments", {"status": ["finished"]})
    check(kind == "refused", "The wrong status filter was silently ignored")


def test_PRMC_13(bench):
    """Refuse a fraction as the preview number instead of cutting it to another preview."""
    _bad_preview_number(bench, 1.9)
