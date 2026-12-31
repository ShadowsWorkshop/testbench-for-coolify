from base64 import b64encode

from ..bench import check, name


COMPOSE = "services:\n  web:\n    image: nginx:alpine\n"


def encoded(compose):
    return b64encode(compose.encode()).decode()


def localhost(bench):
    bench.step = "Find the localhost server"
    return next(row["uuid"] for row in bench.api("GET", "servers") if row["name"] == "localhost")


def service(bench, compose=COMPOSE, *, template=None, project=None, **fields):
    if project is None:
        project = bench.project()
    server = localhost(bench)
    spec = {"type": template} if template else {"docker_compose_raw": encoded(compose)}
    bench.step = "Create a stopped service"
    created = bench.api("POST", "services", 201, dict(
        spec, project_uuid=project, environment_name="production",
        server_uuid=server, instant_deploy=False, **fields
    ))
    route = "services/" + created["uuid"]
    bench.step = "Read the new service"
    return route, bench.api("GET", route)


def service_env(bench, route):
    return next((row for row in bench.api("GET", route) if row["key"] == "PROBE_VALUE"), {})


def test_PSVC_01(bench):
    """Reject a service URL for a missing container without changing the service name."""
    original = name()
    route, _ = service(bench, name=original)
    bench.step = "Reject a URL for a missing container"
    bench.api("PATCH", route, 422, {
        "name": name(), "urls": [{"name": "missing", "url": "https://probe.invalid"}],
    })
    bench.step = "Read the name after the rejected edit"
    check(bench.api("GET", route)["name"] == original, "Rejected URL edit changed the service name")


def test_PSVC_03(bench):
    """Reject a string in a service variable batch with HTTP 422."""
    route, _ = service(bench)
    envs = route + "/envs"
    bench.step = "Reject a batch item that is a string"
    bench.api("PATCH", envs + "/bulk", 422, {"data": ["PROBE_VALUE=0"]})
    bench.step = "Read the variables after rejection"
    check(not service_env(bench, envs), "Rejected string item saved PROBE_VALUE")


def test_PSVC_04(bench):
    """Keep description zero when creating a service from a one-click template."""
    _, saved = service(bench, template="uptime-kuma", description="0")
    check(saved.get("description") == "0", "Expected one-click service description to be zero")


def test_PSVC_05(bench):
    """Add a container through a Compose patch and read it back."""
    route, saved = service(bench)
    check(any(row["name"] == "web" for row in saved["applications"]), "Expected the web container")
    bench.step = "Add a container to the service Compose file"
    bench.api("PATCH", route, 200, {
        "docker_compose_raw": encoded(COMPOSE + "  worker:\n    image: nginx:alpine\n"),
    })
    bench.step = "Read the new container"
    saved = bench.api("GET", route)
    check(any(row["name"] == "worker" for row in saved["applications"]), "Expected the worker container")


def test_PSVC_06(bench):
    """Keep a zero comment when a service variable flag changes to false."""
    route, _ = service(bench)
    envs = route + "/envs"
    bench.step = "Create a literal service variable"
    bench.api("POST", envs, 201, {
        "key": "PROBE_VALUE", "value": "probe", "comment": "0", "is_literal": True,
    })
    bench.step = "Read the variable comment and flag"
    saved = service_env(bench, envs)
    check(saved.get("comment") == "0" and saved.get("is_literal") is True, "Expected zero comment and enabled literal flag")
    bench.step = "Turn off the literal flag"
    bench.api("PATCH", envs, 201, {"key": "PROBE_VALUE", "is_literal": False})
    bench.step = "Read the updated flag and retained comment"
    saved = service_env(bench, envs)
    check(saved.get("comment") == "0" and saved.get("is_literal") is False, "Expected zero comment and disabled literal flag")


def find_task(bench, route, uuid):
    return next((row for row in bench.api("GET", route) if row["uuid"] == uuid), {})


def create_task(bench, route, **fields):
    data = dict(name=name(), command="true", frequency="@daily", enabled=False)
    data.update(fields)
    bench.step = "Create a disabled scheduled task"
    created = bench.api("POST", route, 201, data)
    bench.step = "Read the saved scheduled task"
    saved = find_task(bench, route, created["uuid"])
    check(saved.get("enabled") is False, "Expected the scheduled task to stay disabled")
    return saved


def test_PSVC_07(bench):
    """Accept the daily frequency alias without an at sign."""
    route, _ = service(bench)
    saved = create_task(bench, route + "/scheduled-tasks", frequency="daily")
    check(saved.get("frequency") == "daily", "Expected the daily frequency alias")


