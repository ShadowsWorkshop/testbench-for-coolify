"""Check the value of each variable in the build and in the running container."""

import json
import subprocess

from ..bench import check, docker, name, wait
from ..deployment import DOCKERFILE, containers, create, encoded, queue
from ..running import IMAGE, host, running


def prepare(bench, **options):
    host(bench)
    project, app, url, _ = create(bench, **options)
    route = "applications/" + app
    bench.step = "Set a tolerant health check"
    bench.api("PATCH", route, 200, dict(
        ports_exposes="8080", health_check_enabled=True, health_check_host="127.0.0.1",
        health_check_port=8080, health_check_path="/", health_check_interval=1,
        health_check_timeout=3, health_check_retries=30, health_check_start_period=0))
    return project, url.split("/")[4], route


def completed(bench, uuid):
    bench.step = "Wait for deployment completion"

    def finished():
        state = bench.api("GET", f"deployments/{uuid}")["status"]
        check(state in ("queued", "in_progress", "finished"), "Deployment did not succeed")
        return state == "finished"

    wait(finished, "a finished deployment", 150)


def deploy(bench, route):
    app = route.split("/")[1]
    completed(bench, queue(bench, app))
    bench.step = "Find the application container"
    ids = wait(lambda: found if len(found := containers(app)) == 1 else None,
               "one running application container", 60)
    return running(bench, ids[0])


def variable(key, value, **flags):
    return dict(key=key, value=value, is_runtime=True, is_buildtime=False) | flags


def save(bench, route, key, value, *, method="POST", **flags):
    bench.step = "Save the resource variable"
    data = dict(key=key, value=value, **flags)
    if route.startswith("applications/"):
        data = variable(key, value, **flags)
    bench.api(method, route + "/envs", 201, data)


def shared(bench, route, key, value, **flags):
    bench.step = "Create a shared variable"
    row = bench.api("POST", route + "/envs", 201, dict(key=key, value=value, **flags))
    return f"{route}/envs/{row['id']}"


def ref(scope, key):
    return "{{" + scope + "." + key + "}}"


def scoped_values(bench, project, env):
    key = name().replace("-", "_").upper()
    shared(bench, "team", key, "team")
    shared(bench, f"projects/{project}", key, "project")
    shared(bench, f"projects/{project}/environments/{env}", key, "env")
    shared(bench, f"servers/{bench.server}", key, "server")
    return [ref(level, key) for level in ("team", "project", "environment", "server")]


def environment(container):
    return dict(item.partition("=")[::2] for item in container["Config"]["Env"])


def expect(bench, container, expected):
    bench.step = "Compare the saved variables with the container environment"
    actual = environment(container)
    for key, value in expected.items():
        check(key in actual and actual[key] == value, f"Unexpected container value for {key}")


def test_PRVR_01(bench):
    """Resolve repeated shared references with spaces and the same key at four levels."""
    project, env, route = prepare(bench)
    team, project_ref, env_ref, server = scoped_values(bench, project, env)
    spaced = "{{ " + project_ref[2:-2] + " }}"
    save(bench, route, "PRVR_MIXED", "/".join(("prefix", team, spaced, env_ref, server, team, "suffix")))
    expect(bench, deploy(bench, route), {"PRVR_MIXED": "prefix/team/project/env/server/team/suffix"})


def test_PRVR_02(bench):
    """Keep quotes, dollars, backslashes and line breaks from a shared value."""
    project, _, route = prepare(bench)
    value = "row#1='single' \"double\" \\folder $PRVR_ANCHOR\nrow#2=done\n"
    shared(bench, f"projects/{project}", "PRVR_TEXT", value, is_multiline=True)
    save(bench, route, "PRVR_ANCHOR", "expanded")
    save(bench, route, "PRVR_SHARED", ref("project", "PRVR_TEXT"), is_literal=True, is_multiline=True)
    expect(bench, deploy(bench, route), {"PRVR_SHARED": value})


