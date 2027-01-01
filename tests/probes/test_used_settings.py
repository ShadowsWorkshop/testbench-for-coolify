"""Compare saved settings with the behavior of the container or task."""

import subprocess
from types import SimpleNamespace

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import queue
from ..running import host, inspect
from .test_applications import _setting
from .test_builds import repository
from .test_compose_apps import COMPOSE, register
from .test_schedules import _finished, _history, _task

NGINX = "nginx:1.29.4-alpine"
ACTIVE = ("queued", "pending", "in_progress")
HEALTH = {
    "health_check_enabled": True, "health_check_type": "http",
    "health_check_host": "127.0.0.1", "health_check_port": "80",
    "health_check_path": "/index.html", "health_check_method": "GET",
    "health_check_interval": 2, "health_check_timeout": 2,
    "health_check_retries": 3, "health_check_start_period": 1,
}


def _image_app(bench):
    server = host(bench)
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    image, tag = NGINX.split(":")
    bench.step = "Register the fixture image"
    uuid = bench.api("POST", "applications/dockerimage", 201, {
        "name": name(), "project_uuid": project, "environment_uuid": environment,
        "server_uuid": server, "docker_registry_image_name": image,
        "docker_registry_image_tag": tag, "ports_exposes": "80",
        "autogenerate_domain": False,
    })["uuid"]
    return "applications/" + uuid


def _save(bench, route, **fields):
    bench.step = "Save settings and read them back from the API"
    bench.api("PATCH", route, 200, fields)
    saved = bench.api("GET", route)
    for field, value in fields.items():
        actual = _setting(saved, field)
        if field == "health_check_port":
            actual = str(actual)
        check(actual == value, f"The API did not keep {field}")


def _deploy(bench, route, *, restart=False):
    app = route.split("/")[1]
    deployment = queue(bench, app, restart=restart)
    bench.step = "Wait for the deployment result"

    def finished():
        row = bench.api("GET", "deployments/" + deployment)
        return row if row["status"] not in ACTIVE else None

    return wait(finished, "a completed application deployment", 80)


def _parts(bench, route, *parts, previous=None):
    app = route.split("/")[1]
    bench.step = "Inspect the running containers"

    def deployed():
        ids = docker("ps", "-q", "--filter", f"label=coolify.applicationUuid={app}").splitlines()
        rows = [row for cid in ids if (row := inspect(cid)) and row["Id"] != previous]
        if not parts:
            return rows[0] if len(rows) == 1 else None
        by_part = {row["Config"]["Labels"].get("com.docker.compose.service"): row for row in rows}
        return by_part if all(part in by_part for part in parts) else None

    return wait(deployed, "the running fixture containers", 15)