def test_PSVC_08(bench):
    """Reject a zero scheduled task timeout without replacing the saved timeout."""
    route, _ = service(bench)
    tasks = route + "/scheduled-tasks"
    saved = create_task(bench, tasks, timeout=1)
    check(saved.get("timeout") == 1, "Expected a timeout of one second")
    uuid = saved["uuid"]
    bench.step = "Reject a zero timeout"
    bench.api("PATCH", tasks + "/" + uuid, 422, {"timeout": 0})
    bench.step = "Read the timeout after rejection"
    check(find_task(bench, tasks, uuid).get("timeout") == 1, "Rejected timeout changed the saved timeout")


def test_PSVC_09(bench):
    """Clear the container of a disabled scheduled task with null."""
    route, _ = service(bench)
    tasks = route + "/scheduled-tasks"
    saved = create_task(bench, tasks, container="web")
    check(saved.get("container") == "web", "Expected the web container")
    uuid = saved["uuid"]
    bench.step = "Clear the scheduled task container"
    bench.api("PATCH", tasks + "/" + uuid, 200, {"container": None})
    bench.step = "Read the cleared scheduled task container"
    saved = find_task(bench, tasks, uuid)
    check(saved.get("container", "missing") is None, "Expected a null scheduled task container")


def shared_key():
    return "PROBE_" + name().replace("-", "_").upper()


def find_shared(bench, route, key):
    return next((row for row in bench.api("GET", route) if row["key"] == key), {})


def create_shared(bench, route, key, **fields):
    bench.step = "Create a shared variable"
    created = bench.api("POST", route, 201, dict(key=key, value="0", **fields))
    bench.step = "Read the saved shared variable"
    saved = find_shared(bench, route, key)
    check(saved.get("id") == created["id"], "Expected the created shared variable in its scope")
    return str(created["id"]), saved


def test_PSVC_10(bench):
    """Reject an array used as a team shared variable key with HTTP 422."""
    route = "team/envs"
    key = shared_key()
    uuid, _ = create_shared(bench, route, key)
    bench.step = "Reject an array as the shared variable key"
    bench.api("PATCH", route + "/" + uuid, 422, {"key": [key]})
    bench.step = "Read the original shared variable key"
    check(str(find_shared(bench, route, key).get("id")) == uuid, "Expected the original team shared key")


def test_PSVC_11(bench):
    """Reject a duplicate project shared key after trimming spaces."""
    route = "projects/" + bench.project() + "/envs"
    original, duplicate = shared_key(), shared_key()
    uuid, _ = create_shared(bench, route, original)
    create_shared(bench, route, duplicate)
    bench.step = "Reject a padded duplicate of a project shared key"
    bench.api("PATCH", route + "/" + uuid, 409, {"key": " " + duplicate + " "})
    bench.step = "Read the original project shared key"
    check(str(find_shared(bench, route, original).get("id")) == uuid, "Expected the original project shared key")


def test_PSVC_12(bench):
    """Keep the same shared key separate in project and environment scopes."""
    project = "projects/" + bench.project()
    key = shared_key()
    _, saved = create_shared(bench, project + "/envs", key, comment="project")
    check(saved.get("comment") == "project", "Expected the project shared comment")
    route = project + "/environments/production/envs"
    _, saved = create_shared(bench, route, key, comment="environment")
    check(saved.get("comment") == "environment", "Expected the environment shared comment")
    bench.step = "Read the project shared variable again"
    check(find_shared(bench, project + "/envs", key).get("comment") == "project", "Environment write changed the project shared variable")


def test_PSVC_13(bench):
    """Clear the zero comment of a server shared variable."""
    route = "servers/" + localhost(bench) + "/envs"
    key = shared_key()
    uuid, saved = create_shared(bench, route, key, comment="0")
    check(saved.get("comment") == "0", "Expected the server shared comment to be zero")
    bench.step = "Clear the server shared comment"
    bench.api("PATCH", route + "/" + uuid, 200, {"comment": None})
    bench.step = "Read the cleared server shared comment"
    saved = find_shared(bench, route, key)
    check(saved.get("comment", "missing") is None, "Expected a null server shared comment")


def test_PSVC_14(bench):
    """Accept the documented null gzip setting on a service application."""
    route, saved = service(bench)
    application = route + "/applications/" + saved["applications"][0]["uuid"]
    bench.step = "Send the documented null gzip setting"
    updated = bench.api("PATCH", application, 200, {"is_gzip_enabled": None})
    bench.step = "Read the saved gzip setting"
    saved = bench.api("GET", application)
    check("is_gzip_enabled" in saved and "is_gzip_enabled" in updated
          and saved["is_gzip_enabled"] == updated["is_gzip_enabled"], "Expected the gzip setting to match the update response")


