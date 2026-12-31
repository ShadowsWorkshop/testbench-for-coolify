"""Verify shared variable scope and lifecycle against the environment Docker runs."""
import hashlib
import json
import subprocess

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import containers, encoded, queue
from ..running import host, inspect, running

NGINX = "nginx:1.29.4-alpine"
POSTGRES = "postgres:15.15-alpine"
SCOPES = ("team", "project", "environment", "server")
PUNCTUATION = 'a=$PRVS_ANCHOR # "double" \'single\' \\tail 🐙\nsecond=line\n'
ACTIVE = ("pending", "queued", "in_progress")


def _location(bench):
    server = host(bench)
    project = bench.project()
    bench.step = "Find the environment for the new fixture resource"
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    fields = dict(project_uuid=project, environment_uuid=env, server_uuid=server, name=name())
    return fields, dict(zip(SCOPES, ("team", f"projects/{project}", f"projects/{project}/environments/{env}",
                                    f"servers/{server}"), strict=True))


def _app(bench, fields, dockerfile=None, **options):
    bench.step = "Create an application for the variable check"
    data = fields | dict(ports_exposes="80", autogenerate_domain=False, health_check_enabled=False) | options
    if dockerfile:
        kind = "dockerfile"
        data["dockerfile"] = encoded(dockerfile)
    else:
        kind = "dockerimage"
        data.update(docker_registry_image_name="nginx", docker_registry_image_tag="1.29.4-alpine")
    uuid = bench.api("POST", f"applications/{kind}", 201, data)["uuid"]
    return f"applications/{uuid}"


def _service(bench, fields, *parts):
    bench.step = "Create a stopped Compose service"
    compose = "services:\n" + "".join(f"  {part}:\n    image: {NGINX}\n" for part in parts)
    uuid = bench.api("POST", "services", 201, fields | {"docker_compose_raw": encoded(compose)})["uuid"]
    return f"services/{uuid}"


def _key():
    return name().replace("-", "_").upper()


def _ref(scope, key):
    return "{{" + scope + "." + key + "}}"


def _shared(bench, scope, key, value, **flags):
    bench.step = "Create a shared variable in its selected scope"
    row = bench.api("POST", scope + "/envs", 201, dict(key=key, value=value) | flags)
    return f"{scope}/envs/{row['id']}"


def _save(bench, route, key, value, method="POST", **flags):
    bench.step = "Save a resource variable"
    data = dict(key=key, value=value) | flags
    if route.startswith("applications/"):
        data = dict(is_runtime=True, is_buildtime=False) | data
    bench.api(method, route + "/envs", 201, data)


def _terminal(bench, deployment, expected="finished"):
    bench.step = "Read the terminal deployment state"

    def finished():
        row = bench.api("GET", f"deployments/{deployment}")
        if row["status"] in ACTIVE:
            return None
        check(row["status"] == expected, "The application deployment reached the wrong terminal state")
        return row

    return wait(finished, "the expected deployment state", 150)


def _app_container(bench, route):
    bench.step = "Find the application container in Docker"
    uuid = route.split("/")[1]
    [container] = wait(lambda: rows if len(rows := containers(uuid)) == 1 else None,
                       "one running application container", 75)
    return running(bench, container)


def _deploy(bench, route, restart=False):
    deployment = queue(bench, route.split("/")[1], restart=restart)
    _terminal(bench, deployment)
    return _app_container(bench, route)


def _service_start(bench, route, parts, previous=None):
    action = "restart" if previous else "start"
    if previous:
        bench.step = "Wait for the running service status before restarting"
        wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the running service status", 90)
    bench.step = f"Request a service {action}"
    bench.api("POST", route + "/" + action, 200, {})
    uuid = route.split("/")[1]
    return {part: running(bench, f"{part}-{uuid}", previous[part]["Id"] if previous else None)
            for part in parts}


def _values(container):
    return dict(item.partition("=")[::2] for item in container["Config"]["Env"])


