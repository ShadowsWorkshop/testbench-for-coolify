import time
from concurrent.futures import ThreadPoolExecutor

from ..bench import CheckFailed, check, name, wait
from ..deployment import DOCKERFILE, containers, create, deploy, queue, wait_for_deployment, wait_until_active
from ..running import IMAGE, database, host, inspect, running, service, skipped_start

REDIS = "redis:7.4.7-alpine"
STOPPED = ("missing", "exited")
RUNNING = ("running",)


def _saved(bench, route):
    return str(bench.api("GET", route).get("status")).split(":")[0]


def _database_state(uuid):
    row = inspect(uuid)
    return (row["State"]["Status"], row["Id"]) if row else ("missing", None)


def _application_state(uuid):
    rows = [row for row in map(inspect, containers(uuid, all_states=True)) if row]
    live = [row for row in rows if row["State"]["Status"] == "running"]
    if len(live) > 1:
        return "more than one running", None
    if live:
        return "running", live[0]["Id"]
    return ("exited", rows[0]["Id"]) if rows else ("missing", None)


def _fail(bench, route, message):
    """Fail with the known cause when the record of a database has a skipped start."""
    if route.startswith("databases/") and skipped_start(route.split("/")[1]):
        raise CheckFailed("Coolify accepted the action, but its record has a skipped start")
    raise CheckFailed(f"{message}, saved status {_saved(bench, route)}")


def _settle(bench, route, read, wanted, number=1, previous=None, hold=8):
    """Wait at most 90 seconds for the wanted container state, then require that it stays."""
    bench.step = f"Round {number}: wait for the container state after the last accepted action"
    end = time.monotonic() + 90
    while True:
        state, identity = read()
        if state in wanted and (previous is None or identity != previous):
            break
        if time.monotonic() >= end:
            old = " (still the old container)" if state in wanted else ""
            _fail(bench, route, f"Round {number}: the container is {state}{old}")
        time.sleep(1)
    end = time.monotonic() + hold
    while time.monotonic() < end:
        time.sleep(1)
        state, _ = read()
        if state not in wanted:
            _fail(bench, route, f"Round {number}: the container later became {state}")


def _send(bench, method, path):
    """Send one action. Return True when accepted and False when refused."""
    response = bench.http.request(method, path, json={} if method == "POST" else None)
    check(response.status_code in (200, 202, 400, 409), f"An action returned HTTP {response.status_code}")
    return response.status_code in (200, 202)


def _send_when_accepted(bench, route, action, number=1):
    """Repeat a refused action until Coolify accepts it."""
    bench.step = f"Round {number}: send {action} until it is accepted"
    end = time.monotonic() + 90
    while not _send(bench, "POST", f"{route}/{action}"):
        if time.monotonic() >= end:
            _fail(bench, route, f"Round {number}: {action} stayed refused")
        time.sleep(0.2)


def _wait_running(bench, route, number=1):
    bench.step = f"Round {number}: wait for the running API status"
    try:
        wait(lambda: _saved(bench, route) == "running", "the running status", 90)
    except CheckFailed:
        _fail(bench, route, f"Round {number}: the running status did not come within 90s")


def _redis(bench, **fields):
    route, container = database(bench, "redis", REDIS, **fields)
    _wait_running(bench, route)
    uuid = route.split("/")[1]
    return route, container["Id"], lambda: _database_state(uuid)


def _web(bench):
    route, [container] = service(bench, f"""services:
  web:
    image: {IMAGE}
    environment:
      TEST_MARKER: fixture
""", "web")
    _wait_running(bench, route)
    part = "web-" + route.split("/")[1]
    return route, container["Id"], lambda: _database_state(part)


def _application(bench, **fields):
    host(bench)
    _, app, _, _ = create(bench, **fields)
    return "applications/" + app, app, lambda: _application_state(app)


def test_PRCC_01(bench):
    """Start a public database as soon as its stop shows the exited status."""
    route, old, read = _redis(bench, is_public=True, public_port=18220)
    bench.step = "Wait for the public proxy"
    running(bench, route.split("/")[1] + "-proxy")
    bench.step = "Stop the database"
    check(_send(bench, "POST", route + "/stop"), "The stop of a running database was refused")
    bench.step = "Wait for the exited API status"
    end = time.monotonic() + 90
    while _saved(bench, route) != "exited":
        check(time.monotonic() < end, "The stop did not reach the exited status within 90s")
        time.sleep(0.1)
    bench.step = "Start the database at once"
    if _send(bench, "POST", route + "/start"):
        _settle(bench, route, read, RUNNING, previous=old, hold=12)
    else:
        _settle(bench, route, read, STOPPED)


def test_PRCC_02(bench):
    """Keep a database stopped when a stop follows an accepted restart."""
    route, old, read = _redis(bench)
    time.sleep(10)  # A restart just after a start is a known, separate bug.
    bench.step = "Request a restart and then a stop"
    check(_send(bench, "POST", route + "/restart"), "The restart of a running database was refused")
    if _send(bench, "POST", route + "/stop"):
        _settle(bench, route, read, STOPPED, hold=15)
    else:
        _settle(bench, route, read, RUNNING, previous=old)


def test_PRCC_03(bench):
    """Run a database again when a restart follows an accepted stop at once."""
    route, old, read = _redis(bench)
    time.sleep(10)  # A restart just after a start is a known, separate bug.
    bench.step = "Request a stop and then a restart"
    check(_send(bench, "POST", route + "/stop"), "The stop of a running database was refused")
    if _send(bench, "POST", route + "/restart"):
        _settle(bench, route, read, RUNNING, previous=old, hold=12)
    else:
        _settle(bench, route, read, STOPPED)


