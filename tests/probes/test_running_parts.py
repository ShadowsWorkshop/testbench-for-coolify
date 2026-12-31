import socket
import subprocess
import time

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import encoded
from ..running import IMAGE, application, host, inspect, running, service
from ..workloads import service_http

REDIS = "redis:7.4.7-alpine"
BUSYBOX = "busybox:1.37.0"


def _web(part, marker, extra=""):
    return f"""  {part}:
    image: {IMAGE}
    environment:
      TEST_MARKER: {marker}
{extra}"""


def _cache(part="cache"):
    return f"  {part}:\n    image: {REDIS}\n"


def _part(bench, route, part, kind="applications"):
    bench.step = "Resolve the service part by its Compose name"
    prefix = route + "/" + kind
    row = next((row for row in bench.api("GET", prefix) if row["name"] == part), None)
    check(row, "The service part is missing")
    return prefix + "/" + row["uuid"]


def _status(bench, route, expected):
    bench.step = "Wait for the saved resource status"
    wait(lambda: (bench.api("GET", route).get("status") or "").split(":")[0] == expected,
         f"resource status {expected}", 75)


def _stop(bench, route, container):
    _status(bench, route, "running")
    bench.step = "Stop the selected service part"
    bench.api("POST", route + "/stop", 200, {})
    wait(lambda: not (row := inspect(container)) or not row["State"]["Running"],
         "the selected container to stop", 75)
    _status(bench, route, "exited")


def _start(bench, route, container):
    bench.step = "Start the selected service part with its current configuration"
    bench.api("POST", route + "/start", 200, {})
    return running(bench, container)


def _restart_part(bench, route, container, old):
    _status(bench, route, "running")
    bench.step = "Restart the selected service part"
    bench.api("POST", route + "/restart", 200, {})

    def restarted():
        row = inspect(container)
        return row if row and row["State"]["Running"] and row["State"]["StartedAt"] != old["State"]["StartedAt"] else None

    return wait(restarted, "the selected container to restart", 75)


def _restart(bench, route, *rows):
    _status(bench, route, "running")
    bench.step = "Restart the whole service with its saved Compose configuration"
    bench.api("POST", route + "/restart", 200, {})
    return [running(bench, row["Name"].lstrip("/"), previous=row["Id"]) for row in rows]


def _unchanged(row):
    current = inspect(row["Name"].lstrip("/"))
    check(current and current["Id"] == row["Id"] and current["State"]["Running"]
          and current["State"]["StartedAt"] == row["State"]["StartedAt"],
          "A sibling container stopped or restarted")


def _proxy(bench):
    route = "servers/" + host(bench) + "/proxy"
    if (row := inspect("coolify-proxy")) and row["State"]["Running"]:
        return
    bench.step = "Start the Coolify proxy through the API"
    state = bench.api("GET", route)
    if (state.get("proxy_type") or "").upper() in ("", "NONE"):
        bench.api("PATCH", route, 200, {"proxy_type": "TRAEFIK"})
    else:
        bench.api("POST", route + "/restart", 200, {})
    running(bench, "coolify-proxy")


def _domain():
    return name() + ".127.0.0.1.sslip.io"


def _http(hostname, path="/", encoding="identity"):
    try:
        return httpx.get("http://127.0.0.1" + path, timeout=3, trust_env=False,
                         headers={"Host": hostname, "Accept-Encoding": encoding})
    except httpx.TransportError:
        return None


def _reply(hostname, path, status, body=None, *, gzip=False):
    def matches():
        reply = _http(hostname, path, "gzip" if gzip else "identity")
        return (reply is not None and reply.status_code == status
                and (body is None or reply.text == body)
                and (not gzip or reply.headers.get("content-encoding") == "gzip"))

    wait(matches, f"the expected HTTP {status} response through the proxy", 45)


def _withdrawn(hostname, container):
    """Wait until the proxy has no route for the host. Tell a stale label from a stale proxy."""
    end = time.monotonic() + 45
    while (reply := _http(hostname)) is None or reply.status_code != 404:
        if time.monotonic() >= end:
            stale = any(hostname in value for value in container["Config"]["Labels"].values())
            check(not stale, "The new container still has the old domain in its labels")
            check(reply is not None, "The proxy did not answer")
            raise CheckFailed(f"The proxy still answers HTTP {reply.status_code} for the old domain")
        time.sleep(1)


