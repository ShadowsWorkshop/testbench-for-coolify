"""Check which Compose service values reach the running containers after edits."""

from ..bench import check, name, wait
from ..deployment import encoded
from ..running import host, inspect, service
from .test_running_parts import _part
from .test_running_services import environment, save, web


def _edit(bench, route, compose):
    bench.step = "Save the changed service Compose file"
    bench.api("PATCH", route, 200, {"docker_compose_raw": encoded(compose)})


def _env_row(bench, route, key):
    return next((row for row in bench.api("GET", route + "/envs") if row["key"] == key), None)


def _delete(bench, route, key):
    bench.step = "Delete the saved input and read it back"
    row = _env_row(bench, route, key)
    check(row, "The saved test input was missing before deletion")
    bench.api("DELETE", f"{route}/envs/{row['uuid']}")
    check(_env_row(bench, route, key) is None, "The deleted test input is still saved")


def _restart_request(bench, route):
    bench.step = "Wait until the service is ready to restart"
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "a running service status", 35)
    bench.step = "Restart the service"
    return bench.http.post(route + "/restart", json={})


def _new(row):
    candidate = inspect(row["Name"].lstrip("/"))
    if candidate and candidate["Id"] != row["Id"] and candidate["State"]["Running"]:
        return candidate
    return None


def _restart(bench, route, row):
    reply = _restart_request(bench, route)
    check(reply.status_code == 200, f"Service restart returned HTTP {reply.status_code}")
    bench.step = "Read the replacement container"
    return wait(lambda: _new(row), "a running replacement container", 30)


def test_PRRT_83(bench):
    """Reject a restart when the user deletes a required Compose input."""
    compose = "services:\n" + web("      PROBE_RESULT: ${PROBE_INPUT:?enter a value}\n")
    server = host(bench)
    bench.step = "Create a stopped service and set its required input"
    uuid = bench.api("POST", "services", 201, {
        "project_uuid": bench.project(), "environment_name": "production", "server_uuid": server,
        "name": name(), "docker_compose_raw": encoded(compose),
    })["uuid"]
    route = "services/" + uuid
    save(bench, route, "PROBE_INPUT", "supplied")
    bench.api("POST", route + "/start", 200, {})
    bench.step = "Check that the first service start uses the supplied input"

    def running_original():
        row = inspect("web-" + uuid)
        return row if row and row["State"]["Running"] else None

    original = wait(running_original, "the initial service container", 30)
    check(environment(original).get("PROBE_RESULT") == "supplied", "The initial container did not get the saved input")
    _delete(bench, route, "PROBE_INPUT")

    reply = _restart_request(bench, route)
    if reply.status_code in {400, 422}:
        check("required" in reply.text.lower() or "enter a value" in reply.text.lower(),
              "Restart refused the request without identifying a required value")
        check(_new(original) is None, "Restart refused the request but started a replacement")
        return
    check(reply.status_code == 200, f"Restart returned HTTP {reply.status_code}")
    activity = reply.json().get("activity_id")
    check(activity, "Restart returned no activity ID")
    endpoint = f"{route}/activities/{activity}"
    bench.step = "Check whether the restart rejects the missing input"

    def terminal():
        row = _new(original)
        if row:
            return "used error text" if environment(row).get("PROBE_RESULT") == "enter a value" else "started"
        state = bench.api("GET", endpoint)["status"]
        return state if state in {"failed", "error", "finished", "success", "succeeded"} else None

    result = wait(terminal, "a final restart status or a running replacement", 30)
    check(result in {"failed", "error"}, f"Restart accepted the missing required input. Outcome: {result}")


def test_PRRT_84(bench):
    """Generate a newly added template-style key and keep the existing generated key."""
    base = "      PROBE_EXISTING: ${SERVICE_BASE64_EXISTING}\n"
    route, (old,) = service(bench, "services:\n" + web(base), "web")
    original = environment(old).get("PROBE_EXISTING")
    check(original, "The initial generated key is missing")
    # The New API template uses this exact generated key in its environment.
    _edit(bench, route, "services:\n" + web(base + "      SESSION_SECRET: ${SERVICE_BASE64_64_SESSION_SECRET}\n"))
    row = _restart(bench, route, old)
    bench.step = "Check the existing and newly requested keys without logging their values"
    values = environment(row)
    check(values.get("PROBE_EXISTING") == original, "The unchanged generated key was replaced")
    check(len(values.get("SESSION_SECRET", "")) == 64,
          "The replacement container did not receive the requested 64-character session key")


def test_PRRT_85(bench):
    """Keep a generated URL valid when its service domain has a path and an upstream port."""
    compose = "services:\n" + web("      SERVICE_URL_WEB_8080: /probe\n"
                                  "      PROBE_URL: ${SERVICE_URL_WEB_8080}\n")
    route, (old,) = service(bench, compose, "web")
    hostname = name() + ".127.0.0.1.sslip.io"
    part = _part(bench, route, "web")
    bench.step = "Change the web part to a new domain with a path and port"
    bench.api("PATCH", part, 200, {"url": f"http://{hostname}:8080/probe"})
    row = _restart(bench, route, old)
    bench.step = "Check the URL that the replacement container reads"
    url = environment(row).get("PROBE_URL")
    check(url == f"http://{hostname}:8080/probe",
          "The service URL appended the port after the path" if url and url.endswith("/probe:8080")
          else "The service URL did not match the new host, port and path")


def test_PRRT_86(bench):
    """Use a changed Compose default when the user has never set the variable."""
    def compose(default):
        return "services:\n" + web(f"      PROBE_RESULT: ${{PROBE_INPUT:-{default}}}\n"
                                   "      PROBE_BARE: ${PROBE_INPUT}\n")

    route, (old,) = service(bench, compose("first"), "web")
    check(environment(old).get("PROBE_RESULT") == "first", "The first Compose default did not reach the container")
    _edit(bench, route, compose("second"))
    row = _restart(bench, route, old)
    bench.step = "Check the default in the replacement container"
    value = environment(row).get("PROBE_RESULT")
    check(value == "second", "The container kept the old Compose default" if value == "first"
          else "The container did not receive the changed Compose default")
