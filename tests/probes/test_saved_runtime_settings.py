"""Compare runtime settings across production, restart, and preview deployments."""

from time import monotonic

from ..bench import check, wait
from ..deployment import queue
from ..running import host, inspect
from .test_applications import _app
from .test_builds import docker_checked, from_repo, repository
from .test_running_releases import release_ids

ACTIVE = ("queued", "pending", "in_progress")
MIB = 1024 ** 2


def _remaining(deadline, limit):
    return max(0, min(deadline - monotonic(), limit))


def _release(bench, app, deployment, deadline, *, preview=0, previous=None):
    bench.step = "Wait for the requested deployment to finish"

    def finished():
        status = bench.api("GET", "deployments/" + deployment)["status"]
        check(status in ACTIVE or status == "finished", "The requested deployment did not finish successfully")
        return status == "finished"

    wait(finished, "a finished deployment", _remaining(deadline, 36))
    bench.step = "Inspect the resulting container"

    def running():
        ids = release_ids(app, preview)
        row = inspect(ids[0]) if len(ids) == 1 else None
        return row if row and row["Id"] != previous and row["State"]["Running"] else None

    return wait(running, "the requested running container", _remaining(deadline, 7))


def _generated_file(row):
    return docker_checked("Could not check the generated runtime file", "exec", row["Id"], "sh", "-c",
                          "if test -f /usr/share/nginx/html/generated.txt; then "
                          "cat /usr/share/nginx/html/generated.txt; fi") == "fixture-ready"


def test_PRPH_01(bench):
    """Keep the post-deployment setup when a static application restarts without a build."""
    # Go: backend/internal/deploy/deploy.go:272-273 and lifecycle.go:197-199 skip lifecycle.go:239.
    # PHP: app/Jobs/ApplicationDeploymentJob.php:779-782 returns before :804 and :832.
    deadline = monotonic() + 86
    command = "echo fixture-ready > /usr/share/nginx/html/generated.txt"
    with repository(bench, {"index.html": "static fixture"}) as url:
        route = from_repo(bench, url, "static", 80, static_image="nginx:alpine")
        app = route.split("/")[1]
        bench.step = "Save and read the command that generates a runtime file"
        bench.api("PATCH", route, 200, {"post_deployment_command": command})
        check(bench.api("GET", route).get("post_deployment_command") == command,
              "The API did not show the saved post-deployment command")
        first = _release(bench, app, queue(bench, app), deadline)
        wait(lambda: _generated_file(first), "the generated file after a normal deployment",
             _remaining(deadline, 10))
        bench.step = "Restart the static application without changing its build settings"
        next_release = queue(bench, app, restart=True)
        second = _release(bench, app, next_release, deadline, previous=first["Id"])
        logs = str(bench.api("GET", "deployments/" + next_release).get("logs") or "").lower()
        check(second["Image"] == first["Image"] and "build step skipped" in logs,
              "The restart did not establish that it reused the existing image without a build")
        check(bench.api("GET", route).get("post_deployment_command") == command,
              "The saved post-deployment command changed during restart")
        bench.step = "Check the generated runtime file in the replacement"
        wait(lambda: _generated_file(second), "the saved command to generate the file after restart",
             _remaining(deadline, 10))


def test_PRPH_02(bench):
    """Apply the saved shared-memory option to a Docker Image preview."""
    # Go: backend/internal/deploy/compose_file.go:118-120 applies custom options only to production.
    # PHP: app/Jobs/ApplicationDeploymentJob.php:6291-6292 has the same condition.
    deadline = monotonic() + 86
    host(bench)
    tag = "1.29.4-alpine"
    route = _app(bench, docker_registry_image_name="nginx", docker_registry_image_tag=tag, ports_exposes="80")
    app = route.split("/")[1]
    option = "--shm-size=128m"
    bench.step = "Save the runtime shared memory and a regular memory limit"
    bench.api("PATCH", route, 200, {"custom_docker_run_options": option, "limits_memory": "256m"})
    check(bench.api("GET", route).get("custom_docker_run_options") == option,
          "The API did not show the saved shared-memory option")
    main = _release(bench, app, queue(bench, app), deadline)
    check(main["HostConfig"]["ShmSize"] == 128 * MIB and main["HostConfig"]["Memory"] == 256 * MIB,
          "The production container did not use both saved memory settings")

    bench.step = "Deploy a preview of the same image and inspect its limits"
    preview = bench.api("POST", route + "/previews", 201, {
        "pull_request_id": 1, "docker_tag": tag, "instant_deploy": True,
    })
    candidate = _release(bench, app, preview["deployment_uuid"], deadline, preview=1)
    check(candidate["Image"] == main["Image"], "The preview did not run the same fixture image")
    check(candidate["HostConfig"]["Memory"] == 256 * MIB,
          "The preview did not apply the regular memory limit used as a control")
    actual = candidate["HostConfig"]["ShmSize"]
    check(actual == 128 * MIB,
          f"The preview has {actual // MIB} MiB of shared memory, although the saved 128 MiB works in production")