def test_PRCC_04(bench):
    """Run a database after each of five quick stop and start rounds."""
    route, identity, read = _redis(bench)
    for number in range(1, 6):
        _send_when_accepted(bench, route, "stop", number)
        _send_when_accepted(bench, route, "start", number)
        _settle(bench, route, read, RUNNING, number, previous=identity, hold=3)
        identity = read()[1]
        _wait_running(bench, route, number)


def test_PRCC_05(bench):
    """Leave no container behind when a database is deleted during a restart."""
    route, _, read = _redis(bench)
    uuid = route.split("/")[1]
    time.sleep(10)  # A restart just after a start is a known, separate bug.
    bench.step = "Request a restart and then delete the database"
    check(_send(bench, "POST", route + "/restart"), "The restart of a running database was refused")
    accepted = _send(bench, "DELETE", route)
    if not accepted:
        return
    bench.step = "Wait for removal of the container"
    wait(lambda: read()[0] == "missing", "removal of the database container", 90)
    end = time.monotonic() + 20
    while time.monotonic() < end:
        check(inspect(uuid) is None, "The container of the deleted database came back")
        time.sleep(1)


def test_PRCC_06(bench):
    """Start two databases at the same time."""
    server = host(bench)
    project = bench.project()
    bench.step = "Create two stopped databases"
    routes = ["databases/" + bench.api("POST", "databases/redis", 201, dict(
        project_uuid=project, environment_name="production", server_uuid=server, image=REDIS,
        name=name()))["uuid"] for _ in range(2)]
    bench.step = "Start both databases at the same time"
    with ThreadPoolExecutor(2) as pool:
        accepted = list(pool.map(lambda route: _send(bench, "POST", route + "/start"), routes))
    check(all(accepted), "The start of a new database was refused")
    for number, route in enumerate(routes, 1):
        _settle(bench, route, lambda: _database_state(route.split("/")[1]), RUNNING, number, hold=1)


def test_PRCC_07(bench):
    """Keep a service stopped when a stop follows an accepted restart."""
    route, old, read = _web(bench)
    bench.step = "Request a restart and then a stop"
    check(_send(bench, "POST", route + "/restart"), "The restart of a running service was refused")
    if _send(bench, "POST", route + "/stop"):
        _settle(bench, route, read, STOPPED, hold=15)
    else:
        _settle(bench, route, read, RUNNING, previous=old)


def test_PRCC_08(bench):
    """Run a service after each of five quick stop and start rounds."""
    route, identity, read = _web(bench)
    for number in range(1, 6):
        _send_when_accepted(bench, route, "stop", number)
        _send_when_accepted(bench, route, "start", number)
        _settle(bench, route, read, RUNNING, number, previous=identity, hold=3)
        identity = read()[1]
        _wait_running(bench, route, number)


def test_PRCC_09(bench):
    """Keep an application stopped when it is stopped during a deployment."""
    route, app, read = _application(bench, dockerfile=f"{DOCKERFILE}\nRUN sleep 30 && echo {name()}\n")
    deployment = queue(bench, app)
    wait_until_active(bench, deployment)
    bench.step = "Stop the application during the deployment"
    accepted = _send(bench, "POST", route + "/stop")
    bench.step = "Wait for the end of the deployment"
    wait(lambda: bench.api("GET", "deployments/" + deployment)["status"] not in ("queued", "in_progress"),
         "the end of the deployment", 180)
    _settle(bench, route, read, STOPPED if accepted else RUNNING)


def test_PRCC_10(bench):
    """Run a new deployment that is requested right after a cancelled one."""
    route, app, read = _application(bench, dockerfile=f"{DOCKERFILE}\nRUN sleep 20 && echo {name()}\n")
    first = queue(bench, app)
    wait_until_active(bench, first)
    bench.step = "Cancel the deployment and deploy again"
    bench.api("POST", f"deployments/{first}/cancel", 200, {})
    second = queue(bench, app)
    check(second != first, "The new deployment request returned the cancelled deployment")
    wait_for_deployment(bench, second)
    _settle(bench, route, read, RUNNING)


def test_PRCC_11(bench):
    """Run an application after each of five rounds of stop and an immediate start."""
    route, app, read = _application(bench)
    deploy(bench, app)
    _settle(bench, route, read, RUNNING, hold=0)
    identity = read()[1]
    for number in range(1, 6):
        bench.step = f"Round {number}: stop and start at once"
        check(_send(bench, "POST", route + "/stop"), f"Round {number}: the stop was refused")
        started = bench.api("POST", route + "/start", 200, {})["deployment_uuid"]
        wait_for_deployment(bench, started)
        _settle(bench, route, read, RUNNING, number, previous=identity, hold=3)
        identity = read()[1]


def test_PRCC_12(bench):
    """Save both changes of two simultaneous application edits."""
    route, _, _ = _application(bench)
    with ThreadPoolExecutor(2) as pool:
        for number in range(1, 6):
            bench.step = f"Round {number}: change two fields at the same time"
            changes = [{"description": f"bench round {number}"}, {"limits_memory": f"{256 + number}M"}]
            list(pool.map(lambda data: bench.api("PATCH", route, 200, data), changes))
            row = bench.api("GET", route)
            check(row["description"] == f"bench round {number}", f"Round {number}: the description was lost")
            check(row["limits_memory"] == f"{256 + number}M", f"Round {number}: the memory limit was lost")
