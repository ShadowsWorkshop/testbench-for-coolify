from ..bench import check, docker, name, wait
from ..running import IMAGE, host, inspect, running, serves, service
from ..deployment import encoded


def test_PRSV_01(bench):
    """Publish the mapped port of a started service."""
    marker = name()
    service(bench, f"""services:
  web:
    image: {IMAGE}
    environment:
      TEST_MARKER: {marker}
    ports:
      - "18301:8080"
""", "web")
    serves(bench, 18301, marker)


def web(extra, part="web"):
    """One Compose service that runs the fixture app, which stops fast, with more lines below it."""
    return f"""  {part}:
    image: {IMAGE}
    environment:
      TEST_MARKER: fixture
""" + extra


def environment(container):
    """The variables of a container. Never put its values in a message."""
    return dict(item.partition("=")[::2] for item in container["Config"]["Env"])


def act(bench, route, action):
    if action != "start":
        # Coolify refuses to stop or restart a service until its status is running.
        bench.step = "Wait for the running service status"
        wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running status", 150)
    bench.step = f"Request a service {action}"
    bench.api("POST", f"{route}/{action}", 200, {})


def save(bench, route, key, value):
    bench.step = "Save the value of a service variable"
    bench.api("PATCH", route + "/envs", 201, {"key": key, "value": value, "is_literal": True})


def test_PRSV_02(bench):
    """Keep true and false as text in map-style labels."""
    _, [container] = service(bench, "services:\n" + web("""    labels:
      com.example.enabled: true
      com.example.disabled: false
"""), "web")
    bench.step = "Read the boolean labels"
    labels = container["Config"]["Labels"]
    check(labels.get("com.example.enabled") == "true", "Expected the label com.example.enabled to be true")
    check(labels.get("com.example.disabled") == "false", "Expected the label com.example.disabled to be false")


def test_PRSV_03(bench):
    """Pass a saved literal value with a dollar sign to a name-only environment entry."""
    host(bench)
    project = bench.project()
    server = bench.server
    bench.step = "Create a stopped service"
    compose = f"""services:
  web:
    image: {IMAGE}
    environment:
      - TEST_MARKER=fixture
      - PROBE_WORD
"""
    route = "services/" + bench.api("POST", "services", 201, dict(
        project_uuid=project, environment_name="production", server_uuid=server, name=name(),
        docker_compose_raw=encoded(compose)))["uuid"]
    save(bench, route, "PROBE_WORD", "pa$word")
    act(bench, route, "start")
    container = running(bench, "web-" + route.split("/")[1])
    bench.step = "Read the literal value in the container"
    check(environment(container).get("PROBE_WORD") == "pa$word",
          "Expected PROBE_WORD to keep its saved literal dollar sign")


def test_PRSV_04(bench):
    """Leave a name-only environment entry without a value unset."""
    _, [container] = service(bench, f"""services:
  web:
    image: {IMAGE}
    environment:
      - TEST_MARKER=fixture
      - PROBE_UNSET
""", "web")
    bench.step = "Read the variable that has no value"
    check("PROBE_UNSET" not in environment(container), "Expected PROBE_UNSET to stay unset")


def test_PRSV_05(bench):
    """Start a service with an environment value that begins with a literal dollar sign."""
    _, [container] = service(bench, "services:\n" + web("""      PROBE_HASH: "$$apr1$$fixture"
"""), "web")
    bench.step = "Read the value that begins with a dollar sign"
    check(environment(container).get("PROBE_HASH") == "$apr1$fixture",
          "Expected PROBE_HASH to contain single literal dollar signs")


def test_PRSV_06(bench):
    """Give two long-form anonymous volumes separate storage."""
    _, [container] = service(bench, "services:\n" + web("""    volumes:
      - type: volume
        target: /first
      - type: volume
        target: /second
"""), "web")
    bench.step = "Read the two anonymous volume mounts"
    volumes = {mount["Destination"]: mount.get("Name") for mount in container["Mounts"]}
    check(volumes.get("/first") and volumes.get("/second"), "Expected volumes at /first and /second")
    check(volumes["/first"] != volumes["/second"], "Expected /first and /second to use separate volumes")


def test_PRSV_07(bench):
    """Start a service that clears the entrypoint with an empty list."""
    route, _ = service(bench, "services:\n" + web("""    entrypoint: []
    command: ["python", "-c", "import time; time.sleep(600)"]
"""))
    bench.step = "Wait for the service with an empty entrypoint list"

    def started():
        row = inspect("web-" + route.split("/")[1])
        return row and row["State"]["Running"]

    wait(started, "a running container for entrypoint []", 90)


def test_PRSV_08(bench):
    """Keep the runtime value when a build argument has the same name."""
    _, [container] = service(bench, f"""services:
  web:
    build:
      context: .
      dockerfile_inline: "FROM {IMAGE}"
      args:
        PROBE_MODE: build
    environment:
      TEST_MARKER: fixture
      PROBE_MODE: runtime
""", "web")
    bench.step = "Read the runtime value of the built service"
    check(environment(container).get("PROBE_MODE") == "runtime",
          "Expected PROBE_MODE from environment, not from build args")


