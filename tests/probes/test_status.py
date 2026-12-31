"""Compare status reported by Coolify with live Docker container state."""
from datetime import datetime
import subprocess

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import encoded, queue
from ..running import host, inspect

NGINX = "nginx:1.29.4-alpine"
POSTGRES = "postgres:15.15-alpine"
ACTIVE = ("queued", "pending", "in_progress")


def _docker(*args):
    try:
        return docker(*args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        raise CheckFailed("The runner Docker command failed") from None


def _location(bench):
    server = host(bench)
    project = bench.project()
    bench.step = "Read the environment for the fixture resource"
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    return dict(project_uuid=project, server_uuid=server, environment_uuid=env, name=name())


def _app(bench, where, dockerfile=None, **fields):
    bench.step = "Create the application for the status check"
    data = where | dict(ports_exposes="80", autogenerate_domain=False, health_check_enabled=False) | fields
    if dockerfile is None:
        kind = "dockerimage"
        data.update(docker_registry_image_name="nginx", docker_registry_image_tag="1.29.4-alpine")
    else:
        kind = "dockerfile"
        data["dockerfile"] = encoded(dockerfile)
    return "applications/" + bench.api("POST", f"applications/{kind}", 201, data)["uuid"]


def _service(bench, where, compose):
    bench.step = "Create and start the Compose service"
    uuid = bench.api("POST", "services", 201, where | {"docker_compose_raw": encoded(compose)})["uuid"]
    route = f"services/{uuid}"
    bench.api("POST", route + "/start", 200, {})
    return route, uuid


def _uuid(route):
    return route.split("/")[1]


def _app_containers(route, all_states=False):
    flags = "-aq" if all_states else "-q"
    uuid = _uuid(route)
    ids = _docker("ps", flags, "--filter", f"label=coolify.applicationUuid={uuid}")
    if not ids:
        ids = _docker("ps", flags, "--filter", f"name=^/{uuid}-")
    return ids.splitlines()


def _deployment(bench, route, expected="finished"):
    deployment = queue(bench, _uuid(route))
    bench.step = "Wait for the deployment result"

    def ended():
        row = bench.api("GET", f"deployments/{deployment}")
        state = row["status"]
        if state in ACTIVE:
            return False
        check(state == expected, "The fixture deployment reached the wrong terminal state")
        return True

    wait(ended, "the terminal deployment state", 90)


def _containers(bench, route, count=1):
    bench.step = "Find the expected number of running application containers"
    return wait(lambda: ids if len(ids := _app_containers(route)) == count else None,
                "the expected number of running application containers", 60)


def _docker_state(bench, container, expected, exit_code=None):
    bench.step = "Verify the Docker container state"

    def state():
        row = inspect(container)
        if not row or row["State"]["Status"] != expected:
            return None
        if exit_code is not None:
            check(row["State"]["ExitCode"] == exit_code, "The fixture container exited with the wrong code")
        return row

    return wait(state, f"the fixture container to become {expected} in Docker", 40)


def _detail(bench, route, expected, description, timeout=85):
    bench.step = "Verify " + description + " in the resource detail"

    def matches():
        row = bench.api("GET", route)
        return row if expected(row["status"]) else None

    return wait(matches, description, timeout)


def _status(bench, route, value, timeout=85):
    return _detail(bench, route, lambda status: status.split(":")[0] == value, f"status {value}", timeout)


def _listed(bench, where, route, expected):
    uuid = _uuid(route)
    field = route.split("/")[0]
    project, env, server = (where[key] for key in ("project_uuid", "environment_uuid", "server_uuid"))
    bench.step = "Compare the environment list with the resource detail"
    rows = bench.api("GET", f"projects/{project}/{env}")[field]
    matching = [row for row in rows if row["uuid"] == uuid]
    check(len(matching) == 1 and matching[0]["status"] == expected,
          "The project environment list disagrees with the resource detail")
    bench.step = "Compare the server resources list with the resource detail"
    rows = bench.api("GET", f"servers/{server}/resources")
    matching = [row for row in rows if row["uuid"] == uuid]
    check(len(matching) == 1 and matching[0]["status"] == expected,
          "The server resources list disagrees with the resource detail")


def _online(row):
    value = row.get("last_online_at")
    check(isinstance(value, str) and bool(value), "The resource has no last online timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise CheckFailed("The last online timestamp is invalid") from None


def test_PRSU_01(bench):
    """Report a clean application exit when the process ends on its own."""
    where = _location(bench)
    dockerfile = f"""FROM {NGINX}
ENTRYPOINT []
CMD ["sh", "-ec", "while [ ! -f /tmp/probe-finish ]; do sleep 1; done"]
"""
    route = _app(bench, where, dockerfile=dockerfile)
    _deployment(bench, route)
    [container] = _containers(bench, route)
    _status(bench, route, "running")
    bench.step = "Disable Docker restarts and signal the fixture process to finish normally"
    _docker("update", "--restart=no", container)
    _docker("exec", container, "touch", "/tmp/probe-finish")
    _docker_state(bench, container, "exited", exit_code=0)
    detail = _status(bench, route, "exited")
    _listed(bench, where, route, detail["status"])


def test_PRSU_02(bench):
    """Report an unchecked application as running, then track an external stop and removal."""
    where = _location(bench)
    route = _app(bench, where)
    other = _app(bench, where | {"name": name()})
    _deployment(bench, route)
    [container] = _containers(bench, route)
    _deployment(bench, other)
    [removed] = _containers(bench, other)
    _status(bench, other, "running")
    running = _docker_state(bench, container, "running")
    check(not running["State"].get("Health"), "The unchecked fixture unexpectedly has a Docker health check")
    detail = _detail(bench, route, lambda status: status in ("running", "running:unknown"),
                     "running without a health result")
    _listed(bench, where, route, detail["status"])
    bench.step = "Stop one app and remove the other directly in Docker"
    _docker("stop", "-t", "2", container)
    _docker("rm", "-f", removed)
    check(inspect(removed) is None, "Docker did not remove the running fixture container")
    _docker_state(bench, container, "exited")
    detail = _status(bench, route, "exited")
    _listed(bench, where, route, detail["status"])
    detail = _status(bench, other, "exited")
    _listed(bench, where, other, detail["status"])


def test_PRSU_03(bench):
    """Report a paused PostgreSQL container as paused and recover after unpause."""
    where = _location(bench)
    bench.step = "Create and start PostgreSQL through the API"
    uuid = bench.api("POST", "databases/postgresql", 201, where | {"image": POSTGRES})["uuid"]
    route = f"databases/{uuid}"
    bench.api("POST", route + "/start", 200, {})
    _docker_state(bench, uuid, "running")
    _status(bench, route, "running")
    bench.step = "Pause PostgreSQL in Docker"
    _docker("pause", uuid)
    try:
        _docker_state(bench, uuid, "paused")
        _status(bench, route, "paused")
    finally:
        bench.step = "Unpause PostgreSQL in Docker"
        _docker("unpause", uuid)
    _docker_state(bench, uuid, "running")
    _status(bench, route, "running")


def _health(bench, container, expected):
    bench.step = "Wait for the Docker health check to change"

    def matches():
        row = inspect(container)
        return row and row["State"].get("Health", {}).get("Status") == expected

    wait(matches, f"Docker health {expected}", 40)


def test_PRSU_04(bench):
    """Reflect health changes on the same container and record its recovery time."""
    where = _location(bench)
    index = "/usr/share/nginx/html/index.html"
    hidden_index = index + ".probe-hidden"
    route = _app(bench, where, health_check_enabled=True, health_check_type="cmd",
                 health_check_command=f"test -f {index}",
                 health_check_interval=2, health_check_timeout=2,
                 health_check_start_period=0, health_check_retries=2)
    _deployment(bench, route)
    [container] = _containers(bench, route)
    _health(bench, container, "healthy")
    healthy = _detail(bench, route, lambda state: state == "running:healthy", "running and healthy")
    before = _online(healthy)
    bench.step = "Make the health command fail without stopping the container"
    _docker("exec", container, "mv", index, hidden_index)
    _health(bench, container, "unhealthy")
    _detail(bench, route, lambda state: state in ("running:unhealthy", "degraded:unhealthy"),
            "an unhealthy resource with a live container")
    bench.step = "Restore the same container's health"
    _docker("exec", container, "mv", hidden_index, index)
    _health(bench, container, "healthy")
    recovered = _detail(bench, route, lambda state: state == "running:healthy", "healthy again")
    bench.step = "Compare the recorded online times before and after recovery"
    check(_online(recovered) > before, "The health recovery did not advance the last online timestamp")
    _listed(bench, where, route, recovered["status"])


def test_PRSU_05(bench):
    """Keep a service running when its successful job and excluded sidecar exit."""
    where = _location(bench)
    compose = f"""services:
  web:
    image: {NGINX}
  job:
    image: {NGINX}
    restart: "no"
    entrypoint: [sh, -c, "exit 0"]
  excluded:
    image: {NGINX}
    exclude_from_hc: true
"""
    route, uuid = _service(bench, where, compose)
    _docker_state(bench, f"web-{uuid}", "running")
    _docker_state(bench, f"job-{uuid}", "exited", exit_code=0)
    _docker_state(bench, f"excluded-{uuid}", "running")
    _status(bench, route, "running")
    bench.step = "Stop the explicitly excluded sidecar"
    _docker("stop", "-t", "2", f"excluded-{uuid}")
    _docker_state(bench, f"excluded-{uuid}", "exited")
    bench.step = "Wait for Coolify to observe the excluded sidecar stop"

    def seen():
        data = bench.api("GET", route)
        return next((row for row in data.get("applications") or []
                     if row.get("name") == "excluded" and row.get("status", "").startswith("exited")), None)

    wait(seen, "the exited excluded sidecar in service details", 85)
    _docker_state(bench, f"web-{uuid}", "running")
    detail = _status(bench, route, "running")
    _listed(bench, where, route, detail["status"])


def test_PRSU_06(bench):
    """Report a service as degraded when a required container fails and its sibling keeps running."""
    where = _location(bench)
    compose = f"""services:
  web:
    image: {NGINX}
  worker:
    image: {NGINX}
"""
    route, uuid = _service(bench, where, compose)
    worker = f"worker-{uuid}"
    _docker_state(bench, f"web-{uuid}", "running")
    _docker_state(bench, worker, "running")
    _status(bench, route, "running")
    bench.step = "Make the required worker fail once without restarting it"
    _docker("update", "--restart=no", worker)
    _docker("kill", "--signal=KILL", worker)
    _docker_state(bench, worker, "exited", exit_code=137)
    _docker_state(bench, f"web-{uuid}", "running")
    detail = _status(bench, route, "degraded")
    _listed(bench, where, route, detail["status"])


def test_PRSU_07(bench):
    """Stop an application after its crash restart limit and reset the count on redeploy."""
    where = _location(bench)
    dockerfile = f"""FROM {NGINX}
ENTRYPOINT []
CMD ["sh", "-ec", "while [ ! -f /tmp/probe-crash ]; do sleep 1; done; exit 17"]
"""
    route = _app(bench, where, dockerfile=dockerfile, max_restart_count=2)
    _deployment(bench, route)
    [container] = _containers(bench, route)
    _status(bench, route, "running")
    bench.step = "Make the application process fail at every subsequent start"
    _docker("exec", container, "touch", "/tmp/probe-crash")

    def restarted():
        row = inspect(container)
        return row if row and row["RestartCount"] >= 2 else None

    bench.step = "Verify Docker observed at least two crash restarts"
    wait(restarted, "two Docker crash restarts", 45)
    bench.step = "Wait for Coolify to record the limit and stop the app"

    def limited():
        row = bench.api("GET", route)
        return row if row.get("restart_limit_reached") and row["status"].startswith("exited") else None

    reached = wait(limited, "an exited application marked as restart-limited", 100)
    stopped = _docker_state(bench, container, "exited")
    check(reached.get("restart_count") == stopped["RestartCount"],
          "Coolify's saved restart count differs from the stopped container")
    bench.step = "Redeploy the clean image to start a new container generation"
    _deployment(bench, route)
    [replacement] = _containers(bench, route)
    check(replacement != container, "Redeploy did not replace the restart-limited container")
    detail = _status(bench, route, "running")
    check(detail.get("restart_count") == 0 and detail.get("restart_limit_reached") is False,
          "The new deployment retained the previous restart count or limit flag")


def test_PRSU_08(bench):
    """Count both application replicas when one exits and the other keeps running."""
    where = _location(bench)
    route = _app(bench, where, replicas=2)
    _deployment(bench, route)
    first, second = _containers(bench, route, count=2)
    _status(bench, route, "running")
    bench.step = "Stop just the first application replica"
    _docker("stop", "-t", "2", first)
    _docker_state(bench, first, "exited")
    _docker_state(bench, second, "running")
    degraded = _status(bench, route, "degraded")
    _listed(bench, where, route, degraded["status"])
    bench.step = "Start the stopped replica again"
    _docker("start", first)
    _docker_state(bench, first, "running")
    _docker_state(bench, second, "running")
    _status(bench, route, "running")


def test_PRSU_09(bench):
    """Report the old application as running after the replacement fails during its build."""
    where = _location(bench)
    route = _app(bench, where, dockerfile=f"FROM {NGINX}\n")
    _deployment(bench, route)
    [original] = _containers(bench, route)
    before = _docker_state(bench, original, "running")
    _status(bench, route, "running")
    bench.step = "Save a Dockerfile that fails before starting a replacement container"
    bench.api("PATCH", route, 200, {"dockerfile": encoded(f"FROM {NGINX}\nRUN exit 43\n")})
    _deployment(bench, route, expected="failed")
    bench.step = "Check that the original container is still the only live release"
    [current] = _containers(bench, route)
    check(current == original, "The failed build changed the running container")
    after = _docker_state(bench, current, "running")
    check(after["State"]["StartedAt"] == before["State"]["StartedAt"], "The failed build restarted the old release")
    detail = _status(bench, route, "running")
    _listed(bench, where, route, detail["status"])


def test_PRSU_10(bench):
    """Ignore a running Compose one-off job when the regular service container stops."""
    where = _location(bench)
    route, uuid = _service(bench, where, f"services:\n  web:\n    image: {NGINX}\n")
    part = f"web-{uuid}"
    _docker_state(bench, part, "running")
    _status(bench, route, "running")
    job = name()
    workdir = f"/data/coolify/services/{uuid}"
    bench.step = "Start a real one-off job using the generated Compose configuration"
    args = ["sudo", "-n", "docker", "compose", "--project-directory", workdir, "--project-name", uuid,
            "-f", f"{workdir}/docker-compose.yml", "run", "-d", "--no-deps", "--name", job,
            "web", "sh", "-ec", "while [ ! -f /tmp/probe-done ]; do sleep 1; done"]
    try:
        result = subprocess.run(args, capture_output=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        raise CheckFailed("The runner could not start the Compose one-off job") from None
    check(result.returncode == 0, "Docker Compose did not start the one-off job")
    try:
        row = _docker_state(bench, job, "running")
        one_off = (row["Config"]["Labels"] or {}).get("com.docker.compose.oneoff", "")
        check(one_off.lower() == "true", "Docker did not label the fixture as a Compose one-off job")
        bench.step = "Stop the regular service container while the one-off job is alive"
        _docker("stop", "-t", "2", part)
        _docker_state(bench, part, "exited")
        detail = _status(bench, route, "exited")
        _docker_state(bench, job, "running")
        _listed(bench, where, route, detail["status"])
    finally:
        bench.step = "Remove the one-off Docker fixture"
        _docker("rm", "-f", job)
