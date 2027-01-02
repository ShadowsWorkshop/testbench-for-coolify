"""Verify that saved settings take effect in the running container."""

import base64
import binascii
import json
from time import monotonic

from ..bench import check, wait
from ..deployment import encoded, queue
from ..running import host, inspect
from .test_applications import _app
from .test_builds import docker_checked, from_repo, repository
from .test_services import service
from .test_static_sites import _rows

NGINX = "nginx:1.29.4-alpine"
ACTIVE = ("queued", "pending", "in_progress")
HEALTH = {
    "health_check_enabled": True, "health_check_type": "http",
    "health_check_host": "127.0.0.1", "health_check_method": "GET",
    "health_check_path": "/index.html", "health_check_port": "80",
    "health_check_interval": 1, "health_check_timeout": 2,
    "health_check_retries": 4, "health_check_start_period": 0,
}


def _remaining(deadline, limit):
    return max(0, min(deadline - monotonic(), limit))


def _deploy(bench, app, deadline):
    uuid = queue(bench, app)
    bench.step = "Wait for the deployment to finish"

    def terminal():
        row = bench.api("GET", "deployments/" + uuid)
        return row if row["status"] not in ACTIVE else None

    return wait(terminal, "a completed deployment", _remaining(deadline, 39))


def _container(app, deadline, previous=None):
    def current():
        rows = _rows(app)
        return rows[0] if len(rows) == 1 and rows[0]["Id"] != previous else None

    return wait(current, "one running container for the deployment", _remaining(deadline, 8))


def _health_test(row):
    test = (row["Config"].get("Healthcheck") or {}).get("Test", [])
    check(len(test) == 2 and test[0] == "CMD-SHELL", "Docker has no HTTP health check")
    return test[1]


def _grace_command(seconds):
    return json.dumps([
        "sh", "-c",
        f"trap 'sleep {seconds}; echo finished > /probe/shutdown; exit 0' TERM; "
        "touch /tmp/grace-ready; while :; do sleep 0.1; done",
    ])


def _running_parts(uuid, parts, previous):
    rows = {}
    for part in parts:
        row = inspect(f"{part}-{uuid}")
        if not row or not row["State"]["Running"] or row["Id"] == previous.get(part):
            return None
        rows[part] = row
    return rows


def _shutdown_marker(row):
    return docker_checked("Could not read the shutdown marker", "exec", row["Id"],
                          "sh", "-c", "if test -f /probe/shutdown; then echo finished; fi") == "finished"


def test_PRPF_91(bench):
    """Use a health check path entered without a leading slash."""
    # Go: backend/internal/application/request_rules.go:93 accepts it;
    # backend/internal/deploy/healthcheck.go:58-63 appends it straight after the port.
    # PHP: bootstrap/helpers/api.php:437 accepts it; app/Jobs/ApplicationDeploymentJob.php:6437-6441 joins it.
    deadline = monotonic() + 94
    host(bench)
    image, tag = NGINX.split(":")
    route = _app(bench, docker_registry_image_name=image, docker_registry_image_tag=tag, ports_exposes="80")
    app = route.split("/")[1]
    bench.api("PATCH", route, 200, HEALTH)
    check(_deploy(bench, app, deadline)["status"] == "finished", "The absolute-path control deployment failed")
    old = _container(app, deadline)
    check(":80/index.html" in _health_test(old) and old["State"].get("Health", {}).get("Status") == "healthy",
          "The absolute-path control did not pass its installed health check")

    bench.step = "Save the same health path without its leading slash"
    reply = bench.http.patch(route, json={"health_check_path": "index.html"})
    if reply.status_code == 422:
        check("health_check_path" in reply.json().get("errors", {}),
              "The validation response did not identify the health check path")
        return
    check(reply.status_code == 200, f"The path update returned HTTP {reply.status_code}")
    saved = bench.api("GET", route).get("health_check_path")
    check(saved in ("index.html", "/index.html"), "The API did not keep the health check path")
    result = _deploy(bench, app, deadline)
    bench.step = "Verify health with the saved path"
    if result["status"] != "finished":
        logs = str(result.get("logs") or "").lower()
        health_failure = result["status"] == "failed" and any(
            evidence in logs for evidence in ("not healthy", "is unhealthy", "health check failed", "healthcheck failed")
        )
        check(False, "Coolify saved the path without a slash, then the replacement failed its health check"
              if health_failure else "The changed deployment did not finish and no health-check outcome was identified")
    new = _container(app, deadline, old["Id"])
    check(":80/index.html" in _health_test(new), "Docker did not use the saved path as an HTTP path")