def test_PRPT_01(bench):
    """Exclude a stopped application from service status until its exclusion is cleared."""
    route, (web, worker) = service(bench, "services:\n" + _web("web", name()) + _web("worker", name()),
                                   "web", "worker")
    part = _part(bench, route, "worker")
    web_part = _part(bench, route, "web")
    container = worker["Name"].lstrip("/")
    log_marker = name()
    bench.step = "Generate a request log in the worker and read both part logs"
    service_http(route.split("/")[1], "worker", 8080, "/?probe=" + log_marker)
    wait(lambda: log_marker in bench.api("GET", part + "/logs?lines=1")["logs"],
         "the HTTP request in the selected part logs", 45)
    check(log_marker not in bench.api("GET", web_part + "/logs?lines=1")["logs"],
          "The web logs included a worker request")
    bench.step = "Exclude the worker from the aggregate status"
    bench.api("PATCH", part, 200, {"exclude_from_status": True})
    _stop(bench, part, container)
    _status(bench, route, "running")
    bench.step = "Check the web container and include the stopped worker again"
    _unchanged(web)
    bench.api("PATCH", part, 200, {"exclude_from_status": False})
    _status(bench, route, "degraded")

    _start(bench, part, container)
    _status(bench, part, "running")
    _status(bench, route, "running")
    bench.step = "Verify the web container kept running through the worker actions"
    _unchanged(web)


def test_PRPT_02(bench):
    """Restart and stop one service database without restarting its sibling."""
    route, (web, cache) = service(bench, "services:\n" + _web("web", name()) + _cache(), "web", "cache")
    part = _part(bench, route, "cache", "databases")
    container = cache["Name"].lstrip("/")
    cache = _restart_part(bench, part, container, cache)
    bench.step = "Read only the restarted database logs"
    wait(lambda: "Ready to accept connections" in bench.api("GET", part + "/logs?lines=30")["logs"],
         "the Redis startup message in the database logs", 45)
    _unchanged(web)
    _stop(bench, part, container)
    _status(bench, route, "degraded")
    _start(bench, part, container)
    _status(bench, route, "running")
    bench.step = "Verify the application kept its original container"
    _unchanged(web)


def test_PRPT_03(bench):
    """Apply an application image edit and its metadata on service restart."""
    compose = "services:\n" + _web("web", name(), '    command: ["sleep", "3600"]\n') + _web("worker", name())
    route, (web, worker) = service(bench, compose, "web", "worker")
    part = _part(bench, route, "web")
    bench.step = "Save the replacement image and part metadata"
    bench.api("PATCH", part, 200, {"image": BUSYBOX, "human_name": "Frontend probe", "description": "Probe description"})
    web = _restart_part(bench, part, web["Name"].lstrip("/"), web)
    _unchanged(worker)
    web, _ = _restart(bench, route, web, worker)
    bench.step = "Read the container image and saved metadata after the service restart"
    saved = bench.api("GET", part)
    check(web["Config"]["Image"] == BUSYBOX, "Service restart reverted the part image")
    check(saved["human_name"] == "Frontend probe" and saved["description"] == "Probe description",
          "Service restart reverted the part metadata")
    bench.step = "Restore the image and clear the metadata"
    bench.api("PATCH", part, 200, {"image": IMAGE, "human_name": None, "description": None})
    web, = _restart(bench, route, web)
    saved = bench.api("GET", part)
    check(web["Config"]["Image"] == IMAGE and not saved.get("human_name") and not saved.get("description"),
          "The image or metadata remained after the edit")


def _redis_port(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2) as client:
            client.settimeout(2)
            client.sendall(b"*1\r\n$4\r\nPING\r\n")
            return client.makefile("rb").readline() == b"+PONG\r\n"
    except OSError:
        return False