def _exec(container, *args):
    try:
        return docker("exec", container, *args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The fixture container command failed") from None


def _run_task(bench, task):
    bench.step = "Run the saved task and wait for its result"
    bench.api("POST", task + "/execute", 200, {})
    return wait(lambda: next(iter(_finished(_history(bench, task))), None),
                "a completed scheduled task execution", 35)


def _health_baseline(bench, route, **extra):
    _save(bench, route, **(HEALTH | extra))
    result = _deploy(bench, route)
    check(result["status"] == "finished", "The GET health-check baseline deployment failed")
    row = _parts(bench, route)
    check(row["State"].get("Health", {}).get("Status") == "healthy",
          "The GET health-check baseline was not healthy")
    return row


def _expect_health_rejection(bench, route, old, reason):
    result = _deploy(bench, route, restart=True)
    bench.step = "Check that the configured health check rejects the response"
    if result["status"] == "finished":
        row = _parts(bench, route, previous=old["Id"])
        state = row["State"].get("Health", {}).get("Status")
        status = state if state in ("healthy", "starting") else "no health result"
        check(state == "unhealthy", f"Expected an unhealthy replacement. Docker reported {status}. {reason}")
        return
    logs = str(result.get("logs") or "").lower()
    check(result["status"] == "failed" and any(
        word in logs for word in ("new container is unhealthy", "health check failed", "healthcheck failed")
    ), "The restart did not finish and its logs do not identify a failed health check")


def test_PRPF_65(bench):
    """Run a task by Compose service name after adding a container name prefix."""
    # Go: backend/internal/compose/application.go:167-180,334 names the container with the prefix.
    # backend/internal/jobs/backups/task.go:218-223,422-427 matches service names using the UUID.
    # PHP: bootstrap/helpers/parsers.php:1927-1931 names the container with the same prefix.
    # bootstrap/helpers/docker.php:336-339 and app/Jobs/ScheduledTaskJob.php:207-214 match by UUID.
    prefix = name()
    compose = f"services:\n  web:\n    image: {NGINX}\n  worker:\n    image: {NGINX}\n"
    with repository(bench, {COMPOSE: compose}) as (url, _):
        app = register(bench, SimpleNamespace(url=url))
        route = "applications/" + app
        _save(bench, route, custom_container_name_prefix=prefix)
        check(_deploy(bench, route)["status"] == "finished", "The Compose deployment failed")
    rows = _parts(bench, route, "worker", "web")
    worker = rows["worker"]["Name"].lstrip("/")
    check(worker.startswith("worker-" + prefix + "-"), "Docker did not use the saved container prefix")
    marker = "/tmp/bench-selected-worker"
    logical = _task(bench, route, "touch " + marker, "@yearly", container="worker", enabled=False)
    outcome = _run_task(bench, logical)
    wrote_worker = _exec(rows["worker"]["Id"], "sh", "-c", f"test ! -f {marker} || echo yes") == "yes"
    wrote_web = _exec(rows["web"]["Id"], "sh", "-c", f"test ! -f {marker} || echo yes") == "yes"
    if outcome["status"] == "failed" and not wrote_worker and not wrote_web:
        physical = _task(bench, route, "touch " + marker, "@yearly", container=worker, enabled=False)
        exact = _run_task(bench, physical)
        check(exact["status"] == "success", "Both the Compose service name and Docker container name failed")
        check(_exec(rows["worker"]["Id"], "sh", "-c", f"test ! -f {marker} || echo yes") == "yes",
              "The task with the Docker container name did not write in the worker")
        raise CheckFailed("The saved Compose service name failed. The Docker container name worked")
    check(outcome["status"] == "success" and wrote_worker and not wrote_web,
          "Expected the task to run only in the chosen Compose service")


def test_PRPF_66(bench):
    """Do not count a successful GET as a successful POST health check."""
    # Go: backend/internal/deploy/healthcheck.go:65-77. PHP: app/Jobs/ApplicationDeploymentJob.php:6459.
    route = _image_app(bench)
    old = _health_baseline(bench, route)
    bench.step = "Verify that the healthy endpoint refuses POST"
    raw = _exec(old["Id"], "sh", "-c",
                "printf 'POST /index.html HTTP/1.0\\r\\nContent-Length: 0\\r\\n\\r\\n' "
                "| busybox nc -w 4 127.0.0.1 80 | head -n 1")
    check(raw.split()[1:2] == ["405"], "The fixture did not return HTTP 405 for POST")
    _save(bench, route, health_check_method="POST")
    _expect_health_rejection(bench, route, old, "The selected POST method returned HTTP 405.")


def test_PRPF_67(bench):
    """Use all the saved expected response text, including multibyte letters."""
    # Go: backend/internal/apiwrite/rules.go:56 counts characters, deployment healthcheck.go:115 counts bytes.
    # PHP: bootstrap/helpers/api.php:447 validates max:255; app/Jobs/ApplicationDeploymentJob.php:6506 uses strlen.
    route = _image_app(bench)
    old = _health_baseline(bench, route, health_check_response_text="Welcome to nginx!")
    configured = "é" * 140
    _save(bench, route, health_check_response_text=configured)
    _expect_health_rejection(bench, route, old, "The response body does not contain the saved text.")


def test_PRPF_68(bench):
    """Reject an application-wide memory limit if Compose supplies the effective limit."""
    # Go: backend/handlers/api/applications/fields.go:30 accepts the field; internal/deploy/compose.go:68-91 uses Compose.
    # PHP: ApplicationsController.php:4090 accepts the field; ApplicationDeploymentJob.php:1021-1035 uses Compose.
    compose = f"services:\n  web:\n    image: {NGINX}\n    mem_limit: 96m\n"
    with repository(bench, {COMPOSE: compose}) as (url, _):
        app = register(bench, SimpleNamespace(url=url))
        route = "applications/" + app
        bench.step = "Set an application memory limit through the API"
        response = bench.http.patch(route, json={"limits_memory": "64m"})
        if response.status_code in (400, 422):
            return
        check(response.status_code == 200, "The memory limit update returned an unexpected HTTP status")
        check(_setting(bench.api("GET", route), "limits_memory") == "64m",
              "The API accepted the memory limit but did not save it")
        previous = None
        for restart in (False, True):
            phase = "restart" if restart else "deployment"
            check(_deploy(bench, route, restart=restart)["status"] == "finished", f"The Compose {phase} failed")
            row = _parts(bench, route, "web", previous=previous)["web"]
            previous = row["Id"]
            bench.step = f"Compare Docker's memory limit with the saved limit after {phase}"
            actual = row["HostConfig"]["Memory"]
            check(actual == 64 * 1024 ** 2,
                  f"Expected the saved 64 MiB limit. Docker applied {actual // (1024 ** 2)} MiB.")


def test_PRPF_69(bench):
    """Keep a quoted argument together across a continued line in a direct task."""
    # Both skip backslash-newline outside quotes only. Go: task.go:297-307. PHP: ScheduledTask.php:174-190.
    route = _image_app(bench)
    _save(bench, route, health_check_enabled=False)
    check(_deploy(bench, route)["status"] == "finished", "The application deployment failed")
    command = 'busybox printf "%s" "release ' + "\\" + "\n" + 'notes"'
    task = _task(bench, route, command, "@yearly", use_shell=False, enabled=False)
    result = _run_task(bench, task)
    bench.step = "Check the output of the quoted argument"
    check(result["status"] == "success", "The direct execution of the quoted argument failed")
    output = (result.get("message") or "").strip()
    check(output != "release " + "\\" + "\n" + "notes",
          "Expected one continued argument. The output kept a backslash and a line break")
    check(output == "release notes", "The execution did not return the expected quoted argument")
