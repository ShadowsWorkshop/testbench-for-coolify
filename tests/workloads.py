"""Check resources on the disposable Docker host independently of Coolify's status."""
import ipaddress
import subprocess

import httpx

from .bench import CheckFailed, check, docker, wait


def healthy(container, previous=None):
    last = "container unavailable"

    def probe():
        nonlocal last
        try:
            state = docker("container", "inspect", "-f",
                           "{{.State.StartedAt}} {{.State.Status}} "
                           "{{if .State.Health}}{{.State.Health.Status}}{{else}}unchecked{{end}}",
                           container)
        except subprocess.CalledProcessError:
            last = "container unavailable"
            return None  # The worker may still be pulling or replacing the container.
        started, status, health = state.split()
        last = f"{status}, {health}"
        if started == previous:
            last += ", start time unchanged"
        elif status == "running" and health == "healthy":
            return started
        return None

    phase = "restart" if previous else "startup"
    try:
        return wait(probe, f"healthy container after {phase}", 180)
    except CheckFailed as error:
        raise CheckFailed(f"{error}. Last Docker state was {last}") from None


def restart_coolify():
    previous = healthy("coolify")
    docker("restart", "-t", "15", "coolify")
    healthy("coolify", previous)


def postgres(container, sql):
    return docker("exec", container, "sh", "-ec",
                  'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" '
                  '-d "$POSTGRES_DB" -XAtq -v ON_ERROR_STOP=1 -c "$1"', "psql", sql)


def service_action(bench, service, action):
    bench.step = f"Wait for service {action}"
    route = f"services/{service}"
    activity = bench.api("POST", f"{route}/{action}", 200, {})["activity_id"]

    def finished():
        row = bench.api("GET", f"{route}/activities/{activity}")
        status = row["status"]
        if status in ("queued", "in_progress"):
            return False
        check(status == "finished", f"Expected finished service {action}, got {status}")
        return True

    wait(finished, f"service {action} to finish", 240)


def service_http(service, part, port, path, expected=None):
    address = docker("container", "inspect", "-f",
                     '{{(index .NetworkSettings.Networks "' + service + '").IPAddress}}',
                     f"{part}-{service}")
    url = f"http://{ipaddress.IPv4Address(address)}:{port}{path}"

    def probe():
        try:
            reply = httpx.get(url, timeout=3, trust_env=False)
        except httpx.TransportError:
            return False
        return reply.status_code == 200 and (expected is None or reply.text == expected)

    wait(probe, f"HTTP 200 with the expected response from {part}", 90)


def remove(bench, project, route, containers, volumes=()):
    bench.step = "Delete resource and check container and volume cleanup"
    bench.api("DELETE", route)

    def removed():
        remaining = docker("ps", "--all", "--format", "{{.Names}}").splitlines()
        if set(containers).intersection(remaining):
            return False
        return not volumes or set(volumes).isdisjoint(docker("volume", "ls", "-q").splitlines())

    wait(removed, "removal of the test containers and storage", 90)
    bench.api("DELETE", "projects/" + project)
