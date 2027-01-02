"""Check Compose networking and dependency settings in running Coolify resources."""

from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from ..bench import check, name, wait
from ..deployment import queue
from ..running import host, inspect
from .test_builds import docker_checked
from .test_compose_apps import COMPOSE, Repository, git_http, register
from .test_running_parts import _part
from .test_services import service

NGINX = "nginx:1.29.4-alpine"
REDIS = "redis:7.4.7-alpine"


def _remaining(deadline, limit):
    return max(0, min(deadline - monotonic(), limit))


def _running(container):
    row = inspect(container)
    return row if row and row["State"]["Running"] else None


def _part_container(route, part):
    return f"{part}-{route.split('/')[1]}"


def _start_service(bench, compose):
    host(bench)
    route, _ = service(bench, compose)
    bench.step = "Start the saved service definition"
    bench.api("POST", route + "/start", 200, {})
    return route


def _network_fixture(network):
    return f"""services:
  implicit:
    image: {NGINX}
  explicit:
    image: {NGINX}
    networks: [default]
networks:
  default:
    name: {network}
"""


def _check_network(bench, network, rows):
    bench.step = "Compare the implicit and explicit default network attachments"
    check(network in rows["explicit"]["NetworkSettings"]["Networks"],
          "The explicit default-network control did not join the named network")
    check(network in rows["implicit"]["NetworkSettings"]["Networks"],
          "The implicit part runs without the named default network, while the explicit part uses it")


def test_PRPF_96(bench):
    """Join a service's named default network without repeating it on each part."""
    # Go: backend/internal/compose/service.go:211 calls parser.go:134-151.
    # PHP: bootstrap/helpers/parsers.php:3603-3621 adds the managed network to explicit attachments only.
    deadline = monotonic() + 90
    network = name()
    route = _start_service(bench, _network_fixture(network))
    rows = {}
    for part in ("explicit", "implicit"):
        rows[part] = wait(lambda: _running(_part_container(route, part)), f"the {part} part",
                          _remaining(deadline, 40))
    _check_network(bench, network, rows)


def test_PRPF_97(bench):
    """Keep a selected service part stopped while its required database is unhealthy."""
    # Go: backend/internal/jobs/deploysvc/start.go:215-222 starts the part with --no-deps.
    # PHP: app/Actions/Service/DeployServiceApplication.php:60 does the same.
    deadline = monotonic() + 90
    route = _start_service(bench, f"""services:
  db:
    image: {REDIS}
    healthcheck:
      test: ["CMD", "test", "!", "-f", "/tmp/fixture-unhealthy"]
      interval: 1s
      timeout: 1s
      retries: 2
  web:
    image: {NGINX}
    depends_on:
      db:
        condition: service_healthy
""")
    db_name, web_name = (_part_container(route, part) for part in ("db", "web"))
    db = wait(lambda: _running(db_name), "the fixture database", _remaining(deadline, 35))
    wait(lambda: _running(web_name), "the web control with a healthy dependency", _remaining(deadline, 30))
    db_state = inspect(db["Id"])
    check(db_state and db_state["State"].get("Health", {}).get("Status") == "healthy",
          "The healthy-database control did not work")
    part = _part(bench, route, "web")
    bench.step = "Stop web and make its database fail the Compose health check"
    bench.api("POST", part + "/stop", 200, {})
    wait(lambda: not _running(web_name), "the web part to stop", _remaining(deadline, 12))
    docker_checked("Could not make the health check fail", "exec", db["Id"], "touch", "/tmp/fixture-unhealthy")

    def unhealthy():
        row = _running(db_name)
        return row and row["Id"] == db["Id"] and row["State"].get("Health", {}).get("Status") == "unhealthy"

    wait(unhealthy, "the dependency to be unhealthy", _remaining(deadline, 10))
    bench.step = "Start only web and check that the dependency gate still applies"
    reply = bench.http.post(part + "/start", json={})
    check(reply.status_code in (200, 409, 422), f"The part start returned HTTP {reply.status_code}")
    observation = _remaining(deadline, 12)
    check(observation >= 6, "The unhealthy dependency observation window was too short")
    until = monotonic() + observation

    def still_gated():
        check(unhealthy(), "The database did not stay unhealthy during the part start")
        check(not _running(web_name), "Coolify started web while its required database was unhealthy")
        return monotonic() >= until

    wait(still_gated, "the observation window to finish", _remaining(deadline, 14))


