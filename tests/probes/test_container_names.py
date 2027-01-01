"""Verify that Coolify actions use the selected Compose container."""

import json
from types import SimpleNamespace

from ..bench import check, name, wait
from ..deployment import queue
from ..running import host, inspect
from .test_builds import docker_checked, repository
from .test_compose_apps import COMPOSE, register
from .test_services import service

IMAGE = "nginx:1.29.4-alpine"
ACTIVE = ("queued", "pending", "in_progress")


def _compose_app(bench, url):
    return register(bench, SimpleNamespace(url=url))


def _deploy(bench, app):
    deployment = queue(bench, app)
    bench.step = "Wait for the Compose deployment"

    def finished():
        row = bench.api("GET", "deployments/" + deployment)
        return row if row["status"] not in ACTIVE else None

    return deployment, wait(finished, "the terminal deployment status", 75)


def _app_parts(app):
    ids = docker_checked("Could not list the running fixture containers",
                         "ps", "-q", "--filter", f"label=coolify.applicationUuid={app}")
    parts = {}
    for container in ids.splitlines():
        row = inspect(container)
        if row and row["State"]["Running"]:
            key = row["Config"]["Labels"].get("com.docker.compose.service")
            parts[key] = row
    return parts


def _has_marker(row, path):
    return docker_checked("Could not check the fixture marker", "exec", row["Id"],
                          "sh", "-c", f"if test -f {path}; then echo present; fi") == "present"


def test_PRPF_70(bench):
    """Run a post-deployment command on the named service when containers have a prefix."""
    # Go: backend/internal/compose/application.go:167-180,334 generates the custom name;
    # backend/internal/deploy/commands.go:51-59 still matches by UUID.
    # PHP: bootstrap/helpers/parsers.php:1927-1931 names the container;
    # app/Jobs/ApplicationDeploymentJob.php:8134-8145 calls bootstrap/helpers/docker.php:336-339.
    prefix = name()
    marker = "/tmp/post-deployment-marker"
    compose = f"services:\n  web:\n    image: {IMAGE}\n  web-admin:\n    image: {IMAGE}\n"
    with repository(bench, {COMPOSE: compose}) as url:
        app = _compose_app(bench, url)
        bench.step = "Save a container prefix and a post-deployment command for web"
        bench.api("PATCH", "applications/" + app, 200, {
            "custom_container_name_prefix": prefix,
            "post_deployment_command_container": "web",
            "post_deployment_command": "touch " + marker,
        })
        deployment, result = _deploy(bench, app)
        check(result["status"] == "finished", "The prefixed Compose fixture did not deploy")

    bench.step = "Check that the hook ran only in the selected container"

    def hook_result():
        parts = _app_parts(app)
        if not {"web", "web-admin"}.issubset(parts):
            return None
        check(parts["web"]["Name"].startswith("/web-" + prefix + "-"),
              "Docker did not use the saved prefix for web")
        check(not _has_marker(parts["web-admin"], marker), "The hook ran in web-admin instead of web")
        if _has_marker(parts["web"], marker):
            return True
        logs = str(bench.api("GET", "deployments/" + deployment).get("logs") or "").lower()
        check("post-deployment command: container 'web' not found" not in logs,
              "The post-deployment command could not find web even though Docker was running it")
        return None

    wait(hook_result, "the hook marker in web", 30)


