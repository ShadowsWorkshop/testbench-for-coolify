"""MCP write and value tools, checked against the REST routes they call."""
from ..bench import check, name
from .test_mcp import _call, _project, _start, _tool


def test_PRMM_01(bench):
    """Show the documented private key field of an SFTP backup storage."""
    _start(bench)
    data = {"type": "sftp", "name": name(), "endpoint": "sftp://93.184.216.34", "key": "probe", "secret": "probe-password"}
    if not bench.php:
        kind, _ = _call(bench, "manage_s3_storage", {"action": "create", "data": data})
        check(kind == "refused", "Expected a clear refusal of a storage that is not a working S3")
        return
    bench.step = "Create the storage through the API"
    uuid = bench.api("POST", "s3-storages", 201, data)["uuid"]
    check("private_key_uuid" in bench.api("GET", "s3-storages/" + uuid), "The API has no private key field")
    row = _tool(bench, "manage_s3_storage", {"action": "get", "uuid": uuid})["data"]
    check("private_key_uuid" in row, "The MCP tool dropped the private key field")


def test_PRMM_02(bench):
    """Refuse the compose action when the data names a template and has no Compose file."""
    _start(bench)
    project, _ = _project(bench)
    count = len(bench.api("GET", "services"))
    kind, _ = _call(bench, "create_service", {"action": "compose", "data": {
        "type": "uptime-kuma", "name": name(), "project_uuid": project, "environment_name": "production",
        "server_uuid": bench.server}})
    check(kind != "internal", "The tool failed with an internal error")
    check(kind == "refused" and len(bench.api("GET", "services")) == count,
          "The compose action created a template service")


def test_PRMM_03(bench):
    """Read shared variables of an environment that has a space in its name."""
    _start(bench)
    project, _ = _project(bench)
    environment = "pre prod " + name()
    route = f"projects/{project}/environments"
    bench.step = "Create the environment and its variable through the API"
    bench.api("POST", route, 201, {"name": environment})
    bench.api("POST", f"{route}/{environment}/envs", 201, {"key": "PROBE_SHARED", "value": "fixture"})
    kind, payload = _call(bench, "get_env_values", {"action": "list", "resource": "environment", "uuid": project,
                                                    "environment_name_or_uuid": environment})
    check(kind == "ok", "The tool refused an environment name that the API accepts")
    check(any(row.get("key") == "PROBE_SHARED" for row in payload["data"]), "The variable is missing")