def test_PRVR_03(bench):
    """Use the edited shared value on redeploy and discard it after deletion."""
    project, _, route = prepare(bench)
    scope = f"projects/{project}"
    key = "PRVR_CHANGE"
    endpoint = shared(bench, scope, key, "first-value")
    save(bench, route, "PRVR_RESULT", ref("project", key))
    expect(bench, deploy(bench, route), {"PRVR_RESULT": "first-value"})
    bench.step = "Edit the shared value"
    bench.api("PATCH", endpoint, 200, {"value": "second-value"})
    expect(bench, deploy(bench, route), {"PRVR_RESULT": "second-value"})
    bench.step = "Delete the shared key"
    bench.api("DELETE", endpoint)
    container = deploy(bench, route)
    bench.step = "Check that the container no longer has the deleted shared value"
    check(environment(container).get("PRVR_RESULT") not in ("first-value", "second-value"),
          "The container still uses a deleted shared value")


def test_PRVR_04(bench):
    """Resolve a shared alias consistently when the surrounding references change order."""
    project, _, route = prepare(bench)
    scope = f"projects/{project}"
    target = ref("project", "PRVR_TARGET")
    alias = ref("project", "PRVR_ALIAS")
    shared(bench, scope, "PRVR_TARGET", "target-value")
    shared(bench, scope, "PRVR_ALIAS", target)
    save(bench, route, "PRVR_ALIAS_FIRST", alias + "|" + target)
    save(bench, route, "PRVR_ALIAS_LAST", target + "|" + alias)
    actual = environment(deploy(bench, route))
    bench.step = "Compare the two orders of the same references"
    first = actual.get("PRVR_ALIAS_FIRST", "").split("|")
    last = actual.get("PRVR_ALIAS_LAST", "").split("|")
    check(len(first) == 2 and len(last) == 2, "The container is missing a pair of reference values")
    check(first[1] == last[0] == "target-value", "The direct reference did not resolve")
    check(first[0] == last[1], "A shared alias resolved differently when the references changed order")


def resource_location(bench):
    server = host(bench)
    project = bench.project()
    bench.step = "Find the new resource environment"
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    return project, env, dict(project_uuid=project, environment_uuid=env, server_uuid=server, name=name())


def test_PRVR_05(bench):
    """Resolve shared values and a literal dollar in a Compose service environment."""
    project, env, fields = resource_location(bench)
    mixed = "/".join(scoped_values(bench, project, env))
    # In a Compose environment value, a double dollar gives a literal dollar.
    shared(bench, f"projects/{project}", "PRVR_SERVICE_TEXT", "left $$word # 'quoted' \\right")
    compose = f"""services:
  web:
    image: {IMAGE}
    environment:
      TEST_MARKER: fixture
      PRVR_SCOPES: {json.dumps(mixed)}
      PRVR_TEXT: {json.dumps(ref("project", "PRVR_SERVICE_TEXT"))}
"""
    bench.step = "Create and start a service that uses shared values"
    row = bench.api("POST", "services", 201, fields | {"docker_compose_raw": encoded(compose)})
    bench.api("POST", f"services/{row['uuid']}/start", 200, {})
    expect(bench, running(bench, f"web-{row['uuid']}"), {
        "PRVR_SCOPES": "team/project/env/server", "PRVR_TEXT": "left $word # 'quoted' \\right",
    })


def test_PRVR_06(bench):
    """Keep the resolved shared values in a database container environment."""
    project, env, fields = resource_location(bench)
    mixed = "/".join(scoped_values(bench, project, env))
    value = " one=1 # 'quote' \"double\" \\tail $PRVR_NAME\nsecond\n"
    shared(bench, f"projects/{project}", "PRVR_DB_TEXT", value, is_multiline=True)
    bench.step = "Create a stopped PostgreSQL database"
    row = bench.api("POST", "databases/postgresql", 201, fields | {"image": "postgres:15.15-alpine"})
    route = "databases/" + row["uuid"]
    save(bench, route, "PRVR_SCOPES", mixed)
    save(bench, route, "PRVR_DB_VALUE", ref("project", "PRVR_DB_TEXT"), is_multiline=True, is_literal=True)
    bench.step = "Start the database with the saved variables"
    bench.api("POST", route + "/start", 200, {})
    expect(bench, running(bench, row["uuid"]), {
        "PRVR_SCOPES": "team/project/env/server", "PRVR_DB_VALUE": value,
    })