def _expect(bench, container, **expected):
    bench.step = "Compare the fixture variables with the live container environment"
    values = _values(container)
    for key, value in expected.items():
        check(key in values and values[key] == value, f"The live value for {key} differs from the fixture")


def _absent(container, key):
    check(key not in _values(container), f"The container unexpectedly received {key}")


def test_PRVS_01(bench):
    """Keep local and explicitly scoped variables with the same name separate."""
    where, scopes = _location(bench)
    route = _app(bench, where)
    key = _key()
    for scope in SCOPES:
        _shared(bench, scopes[scope], key, scope)
    _save(bench, route, key, "local")
    for scope in SCOPES:
        _save(bench, route, f"PRVS_FROM_{scope.upper()}", _ref(scope, key))
    _expect(bench, _deploy(bench, route), **{key: "local"} | {
        f"PRVS_FROM_{scope.upper()}": scope for scope in SCOPES})


def test_PRVS_02(bench):
    """Keep a missing scoped reference distinct from a saved empty value and from another scope."""
    where, scopes = _location(bench)
    route = _app(bench, where)
    key = _key()
    _shared(bench, scopes["team"], key, "team-value")
    _shared(bench, scopes["environment"], key, "")
    missing = _ref("server", key)
    _save(bench, route, "PRVS_REFERENCE_STATES",
          "L/" + _ref("team", key) + "/" + _ref("environment", key) + "/" + missing + "/R")
    _expect(bench, _deploy(bench, route), PRVS_REFERENCE_STATES=f"L/team-value//{missing}/R")


def test_PRVS_03(bench):
    """Expand a shared reference before resolving a chain of resource variables."""
    where, scopes = _location(bench)
    route = _app(bench, where)
    key = _key()
    _shared(bench, scopes["team"], key, "team-value")
    _save(bench, route, "PRVS_A_FIRST", "prefix/" + _ref("team", key))
    _save(bench, route, "PRVS_B_SECOND", "${PRVS_A_FIRST}/middle")
    _save(bench, route, "PRVS_C_TAIL", "$PRVS_B_SECOND/" + _ref("team", key))
    _save(bench, route, "PRVS_D_LITERAL", "$PRVS_B_SECOND/" + _ref("team", key), is_literal=True)
    _expect(bench, _deploy(bench, route), PRVS_C_TAIL="prefix/team-value/middle/team-value",
            PRVS_D_LITERAL="$PRVS_B_SECOND/team-value")


def _punctuation(bench, route, scopes):
    key = _key()
    expected = {}
    _save(bench, route, "PRVS_ANCHOR", "should-not-expand")
    for scope in SCOPES:
        value = scope + ":" + PUNCTUATION
        _shared(bench, scopes[scope], key, value, is_multiline=True, is_literal=True)
        variable = f"PRVS_{scope.upper()}_TEXT"
        _save(bench, route, variable, _ref(scope, key), is_multiline=True, is_literal=True)
        expected[variable] = value
    return expected


def test_PRVS_04(bench):
    """Preserve multiline Unicode and punctuation from all four scopes in an application."""
    where, scopes = _location(bench)
    route = _app(bench, where)
    expected = _punctuation(bench, route, scopes)
    _expect(bench, _deploy(bench, route), **expected)


def test_PRVS_05(bench):
    """Preserve literal multiline values from all four scopes in both service parts."""
    where, scopes = _location(bench)
    route = _service(bench, where, "web", "worker")
    expected = _punctuation(bench, route, scopes)
    rows = _service_start(bench, route, ("web", "worker"))
    for row in rows.values():
        _expect(bench, row, **expected)


def test_PRVS_06(bench):
    """Preserve exact shared multiline values in a PostgreSQL container."""
    where, scopes = _location(bench)
    bench.step = "Create the stopped PostgreSQL database"
    uuid = bench.api("POST", "databases/postgresql", 201, where | {"image": POSTGRES})["uuid"]
    route = f"databases/{uuid}"
    expected = _punctuation(bench, route, scopes)
    bench.step = "Start PostgreSQL with the shared variables"
    bench.api("POST", route + "/start", 200, {})
    _expect(bench, running(bench, uuid), **expected)