def test_PSVC_15(bench):
    """Clear a configured public port on a private service database."""
    compose = "services:\n  cache:\n    image: redis:7-alpine\n"
    route, saved = service(bench, compose)
    database = route + "/databases/" + saved["databases"][0]["uuid"]
    bench.step = "Set a port without making the database public"
    bench.api("PATCH", database, 200, {"public_port": 16379})
    bench.step = "Read the configured port"
    check(bench.api("GET", database).get("public_port") == 16379, "Expected the configured private database port")
    bench.step = "Clear the port while the database is private"
    bench.api("PATCH", database, 200, {"public_port": None})
    bench.step = "Read the cleared database port"
    check(bench.api("GET", database).get("public_port", "missing") is None, "Expected a null database port")


def test_PSVC_16(bench):
    """Keep the published port in the same position for both Compose port forms."""
    compose = COMPOSE + (
        "    ports:\n"
        '      - "18081:81"\n'
        "      - target: 82\n"
        '        published: "18082"\n'
    )
    _, saved = service(bench, compose)
    ports = saved["applications"][0].get("ports", "").split(",")
    check(any(port.startswith("18081:") for port in ports), "Expected the short port mapping to start with 18081")
    check(any(port.startswith("18082:") for port in ports), "Expected the long port mapping to start with 18082")


def test_PSVC_17(bench):
    """Keep zero as the name of a Compose container."""
    compose = 'services:\n  "0":\n    image: nginx:alpine\n'
    _, saved = service(bench, compose)
    check(any(row["name"] == "0" for row in saved["applications"]), "Expected the Compose container named zero")


def test_PSVC_18(bench):
    """Read named volume mounts from both Compose volume forms."""
    compose = COMPOSE + (
        "    volumes:\n"
        "      - short_data:/short:ro\n"
        "      - type: volume\n"
        "        source: long_data\n"
        "        target: /long\n"
        "        read_only: true\n"
        "volumes:\n"
        "  short_data: {}\n"
        "  long_data: {}\n"
    )
    route, _ = service(bench, compose)
    bench.step = "Read the named volume mount paths"
    saved = bench.api("GET", route + "/storages")
    paths = {row["mount_path"] for row in saved["persistent_storages"]}
    check({"/short", "/long"} <= paths, "Expected the short and long named volume mount paths")


def test_PSVC_19(bench):
    """Accept list and map environment values in a Compose extension fixture."""
    compose = (
        "x-web: &web\n"
        "  image: nginx:alpine\n"
        "services:\n"
        "  list-env:\n"
        "    <<: *web\n"
        "    environment:\n"
        '      - "PROBE_ZERO=0"\n'
        "      - PROBE_UNSET\n"
        "  map-env:\n"
        "    <<: *web\n"
        "    environment:\n"
        "      PROBE_ZERO: 0\n"
        "      PROBE_UNSET: null\n"
    )
    _, saved = service(bench, compose)
    check({row["name"] for row in saved["applications"]} == {"list-env", "map-env"},
          "Expected both containers that use the Compose extension")


def test_PSVC_20(bench):
    """Keep a service tag attached when the tag is renamed."""
    original, renamed = name(), name()
    route, _ = service(bench, tags=[original])
    bench.step = "Read the tag attached at service creation"
    saved = next((row for row in bench.api("GET", route + "/tags") if row["name"] == original), {})
    check("uuid" in saved, "Expected the original tag to be attached")
    bench.step = "Rename the attached tag"
    bench.api("PATCH", "tags/" + saved["uuid"], 200, {"name": renamed})
    bench.step = "Read the renamed tag on the service"
    tags = bench.api("GET", route + "/tags")
    check(any(row["uuid"] == saved["uuid"] and row["name"] == renamed for row in tags),
          "Expected the renamed tag to stay attached")


def test_PSVC_21(bench):
    """Keep a project that contains a stopped service when deletion is rejected."""
    project = bench.project()
    route, saved = service(bench, project=project)
    check(bool(saved.get("applications")), "Expected a container in the stopped service")
    bench.step = "Reject deletion of a project with a service"
    bench.api("DELETE", "projects/" + project, 400)
    bench.step = "Read the project and service after deletion was rejected"
    bench.api("GET", "projects/" + project)
    bench.api("GET", route)