def test_PRVR_07(bench):
    """Pass the same text and edge spaces through create, patch and bulk update."""
    _, _, route = prepare(bench)
    value = "  left=one # 'single' \"double\" \\tail  "
    save(bench, route, "PRVR_CREATE", value)
    save(bench, route, "PRVR_PATCH", "placeholder")
    save(bench, route, "PRVR_PATCH", value, method="PATCH")
    save(bench, route, "PRVR_BULK", "placeholder")
    bench.step = "Save the same value through bulk update"
    bench.api("PATCH", route + "/envs/bulk", 201, {"data": [variable("PRVR_BULK", value)]})
    expect(bench, deploy(bench, route), dict.fromkeys(("PRVR_CREATE", "PRVR_PATCH", "PRVR_BULK"), value))


def test_PRVR_08(bench):
    """Expand both reference forms in normal text and keep them in literal text."""
    _, _, route = prepare(bench)
    save(bench, route, "PRVR_A_BASE", "seed=1#text")
    text = "left/$PRVR_A_BASE/${PRVR_A_BASE}/right"
    save(bench, route, "PRVR_LITERAL", text, is_literal=True)
    save(bench, route, "PRVR_NORMAL", text)
    expect(bench, deploy(bench, route), {
        "PRVR_LITERAL": text, "PRVR_NORMAL": "left/seed=1#text/seed=1#text/right",
    })


def test_PRVR_09(bench):
    """Expand a chain of references in the saved variable order."""
    _, _, route = prepare(bench)
    bench.step = "Use the saved order of application variables"
    bench.api("PATCH", route, 200, {"is_env_sorting_enabled": False})
    save(bench, route, "PRVR_Z_FIRST", "start")
    save(bench, route, "PRVR_Y_SECOND", "${PRVR_Z_FIRST}/middle")
    save(bench, route, "PRVR_X_THIRD", "$PRVR_Y_SECOND/end")
    expect(bench, deploy(bench, route), {
        "PRVR_Y_SECOND": "start/middle", "PRVR_X_THIRD": "start/middle/end",
    })


def test_PRVR_10(bench):
    """Keep long Unicode JSON with backslashes and dollar references intact."""
    _, _, route = prepare(bench)
    save(bench, route, "PRVR_A_WORD", "expanded")
    value = json.dumps({"text": "é漢字🧪" * 2048, "path": r"folder\child",
                        "template": "$PRVR_A_WORD/${PRVR_A_WORD}", "quoted": "'\"#="}, ensure_ascii=False)
    save(bench, route, "PRVR_JSON", value)
    expect(bench, deploy(bench, route), {"PRVR_JSON": value})


def test_PRVR_11(bench):
    """Keep fake PEM text with CRLF line breaks and its final newline."""
    _, _, route = prepare(bench)
    value = "-----BEGIN TEST DATA-----\r\nfake#content\r\n-----END TEST DATA-----\r\n"
    save(bench, route, "PRVR_PEM", value, is_multiline=True)
    expect(bench, deploy(bench, route), {"PRVR_PEM": value})


def test_PRVR_12(bench):
    """Keep empty, zero and false values as distinct strings in the container."""
    _, _, route = prepare(bench)
    values = {"PRVR_EMPTY": "", "PRVR_ZERO": "0", "PRVR_FALSE": "false"}
    for key, value in values.items():
        save(bench, route, key, value)
    expect(bench, deploy(bench, route), values)


def built_values(bench, keys):
    code = ("import json, os; "
            f"json.dump({{key: os.getenv(key) for key in {tuple(keys)!r}}}, "
            "open('/prvr-build.json', 'w'))")
    dockerfile = DOCKERFILE + "\n" + "".join(f"ARG {key}\n" for key in keys)
    return prepare(bench, dockerfile=dockerfile + "RUN " + json.dumps(["python", "-c", code]) + "\n")


def read_build(bench, container):
    bench.step = "Read the variable snapshot written during the build"
    try:
        return json.loads(docker("exec", container["Id"], "cat", "/prvr-build.json"))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError):
        check(False, "Could not read the build variable snapshot")