def test_PRSV_09(bench):
    """Apply a changed Compose file when the service restarts."""
    route, [container] = service(bench, "services:\n" + web("      PROBE_VERSION: first\n"), "web")
    bench.step = "Save a changed Compose file"
    bench.api("PATCH", route, 200, {
        "docker_compose_raw": encoded("services:\n" + web("      PROBE_VERSION: second\n"))})
    act(bench, route, "restart")
    container = running(bench, "web-" + route.split("/")[1], container["Id"])
    bench.step = "Read the changed Compose value"
    check(environment(container).get("PROBE_VERSION") == "second", "Expected PROBE_VERSION to be second")


def test_PRSV_10(bench):
    """Replace a Compose default with a saved value after stop and start."""
    route, [container] = service(bench, "services:\n" + web("      PROBE_RESULT: ${PROBE_INPUT:-fallback}\n"), "web")
    part = "web-" + route.split("/")[1]
    bench.step = "Read the Compose default"
    check(environment(container).get("PROBE_RESULT") == "fallback", "Expected the Compose default")
    act(bench, route, "stop")
    bench.step = "Wait for the container removal"
    wait(lambda: inspect(part) is None, "a removed container", 90)
    save(bench, route, "PROBE_INPUT", "0")
    act(bench, route, "start")
    container = running(bench, part)
    bench.step = "Read the saved value after start"
    check(environment(container).get("PROBE_RESULT") == "0", "Expected the saved value zero")


def test_PRSV_11(bench):
    """Keep one generated password for two containers across a restart."""
    line = "      PROBE_PASSWORD: ${SERVICE_PASSWORD_PROBE}\n"
    route, containers = service(bench, "services:\n" + web(line) + web(line, "worker"), "web", "worker")
    uuid = route.split("/")[1]
    bench.step = "Compare the generated passwords"
    first, second = (environment(row).get("PROBE_PASSWORD") for row in containers)
    check(first, "Expected a generated password")
    check(first == second, "Expected the same password in both containers")
    act(bench, route, "restart")
    replaced = running(bench, "web-" + uuid, containers[0]["Id"])
    bench.step = "Compare the password after restart"
    check(environment(replaced).get("PROBE_PASSWORD") == first, "Expected the password to stay after restart")


def test_PRSV_12(bench):
    """Keep the content of a named volume across a restart."""
    route, [container] = service(bench, "services:\n" + web("""    volumes:
      - probe_data:/data
""") + "volumes:\n  probe_data:\n", "web")
    part = "web-" + route.split("/")[1]
    marker = name()
    bench.step = "Write a marker into the named volume"
    docker("exec", part, "sh", "-c", f"printf %s {marker} > /data/marker")
    act(bench, route, "restart")
    running(bench, part, container["Id"])
    bench.step = "Read the marker after restart"
    saved = docker("exec", part, "sh", "-c", "cat /data/marker 2>/dev/null || true")
    check(saved == marker, "Expected the named volume to keep its marker")


def test_PRSV_13(bench):
    """Run a scheduled task on demand in the selected container only."""
    route, _ = service(bench, "services:\n" + web("") + web("", "worker"), "web", "worker")
    uuid = route.split("/")[1]
    tasks = route + "/scheduled-tasks"
    bench.step = "Wait for the running service status"
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running status", 150)
    bench.step = "Create a scheduled task for the worker container"
    task = bench.api("POST", tasks, 201, dict(
        name=name(), command="touch /tmp/probe-task", frequency="@yearly", container="worker"))["uuid"]
    bench.step = "Run the scheduled task on demand"
    bench.api("POST", f"{tasks}/{task}/execute", 200, {})

    def ran(part):
        return docker("exec", f"{part}-{uuid}", "sh", "-c", "test -e /tmp/probe-task && echo yes || true") == "yes"

    bench.step = "Wait for the task result in the worker container"
    wait(lambda: ran("worker"), "the task file in the worker container", 90)
    check(not ran("web"), "The task also ran in the web container")


def test_PRSV_14(bench):
    """Save the container path of a volume without its nocopy option."""
    host(bench)
    project = bench.project()
    bench.step = "Create a stopped service with a nocopy volume"
    compose = "services:\n" + web("""    volumes:
      - probe_data:/data:nocopy
""") + "volumes:\n  probe_data:\n"
    route = "services/" + bench.api("POST", "services", 201, dict(
        project_uuid=project, environment_name="production", server_uuid=bench.server, name=name(),
        docker_compose_raw=encoded(compose)))["uuid"]
    bench.step = "Read the saved volume path"
    saved = bench.api("GET", route + "/storages")["persistent_storages"]
    check(any(row["mount_path"] == "/data" for row in saved), "Expected the saved mount path /data")