def test_PRVS_07(bench):
    """Keep Compose service scope and unrelated variables after a bulk value update."""
    where, scopes = _location(bench)
    route = _service(bench, where, "web", "worker")
    key = _key()
    _shared(bench, scopes["project"], key, "first")
    _save(bench, route, "PRVS_SELECTED", _ref("project", key), compose_services=["web"])
    _save(bench, route, "PRVS_OTHER", "untouched", compose_services=["worker"])
    rows = _service_start(bench, route, ("web", "worker"))
    _expect(bench, rows["web"], PRVS_SELECTED="first")
    _absent(rows["worker"], "PRVS_SELECTED")
    _expect(bench, rows["worker"], PRVS_OTHER="untouched")
    _absent(rows["web"], "PRVS_OTHER")
    bench.step = "Bulk update the selected value without resending the scope or the other key"
    bench.api("PATCH", route + "/envs/bulk", 201, {"data": [dict(key="PRVS_SELECTED", value="second")]})
    rows = _service_start(bench, route, ("web", "worker"), previous=rows)
    _expect(bench, rows["web"], PRVS_SELECTED="second")
    _absent(rows["worker"], "PRVS_SELECTED")
    _expect(bench, rows["worker"], PRVS_OTHER="untouched")
    _absent(rows["web"], "PRVS_OTHER")


def test_PRVS_08(bench):
    """Resolve the changed server value when restarting an application from its current image."""
    where, scopes = _location(bench)
    route = _app(bench, where)
    key = _key()
    endpoint = _shared(bench, scopes["server"], key, "server-original")
    _save(bench, route, "PRVS_ON_RESTART", _ref("server", key))
    original = _deploy(bench, route)
    _expect(bench, original, PRVS_ON_RESTART="server-original")
    bench.step = "Change the shared server value without changing the saved application variable"
    bench.api("PATCH", endpoint, 200, {"value": "server-edited"})
    replacement = _deploy(bench, route, restart=True)
    _expect(bench, replacement, PRVS_ON_RESTART="server-edited")
    check(replacement["Id"] != original["Id"] and replacement["Image"] == original["Image"],
          "Restart did not recreate the application from its current image")


def test_PRVS_09(bench):
    """Use a renamed environment key after redeploy and clear the old reference."""
    where, scopes = _location(bench)
    route = _app(bench, where)
    before, after = _key(), _key()
    endpoint = _shared(bench, scopes["environment"], before, "environment-value")
    _save(bench, route, "PRVS_OLD_NAME", "before/" + _ref("environment", before))
    original = _deploy(bench, route)
    _expect(bench, original, PRVS_OLD_NAME="before/environment-value")
    bench.step = "Rename the shared key and put a distinct value at its old name in another scope"
    bench.api("PATCH", endpoint, 200, {"key": after})
    _shared(bench, scopes["project"], before, "project-value")
    _save(bench, route, "PRVS_NEW_NAME", "after/" + _ref("environment", after))
    container = _deploy(bench, route)
    _expect(bench, container, PRVS_NEW_NAME="after/environment-value",
            PRVS_OLD_NAME="before/" + _ref("environment", before))


def _build_digest(container):
    try:
        return docker("exec", container["Id"], "cat", "/probe-build-digest")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The build did not leave its variable digest") from None