def test_PRVR_13(bench):
    """Honor all four combinations of build and runtime availability."""
    flags = {"PRVR_BUILD": (True, False), "PRVR_RUN": (False, True),
             "PRVR_BOTH": (True, True), "PRVR_NEITHER": (False, False)}
    _, _, route = built_values(bench, flags)
    for key, (build, runtime) in flags.items():
        save(bench, route, key, key.lower(), is_buildtime=build, is_runtime=runtime)
    container = deploy(bench, route)
    built = read_build(bench, container)
    check(built == {key: key.lower() if build else None for key, (build, _) in flags.items()},
          "The build did not honor the variable availability flags")
    expect(bench, container, {key: key.lower() for key, (_, runtime) in flags.items() if runtime})
    actual = environment(container)
    check(all(key not in actual for key, (_, runtime) in flags.items() if not runtime),
          "A variable disabled at runtime reached the container")


def test_PRVR_14(bench):
    """Keep a shared multiline value intact when it is passed to a build."""
    project, _, route = built_values(bench, ("PRVR_BUILD_TEXT",))
    value = "line one\nline two\n\n"
    shared(bench, f"projects/{project}", "PRVR_SHARED_BUILD", value, is_multiline=True)
    save(bench, route, "PRVR_BUILD_TEXT", ref("project", "PRVR_SHARED_BUILD"),
         is_multiline=True, is_buildtime=True)
    container = deploy(bench, route)
    check(read_build(bench, container).get("PRVR_BUILD_TEXT") == value, "The build changed the shared multiline text")
    expect(bench, container, {"PRVR_BUILD_TEXT": value})


def test_PRVR_15(bench):
    """Copy variable flags to the preview and keep its value separate after a production edit."""
    _, _, route = prepare(bench)
    key = "PRVR_PREVIEW"
    value = "preview\n$PRVR_ANCHOR\n"
    flags = dict(is_literal=True, is_multiline=True, is_runtime=True, is_buildtime=False)
    save(bench, route, key, value, **flags)
    bench.step = "Check the flags on the automatic preview copy"
    rows = [row for row in bench.api("GET", route + "/envs") if row.get("key") == key]
    preview_rows = [row for row in rows if row.get("is_preview")]
    check(len(rows) == 2 and len(preview_rows) == 1, "The application is missing the automatic preview copy")
    check(all(preview_rows[0].get(field) == flag for field, flag in flags.items()),
          "The preview copy did not keep the original flags")
    save(bench, route, key, "production", method="PATCH", **flags)
    expect(bench, deploy(bench, route), {key: "production"})

    bench.step = "Deploy the Docker image preview with the separate variable"
    app = route.split("/")[1]
    result = bench.api("POST", route + "/previews", 201, {"pull_request_id": 61, "docker_tag": "1"})
    completed(bench, result["deployment_uuid"])
    bench.step = "Find the preview container"
    ids = wait(lambda: docker("ps", "--filter", f"label=coolify.applicationUuid={app}",
                              "--filter", "label=coolify.pullRequestId=61", "--format", "{{.ID}}"),
               "a preview container", 60).splitlines()
    check(len(ids) == 1, "Expected exactly one preview container")
    expect(bench, running(bench, ids[0]), {key: value})


def test_PRVR_16(bench):
    """Keep explicit URL, FQDN, port, host and source commit values on deployment."""
    _, _, route = prepare(bench)
    bench.step = "Set an application domain to enable generated URL values"
    bench.api("PATCH", route, 200, {"domains": f"http://{name()}.example.test"})
    values = {"COOLIFY_URL": "http://explicit.example.test/path", "PORT": "18600",
              "HOST": "127.0.0.2", "SOURCE_COMMIT": "explicit-release"}
    for key, value in values.items():
        save(bench, route, key, value)
    expect(bench, deploy(bench, route), values)
    save(bench, route, "COOLIFY_FQDN", "explicit.example.test")
    expect(bench, deploy(bench, route), values | {"COOLIFY_FQDN": "explicit.example.test"})