def test_PRPF_92(bench):
    """Honor each service part's saved stop grace period on a whole-service restart."""
    # Go: backend/internal/jobs/deploysvc/start.go:345-355 calls stopping/service_part.go:85-96.
    # PHP: app/Actions/Service/StartService.php:147 calls app/Actions/Service/StopService.php:95-112.
    deadline = monotonic() + 94
    host(bench)
    command = _grace_command(4)
    settings = {"short": 2, "normal": 8}
    compose = "services:\n" + "".join(f"""  {part}:
    image: {NGINX}
    command: {command}
    stop_signal: SIGTERM
    stop_grace_period: {seconds}s
    volumes:
      - {part}_probe:/probe
""" for part, seconds in settings.items()) + "volumes:\n  short_probe:\n  normal_probe:\n"
    route, _ = service(bench, compose)
    uuid = route.split("/")[1]
    saved = bench.api("GET", route).get("docker_compose_raw") or ""
    if "stop_grace_period" not in saved:
        try:
            saved = base64.b64decode(saved, validate=True).decode()
        except (binascii.Error, UnicodeError):
            saved = ""
    check(all(f"stop_grace_period: {seconds}s" in saved for seconds in settings.values()),
          "The service API did not show both saved grace periods")
    bench.api("POST", route + "/start", 200, {})

    def running(previous):
        return _running_parts(uuid, settings, previous)

    bench.step = "Verify both saved timeouts in the initial Docker containers"
    before = wait(lambda: running({}), "both initial service containers", _remaining(deadline, 32))
    for part, seconds in settings.items():
        actual = before[part]["Config"]
        check(actual.get("StopTimeout") == seconds, "Docker did not record the saved stop timeout")
        check(actual.get("StopSignal") == "SIGTERM", "Docker did not use the fixture shutdown signal")
        docker_checked("The fixture shutdown handler was not ready",
                       "exec", before[part]["Id"], "test", "-f", "/tmp/grace-ready")
    wait(lambda: bench.api("GET", route).get("status", "").startswith("running"),
         "running service status", _remaining(deadline, 15))

    bench.step = "Restart the whole service and inspect the shutdown markers"
    bench.api("POST", route + "/restart", 200, {})
    ids = {part: row["Id"] for part, row in before.items()}
    after = wait(lambda: running(ids), "both replacement service containers", _remaining(deadline, 35))
    check(_shutdown_marker(after["normal"]), "The four-second shutdown did not finish within the eight-second control")
    check(not _shutdown_marker(after["short"]), "The four-second shutdown finished despite the saved two-second stop grace period")


def test_PRPF_93(bench):
    """Use the saved health check port on a static site that listens on two ports."""
    # Go: backend/internal/deploy/healthcheck.go:34-44 unconditionally sets port 80 for static sites.
    # PHP: app/Jobs/ApplicationDeploymentJob.php:6420-6430 does the same.
    deadline = monotonic() + 94
    config = """server {
    listen 80;
    listen 8081;
    location / { return 200 "fixture-ready"; }
}
"""
    with repository(bench, {"index.html": "fixture"}) as url:
        route = from_repo(bench, url, "static", 80, static_image="nginx:alpine")
        app = route.split("/")[1]
        bench.api("PATCH", route, 200, HEALTH | {"custom_nginx_configuration": encoded(config)})
        check(_deploy(bench, app, deadline)["status"] == "finished", "The default-port control deployment failed")
        old = _container(app, deadline)
        check(":80/index.html" in _health_test(old) and old["State"].get("Health", {}).get("Status") == "healthy",
              "The default health check did not work on port 80")
        check(docker_checked("The second health endpoint did not respond", "exec", old["Id"],
                             "wget", "-qO-", "http://127.0.0.1:8081/index.html") == "fixture-ready",
              "The second health endpoint returned the wrong content")

        bench.step = "Save the static site's health check on its second listening port"
        bench.api("PATCH", route, 200, {"health_check_port": "8081"})
        check(str(bench.api("GET", route).get("health_check_port")) == "8081",
              "The API did not show the saved health check port")
        check(_deploy(bench, app, deadline)["status"] == "finished", "The edited static site did not deploy")
        new = _container(app, deadline, old["Id"])
        bench.step = "Compare the saved health port with Docker inspect"
        installed = _health_test(new)
        check(":8081/index.html" in installed,
              "The API showed port 8081, but Docker still checks port 80" if ":80/index.html" in installed
              else "Docker did not use the saved static-site health check port")