def _running_pair(bench, route, deadline):
    return {part: wait(lambda: _running(_part_container(route, part)), f"the running {part} part",
                       _remaining(deadline, 30)) for part in ("db", "web")}


def test_PRPF_98(bench):
    """Honor a dependent part's restart setting when its database is restarted."""
    # Go: backend/internal/stopping/service_part.go:74-82 calls plain docker restart.
    # PHP: app/Actions/Service/RestartServiceApplication.php:28 does the same.
    deadline = monotonic() + 90
    compose = f"""services:
  db:
    image: {REDIS}
  web:
    image: {NGINX}
    depends_on:
      db:
        condition: service_started
        restart: true
"""
    route = _start_service(bench, compose)
    before = _running_pair(bench, route, deadline)
    bench.step = "Verify the dependency restart with plain Docker Compose"
    with TemporaryDirectory() as directory:
        path = Path(directory) / "compose.yaml"
        path.write_text(compose, encoding="utf-8")
        command = ("compose", "-p", name(), "-f", str(path))
        try:
            docker_checked("The Docker Compose control did not start", *command, "up", "-d")
            cid = docker_checked("The Docker Compose control could not find web", *command, "ps", "-q", "web")
            old = _running(cid)
            check(old, "The Docker Compose control web container did not run")
            docker_checked("The Docker Compose control did not restart", *command, "restart", "db")
            new = _running(cid)
            check(new and new["State"]["StartedAt"] != old["State"]["StartedAt"],
                  "The local Docker Compose control did not restart the dependent part")
        finally:
            docker_checked("Could not remove the Docker Compose control", *command, "down")

    db = _part(bench, route, "db", kind="databases")
    bench.step = "Restart the database from Coolify"
    bench.api("POST", db + "/restart", 200, {})

    def restarted(part):
        row = _running(_part_container(route, part))
        return row and row["State"]["StartedAt"] != before[part]["State"]["StartedAt"]

    wait(lambda: restarted("db"), "the selected database to restart", _remaining(deadline, 12))
    bench.step = "Check whether Coolify restarted the declared dependent part"
    wait(lambda: restarted("web"), "Coolify to restart web as declared by depends_on.restart",
         _remaining(deadline, 8))


def test_PRPF_99(bench, git_http, tmp_path):
    """Keep an implicit named default network in a Git-backed Compose application."""
    # Go: backend/internal/compose/application.go:407-420 calls parser.go:134-151.
    # PHP: bootstrap/helpers/parsers.php:2180-2201 only carries forward explicit attachments.
    deadline = monotonic() + 90
    network = name()
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({COMPOSE: _network_fixture(network)})
    app = register(bench, repo)
    deployment = queue(bench, app)

    def done():
        status = bench.api("GET", "deployments/" + deployment)["status"]
        check(status in ("queued", "pending", "in_progress", "finished"), "The Compose application did not deploy")
        return status == "finished"

    wait(done, "the Compose application deployment", _remaining(deadline, 45))
    rows = {}
    for part in ("explicit", "implicit"):
        ids = docker_checked("Could not list the application part", "ps", "-q",
                             "--filter", f"label=coolify.applicationUuid={app}",
                             "--filter", f"label=com.docker.compose.service={part}").splitlines()
        check(len(ids) == 1 and (row := _running(ids[0])), f"The {part} application part did not run")
        rows[part] = row
    _check_network(bench, network, rows)