def test_PRPF_71(bench):
    """Read service logs with the Compose name shown in the API."""
    # Go: backend/internal/compose/labels.go:354 slugs the name.
    # backend/handlers/api/services/logs.go:52,77 uses the unslugged selector.
    # PHP: bootstrap/helpers/docker.php:876 slugs it, and :458-466 compares it as-is.
    # app/Http/Controllers/Api/ServicesController.php:1022-1036 passes the original name.
    normal, selected = "web", "Jobs_Worker"
    markers = {normal: "fixture-web-log", selected: "fixture-worker-log"}
    compose = "services:\n"
    for part, marker in markers.items():
        command = json.dumps(["sh", "-c", f'echo {marker}; exec nginx -g "daemon off;"'])
        compose += f"  {part}:\n    image: {IMAGE}\n    command: {command}\n"
    host(bench)
    route, _ = service(bench, compose)
    bench.step = "Find both Compose names in the service API"
    parts = {row["name"]: row["uuid"] for row in bench.api("GET", route + "/applications")}
    check({normal, selected}.issubset(parts), "The API did not keep both Compose service names")
    bench.api("POST", route + "/start", 200, {})
    uuid = route.split("/")[1]

    def started():
        ids = docker_checked("Could not list the running service containers", "ps", "-q",
                             "--filter", f"label=coolify.serviceUuid={uuid}").splitlines()
        return len(ids) == 2 and all(any(
            marker in docker_checked("Could not read the fixture marker", "logs", "--tail", "30", container)
            for container in ids
        ) for marker in markers.values())

    bench.step = "Verify that both fixtures wrote different log markers"
    wait(started, "two running parts with known log output", 75)
    bench.step = "Read the plain-name logs as a control"
    control = bench.api("GET", route + "/logs?sub_service_name=web&lines=30")["logs"]
    check(markers[normal] in control and markers[selected] not in control,
          "The plain-name lookup did not return the web logs")
    bench.step = "Read the selected part's logs by UUID"
    exact = bench.api("GET", f"{route}/applications/{parts[selected]}/logs?lines=30")["logs"]
    check(markers[selected] in exact, "The part UUID did not return the selected container logs")
    bench.step = "Read the same logs by the advertised Compose name"
    response = bench.http.get(route + "/logs", params={"sub_service_name": selected, "lines": 30})
    check(response.status_code == 200,
          f"Expected logs for Jobs_Worker. The name lookup returned HTTP {response.status_code}")
    logs = response.json().get("logs", "")
    check(markers[selected] in logs and markers[normal] not in logs,
          "The lookup returned logs from a different container")


def test_PRPF_72(bench):
    """Do not run a pre-deployment command in web-admin when its target web is absent."""
    # Go: backend/internal/deploy/commands.go:39-41 ignores the requested name for a sole container.
    # PHP: app/Jobs/ApplicationDeploymentJob.php:8114-8121 does the same.
    marker = "/probe/pre-deployment-marker"
    compose = f"""services:
  web:
    image: {IMAGE}
  web-admin:
    image: {IMAGE}
    volumes:
      - probe_data:/probe
volumes:
  probe_data:
"""
    with repository(bench, {COMPOSE: compose}) as url:
        app = _compose_app(bench, url)
        _, baseline = _deploy(bench, app)
        check(baseline["status"] == "finished", "The two-part fixture did not deploy")

        def both_parts():
            parts = _app_parts(app)
            return parts if {"web", "web-admin"}.issubset(parts) else None

        parts = wait(both_parts, "both running Compose containers", 15)
        bench.step = "Remove only the web fixture container"
        docker_checked("Could not remove the web fixture", "rm", "-f", parts["web"]["Id"])
        check(set(_app_parts(app)) == {"web-admin"}, "Expected only web-admin before redeploying")
        check(not _has_marker(parts["web-admin"], marker), "The web-admin fixture already has a hook marker")
        bench.step = "Save a pre-deployment command that targets only web"
        bench.api("PATCH", "applications/" + app, 200, {
            "pre_deployment_command_container": "web",
            "pre_deployment_command": "touch " + marker,
        })
        _, result = _deploy(bench, app)

    bench.step = "Check that the wrong container did not run the pre-deployment command"
    sibling = _app_parts(app).get("web-admin")
    check(sibling, "The surviving service was unavailable for the marker check")
    check(not _has_marker(sibling, marker), "The command targeted web but wrote a file in web-admin")
    if result["status"] != "finished":
        logs = str(result.get("logs") or "").lower()
        missing = "not found" in logs or "could not find a valid container" in logs
        check(result["status"] == "failed" and "pre-deployment command" in logs and missing,
              "The deployment stopped without identifying the missing command target")