def _closed(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return False
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def test_PRPT_04(bench):
    """Move a public service database to a new port and withdraw the old port."""
    route, (cache,) = service(bench, "services:\n" + _cache(), "cache")
    part = _part(bench, route, "cache", "databases")
    bench.step = "Publish Redis on the first port"
    bench.api("PATCH", part, 200, {"is_public": True, "public_port": 18650})
    wait(lambda: _redis_port(18650), "a Redis reply on the first public port", 60)

    bench.step = "Move the public port without turning public access off"
    bench.api("PATCH", part, 200, {"public_port": 18651})
    _restart_part(bench, part, cache["Name"].lstrip("/"), cache)
    bench.step = "Check the new Redis port and withdrawal of the first port"
    wait(lambda: _redis_port(18651), "a Redis reply on the new public port", 60)
    wait(lambda: _closed(18650), "withdrawal of the first public port", 60)

    bench.step = "Turn off public access and clear the port"
    bench.api("PATCH", part, 200, {"is_public": False, "public_port": None})
    wait(lambda: _closed(18651), "withdrawal of the new public port", 60)
    check(bench.api("GET", part).get("public_port") is None, "The removed public port remains saved")


def test_PRPT_05(bench):
    """Route two service parts to their own hosts, including a domain port and path."""
    _proxy(bench)
    left, right, first, second = _domain(), _domain(), name(), name()
    route, (web, worker) = service(bench, "services:\n" + _web("web", first, '    expose: ["8081"]\n')
                                   + _web("worker", second), "web", "worker")
    web_route = _part(bench, route, "web")
    worker_route = _part(bench, route, "worker")
    bench.step = "Save the domains for both parts"
    bench.api("PATCH", web_route, 200, {"url": f"http://{left}:8080/probe", "is_stripprefix_enabled": True})
    bench.api("PATCH", worker_route, 200, {"url": f"http://{right}:8080"})
    web, _ = _restart(bench, route, web, worker)
    bench.step = "Read both markers through the proxy"
    labels = web["Config"]["Labels"]
    check(any(key.endswith(".loadbalancer.server.port") and value == "8080"
              for key, value in labels.items())
          or any(key.endswith("reverse_proxy") and "8080" in value for key, value in labels.items()),
          "The container labels omit the explicit domain upstream port")
    _reply(left, "/probe/index.html", 200, first)
    _reply(right, "/", 200, second)
    _reply(left, "/index.html", 404)


def test_PRPT_06(bench):
    """Refresh both service URL variables in the running container after a domain change."""
    _proxy(bench)
    first, second, marker = _domain(), _domain(), name()
    env = "      SERVICE_URL_WEB:\n      SERVICE_FQDN_WEB:\n"
    route, (web,) = service(bench, "services:\n" + _web("web", marker, env), "web")
    part = _part(bench, route, "web")
    bench.step = "Set a domain for the part that declares both variables"
    bench.api("PATCH", part, 200, {"url": f"http://{first}:8080"})
    web, = _restart(bench, route, web)
    bench.step = "Verify the original public domain works"
    _reply(first, "/", 200, marker)
    bench.step = "Change the part domain and restart the service"
    bench.api("PATCH", part, 200, {"url": f"http://{second}:8080"})
    web, = _restart(bench, route, web)
    bench.step = "Read the values that reached the container and check both hosts"
    values = dict(entry.split("=", 1) for entry in web["Config"]["Env"])
    check(values.get("SERVICE_FQDN_WEB") == second, "The container has a stale service FQDN")
    check(values.get("SERVICE_URL_WEB") == f"http://{second}", "The container has a stale service URL")
    _reply(second, "/", 200, marker)
    _withdrawn(first, web)


def test_PRPT_07(bench):
    """Withdraw a cleared service domain even when Compose declares its URL variable."""
    _proxy(bench)
    hostname, marker = _domain(), name()
    route, (web,) = service(bench, "services:\n" + _web("web", marker, "      SERVICE_URL_WEB:\n"), "web")
    part = _part(bench, route, "web")
    bench.step = "Publish a known domain before clearing it"
    bench.api("PATCH", part, 200, {"url": f"http://{hostname}:8080"})
    web, = _restart(bench, route, web)
    _reply(hostname, "/", 200, marker)

    bench.step = "Clear the domain and restart the service"
    bench.api("PATCH", part, 200, {"url": None})
    web, = _restart(bench, route, web)
    bench.step = "Check the cleared domain in the API and through the proxy"
    check(not bench.api("GET", part).get("fqdn"), "The Compose URL variable recreated a cleared domain")
    _withdrawn(hostname, web)


def test_PRPT_08(bench):
    """Apply and remove gzip and path-stripping middleware on service restart."""
    _proxy(bench)
    hostname, marker = _domain(), name()
    route, (web,) = service(bench, "services:\n" + _web("web", marker), "web")
    part = _part(bench, route, "web")
    bench.step = "Set a path route with stripping and compression disabled"
    bench.api("PATCH", part, 200, {"url": f"http://{hostname}:8080/probe",
                                    "is_gzip_enabled": False, "is_stripprefix_enabled": False})
    web, = _restart(bench, route, web)
    bench.step = "Turn on both middleware settings"
    bench.api("PATCH", part, 200, {"is_gzip_enabled": True, "is_stripprefix_enabled": True})
    web, = _restart(bench, route, web)
    bench.step = "Read a large response through the stripped path"
    docker("exec", web["Id"], "python", "-c", "open('/tmp/large.html','w').write('probe' * 1024)")
    _reply(hostname, "/probe/large.html", 200, "probe" * 1024, gzip=True)
    bench.step = "Disable both settings and check the regenerated proxy labels"
    bench.api("PATCH", part, 200, {"is_gzip_enabled": False, "is_stripprefix_enabled": False})
    web, = _restart(bench, route, web)
    labels = web["Config"]["Labels"]
    check(not any("-stripprefix" in key for key in labels), "The strip-prefix middleware remains configured")
    check(not any("gzip" in value for key, value in labels.items() if key.endswith(".middlewares")),
          "The router still uses gzip")
    _reply(hostname, "/probe/index.html", 404)


def test_PRPT_09(bench):
    """Replace a Compose part while keeping the old volume and the surviving part settings."""
    volume = "    volumes:\n      - saved:/probe\n"
    compose = ("services:\n" + _web("keep", name()) + _web("old", name(), "      OLD_ONLY: original\n" + volume)
               + _web("drop", name()))
    route, (keep, old, drop) = service(bench, compose + "volumes:\n  saved:\n", "keep", "old", "drop")
    part = _part(bench, route, "keep")
    old_part = _part(bench, route, "old")
    old_volume = next((item.get("Name") for item in old["Mounts"] if item["Destination"] == "/probe"), None)
    check(old_volume, "The original named volume is missing")
    marker = name()
    bench.step = "Set independent metadata and write data to the old named volume"
    bench.api("PATCH", part, 200, {"description": "Retained part", "exclude_from_status": True})
    bench.api("PATCH", old_part, 200, {"human_name": "Old part"})
    docker("exec", old["Id"], "sh", "-c", 'printf "%s" "$1" > /probe/check', "sh", marker)

    bench.step = "Rename the old part, remove the extra part and add a new one"
    updated = ("services:\n" + _web("keep", name())
               + _web("renamed", name(), "      RENAMED_ONLY: replacement\n" + volume)
               + _web("added", name()) + "volumes:\n  saved:\n")
    bench.api("PATCH", route, 200, {"docker_compose_raw": encoded(updated)})
    _restart(bench, route, keep)
    uuid = route.split("/")[1]
    renamed = running(bench, "renamed-" + uuid)
    running(bench, "added-" + uuid)
    bench.step = "Verify orphan removal, original volume data and surviving settings"
    check(inspect(old["Id"]) is None and inspect(drop["Id"]) is None, "An obsolete container survived")
    check(any(item.get("Name") == old_volume for item in renamed["Mounts"]), "The renamed part lost its named volume")
    check(docker("exec", renamed["Id"], "cat", "/probe/check") == marker, "The original volume lost its data")
    values = dict(entry.split("=", 1) for entry in renamed["Config"]["Env"])
    check(values.get("RENAMED_ONLY") == "replacement" and "OLD_ONLY" not in values,
          "The renamed container did not get its own Compose variables")
    saved = bench.api("GET", part)
    check(saved.get("description") == "Retained part" and saved.get("exclude_from_status") is True,
          "The Compose edit reset the surviving part settings")
    check(bench.api("GET", old_part).get("human_name") == "Old part", "The retired part lost its saved metadata")
    renamed_part = _part(bench, route, "renamed")
    check(bench.api("GET", renamed_part).get("human_name") != "Old part", "The renamed part adopted old metadata")
    _status(bench, route, "running")


def _storage(bench, route, part, **data):
    return bench.api("POST", route + "/storages", 201,
                     {"resource_uuid": part.rsplit("/", 1)[1]} | data)["uuid"]


def _file_equals(container, path, expected):
    try:
        return docker("exec", container, "cat", path) == expected
    except subprocess.CalledProcessError:
        return False


def test_PRPT_10(bench):
    """Replace the content of an API-managed service file in the running container."""
    route, (web,) = service(bench, "services:\n" + _web("web", name()), "web")
    part = _part(bench, route, "web")
    first, second = name(), "0"
    path = "/probe-file.txt"
    bench.step = "Add a file storage to the service part"
    storage = _storage(bench, route, part, type="file", mount_path=path, content=first)
    web, = _restart(bench, route, web)
    bench.step = "Verify the original file is mounted"
    wait(lambda: _file_equals(web["Id"], path, first), "the initial content in the mounted file", 45)

    bench.step = "Change file content through the API"
    bench.api("PATCH", route + "/storages", 200, {"uuid": storage, "type": "file", "content": second})
    web, = _restart(bench, route, web)
    bench.step = "Read the new content from the mounted file"
    wait(lambda: _file_equals(web["Id"], path, second), "the changed file content", 45)


def test_PRPT_11(bench):
    """Mount an API-added volume only on its selected part and remove the mount on deletion."""
    route, (web, worker) = service(bench, "services:\n" + _web("web", name()) + _web("worker", name()),
                                   "web", "worker")
    part = _part(bench, route, "worker")
    mount = "/probe-data"
    bench.step = "Add persistent storage to the worker"
    storage = _storage(bench, route, part, type="persistent", name=name(), mount_path=mount)
    web, worker = _restart(bench, route, web, worker)
    bench.step = "Check both containers for the API-managed mount"
    check(any(item["Destination"] == mount and item["Type"] == "volume" for item in worker["Mounts"]),
          "The selected part lacks its volume mount")
    check(not any(item["Destination"] == mount for item in web["Mounts"]), "The sibling inherited the volume")

    bench.step = "Delete the storage through the API"
    bench.api("DELETE", route + "/storages/" + storage)
    worker, = _restart(bench, route, worker)
    bench.step = "Check the deleted mount stayed out of the new container"
    check(not any(item["Destination"] == mount for item in worker["Mounts"]), "The deleted mount remains attached")


def _task(bench, route, command, **fields):
    bench.step = "Create a disabled scheduled task for manual execution"
    tasks = route + "/scheduled-tasks"
    row = bench.api("POST", tasks, 201, {"name": name(), "frequency": "@yearly", "enabled": False,
                                         "command": command} | fields)
    check(row.get("enabled") is False, "The manual task was saved as enabled")
    return tasks + "/" + row["uuid"]


def _executions(bench, task):
    rows = bench.api("GET", task + "/executions")
    return rows if isinstance(rows, list) else rows["executions"]


def _execute(bench, task, expected):
    bench.step = "Record previous executions and run the task on demand"
    previous = {row["uuid"] for row in _executions(bench, task)}
    bench.api("POST", task + "/execute", 200, {})
    bench.step = "Wait for the new execution before reading its outcome"

    def finished():
        return next((row for row in _executions(bench, task) if row["uuid"] not in previous
                     and row["status"] in ("success", "failed", "skipped") and row.get("finished_at")), None)

    row = wait(finished, "a finished scheduled-task execution", 90)
    check(row["status"] == expected, f"The execution did not report {expected}")
    return row


def test_PRPT_12(bench):
    """Run a disabled application task with shell syntax and use its edited command on the next run."""
    route, _, container = application(bench)
    task = _task(bench, route, """printf '%s' "it's a probe" | tr 'a-z' 'A-Z' && printf '%s' ' done'""")
    row = _execute(bench, task, "success")
    check((row.get("message") or "").strip() == "IT'S A PROBE done", "The shell pipeline output differs")

    bench.step = "Change the command of the disabled task"
    task_marker = name()
    bench.api("PATCH", task, 200, {"command": f"printf '%s' '{task_marker}' > /tmp/task-output && cat /tmp/task-output"})
    row = _execute(bench, task, "success")
    check((row.get("message") or "").strip() == task_marker, "The next execution returned stale command output")
    check(_file_equals(container["Id"], "/tmp/task-output", task_marker), "The edited task did not write its file")


def test_PRPT_13(bench):
    """Record a skipped execution when the scheduled service container does not exist."""
    server = host(bench)
    project = bench.project()
    bench.step = "Create a service without starting its container"
    saved = bench.api("POST", "services", 201, {"project_uuid": project, "server_uuid": server,
                                               "environment_name": "production", "name": name(),
                                               "docker_compose_raw": encoded("services:\n" + _web("web", name()))})
    route = "services/" + saved["uuid"]
    check(inspect("web-" + saved["uuid"]) is None, "The test service already has a container")
    task = _task(bench, route, "touch /tmp/task-output", container="web")
    row = _execute(bench, task, "skipped")
    check(row.get("message"), "The skipped execution lacks a reason")


def test_PRPT_14(bench):
    """Keep the output of a failed task in its failed execution record."""
    route, _ = service(bench, "services:\n" + _web("web", name()), "web")
    _status(bench, route, "running")
    marker = name()
    task = _task(bench, route, f"printf '%s' '{marker}'; exit 7", container="web")
    row = _execute(bench, task, "failed")
    check(marker in (row.get("message") or ""), "The failed execution lost its command output")


def test_PRPT_15(bench):
    """Fail a scheduled task that exceeds its saved timeout."""
    route, _ = service(bench, "services:\n" + _web("web", name()), "web")
    _status(bench, route, "running")
    task = _task(bench, route, "sleep 20 && printf 'finished'", container="web", timeout=5)
    row = _execute(bench, task, "failed")
    check(row.get("duration") is not None and float(row["duration"]) < 20,
          "The failed execution ran for the full command duration")


def test_PRPT_16(bench):
    """Apply the edited database image and keep its metadata across a whole-service restart."""
    route, (cache, web) = service(bench, "services:\n" + _cache() + _web("web", name()), "cache", "web")
    part = _part(bench, route, "cache", "databases")
    alternate = "redis:7.4.7"
    bench.step = "Set a different Redis image and database metadata"
    bench.api("PATCH", part, 200, {"image": alternate, "human_name": "Cache probe", "description": "Cache description"})
    _stop(bench, part, cache["Name"].lstrip("/"))
    cache = _start(bench, part, cache["Name"].lstrip("/"))
    bench.step = "Check the started database and its untouched sibling"
    check(cache["Config"]["Image"] == alternate, "The database start kept the previous image")
    _unchanged(web)
    cache, = _restart(bench, route, cache)
    bench.step = "Check the saved metadata and image after the service restart"
    saved = bench.api("GET", part)
    check(cache["Config"]["Image"] == alternate and saved.get("human_name") == "Cache probe"
          and saved.get("description") == "Cache description", "The service restart reverted database settings")
    bench.step = "Restore the original image and clear the database metadata"
    bench.api("PATCH", part, 200, {"image": REDIS, "human_name": None, "description": None})
    cache, = _restart(bench, route, cache)
    saved = bench.api("GET", part)
    check(cache["Config"]["Image"] == REDIS and not saved.get("human_name") and not saved.get("description"),
          "A replaced database image or cleared field remained")


def test_PRPT_17(bench):
    """Do not run a scheduled task in another container when its own container is stopped."""
    route, (web, worker) = service(bench, "services:\n" + _web("web", name()) + _web("worker", name()),
                                   "web", "worker")
    _status(bench, _part(bench, route, "web"), "running")
    task = _task(bench, route, "touch /tmp/worker-only", container="worker")
    _stop(bench, _part(bench, route, "worker"), worker["Name"].lstrip("/"))
    bench.step = "Run the worker task while only the web container runs"
    bench.api("POST", task + "/execute", 200, {})
    wait(lambda: any(row["status"] not in ("queued", "pending", "running") for row in _executions(bench, task)),
         "a finished task execution", 90)
    bench.step = "Check that the web container did not run the worker task"
    check(docker("exec", web["Id"], "sh", "-c", "test -e /tmp/worker-only && echo yes || true") != "yes",
          "The worker task ran in the web container")