def test_PRVS_10(bench):
    """Rebuild with the edited build-only value and redact both lines from deployment logs."""
    where, scopes = _location(bench)
    script = ('test -n "$PRVS_BUILD_SECRET"; '
              'printf %s "$PRVS_BUILD_SECRET" | sha256sum | cut -d " " -f1 > /probe-build-digest; '
              'printf "%s%s\\n" PRVS-BUILD- OUTPUT; printf "%s\\n" "$PRVS_BUILD_SECRET"')
    dockerfile = f"FROM {NGINX}\nARG PRVS_BUILD_SECRET\nRUN " + json.dumps(["sh", "-ec", script]) + "\n"
    route = _app(bench, where, dockerfile=dockerfile, redact_all_env_values_in_logs=True)
    key = _key()
    before = name() + "\n" + name()
    after = name() + "\n" + name()
    endpoint = _shared(bench, scopes["project"], key, before, is_multiline=True)
    _save(bench, route, "PRVS_BUILD_SECRET", _ref("project", key), is_multiline=True,
          is_buildtime=True, is_runtime=False)
    container = _deploy(bench, route)
    bench.step = "Confirm the first build received the value and runtime did not"
    check(_build_digest(container) == hashlib.sha256(before.encode()).hexdigest(),
          "The first build did not receive the selected shared value")
    _absent(container, "PRVS_BUILD_SECRET")
    bench.step = "Edit the shared build value without changing the Dockerfile"
    bench.api("PATCH", endpoint, 200, {"value": after})
    deployment = queue(bench, route.split("/")[1])
    row = _terminal(bench, deployment)
    container = _app_container(bench, route)
    bench.step = "Compare the second build digest and check runtime availability"
    check(_build_digest(container) == hashlib.sha256(after.encode()).hexdigest(),
          "The new build used a stale shared build argument")
    _absent(container, "PRVS_BUILD_SECRET")
    bench.step = "Check whether the deployment log masks the fixture values"
    log = row.get("logs")
    if isinstance(log, str):
        try:
            log = json.loads(log)
        except ValueError:
            pass
    log_text = log if isinstance(log, str) else json.dumps(log)
    check("PRVS-BUILD-OUTPUT" in log_text, "The deployment log did not contain the build output marker")
    redacted = all(line not in log_text for line in after.splitlines())
    print("yes" if redacted else "no")
    check(redacted, "Deployment log redaction did not mask every fixture line")


def test_PRVS_11(bench):
    """Generate URL and host lists for both domains and the runtime port and commit defaults."""
    where, _ = _location(bench)
    first, second = f"{name()}.example.test", f"{name()}.example.test"
    domains = f"http://{first}/portal,https://{second}/docs"
    route = _app(bench, where, ports_exposes="80,81", domains=domains)
    deployment = queue(bench, route.split("/")[1])
    row = _terminal(bench, deployment)
    container = _app_container(bench, route)
    _expect(bench, container, COOLIFY_URL=domains, COOLIFY_FQDN=f"{first},{second}", PORT="80",
            HOST="0.0.0.0")
    bench.step = "Compare the source commit variable with this image deployment's commit marker"
    expected_commit = row.get("commit") or "unknown"
    check(_values(container).get("SOURCE_COMMIT") == expected_commit,
          "The runtime source commit does not match the deployment")


def test_PRVS_12(bench):
    """Keep an unlinked secret reference literal only when the variable requests literal handling."""
    where, _ = _location(bench)
    route = _app(bench, where)
    placeholder = "{{vault.fixture.PRVS_KEY}}"
    _save(bench, route, "PRVS_OPTIONAL_SOURCE", placeholder, is_literal=True)
    original = _deploy(bench, route)
    _expect(bench, original, PRVS_OPTIONAL_SOURCE=placeholder)
    _save(bench, route, "PRVS_OPTIONAL_SOURCE", placeholder, method="PATCH", is_literal=False)
    deployment = queue(bench, route.split("/")[1])
    _terminal(bench, deployment, expected="failed")
    bench.step = "Verify the failed deployment left the original application container running"
    kept = inspect(original["Id"])
    check(kept and kept["State"]["Running"] and kept["State"]["StartedAt"] == original["State"]["StartedAt"],
          "The failed secret lookup stopped or replaced the previous container")