def _start_grace_service(bench, durations, grace, seconds, deadline):
    host(bench)
    compose = "services:\n" + "".join(f"""  {part}:
    image: {NGINX}
    command: {_grace_command(duration)}
    stop_signal: SIGTERM
    stop_grace_period: {grace}
    volumes:
      - {part}_probe:/probe
""" for part, duration in durations.items())
    compose += "volumes:\n" + "".join(f"  {part}_probe:\n" for part in durations)
    route, _ = service(bench, compose)
    uuid = route.split("/")[1]
    bench.api("POST", route + "/start", 200, {})
    bench.step = "Check the saved timeout in the running parts"
    rows = wait(lambda: _running_parts(uuid, durations, {}), "the initial service parts",
                _remaining(deadline, 35))
    for row in rows.values():
        actual = row["Config"].get("StopTimeout")
        observed = str(actual) if isinstance(actual, int) else "missing"
        check(actual == seconds, f"Stop timeout expected {seconds}s, actual {observed}.")
    for row in rows.values():
        docker_checked("The shutdown handler was not ready", "exec", row["Id"], "test", "-f", "/tmp/grace-ready")
    return route, rows


def _restart_grace_service(bench, route, previous, deadline):
    bench.step = "Restart the whole service and read the shutdown markers"
    wait(lambda: bench.api("GET", route).get("status", "").startswith("running"),
         "the running service", _remaining(deadline, 18))
    bench.api("POST", route + "/restart", 200, {})
    uuid = route.split("/")[1]
    ids = {part: row["Id"] for part, row in previous.items()}
    return wait(lambda: _running_parts(uuid, previous, ids), "the replacement service parts",
                _remaining(deadline, 52))


def test_PRPF_94(bench):
    """Let a 35-second shutdown finish within a saved 60-second grace period."""
    # PHP: app/Actions/Service/StopService.php:95-112.
    # Go: backend/internal/stopping/service_part.go:85-96.
    deadline = monotonic() + 104
    route, before = _start_grace_service(bench, {"slow": 35, "control": 4}, "1m", 60, deadline)
    after = _restart_grace_service(bench, route, before, deadline)
    control = _shutdown_marker(after["control"])
    slow = _shutdown_marker(after["slow"])
    check(control and slow, f"60s grace. 4s marker {'present' if control else 'missing'}. "
                           f"35s marker {'present' if slow else 'missing'}.")


def test_PRPF_95(bench):
    """Keep a saved 30-second grace period when restarting six service parts."""
    # PHP: app/Actions/Service/StopService.php:95-112.
    # Go: backend/internal/stopping/service_part.go:85-96.
    deadline = monotonic() + 104
    durations = {"slow": 15} | {f"fast{number}": 0 for number in range(1, 6)}
    route, before = _start_grace_service(bench, durations, "30s", 30, deadline)
    slow = before["slow"]
    bench.step = "Stop the slow part with Docker's saved timeout as a control"
    docker_checked("Could not reset the fixture readiness marker", "exec", slow["Id"], "rm", "-f", "/tmp/grace-ready")
    docker_checked("30s control stop failed", "stop", slow["Id"])
    docker_checked("30s control start failed", "start", slow["Id"])
    check(_shutdown_marker(slow), "30s grace. Control 15s marker missing.")
    docker_checked("Could not reset the control marker", "exec", slow["Id"], "rm", "-f", "/probe/shutdown")
    check(not _shutdown_marker(slow), "15s marker still present after the control reset.")
    wait(lambda: docker_checked("Could not read fixture readiness", "exec", slow["Id"], "sh", "-c",
                                "if test -f /tmp/grace-ready; then echo ready; fi") == "ready",
         "the restarted shutdown handler", _remaining(deadline, 5))
    after = _restart_grace_service(bench, route, before, deadline)
    check(_shutdown_marker(after["slow"]), "30s grace. Control 15s marker present. Whole-service 15s marker missing.")
