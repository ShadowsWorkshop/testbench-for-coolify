"""Compare a second SSH host with the runner's localhost server."""
import ipaddress
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import containers, queue, response_at
from ..running import host
from .test_connections import _key_pair
from .test_copies import _mounted, _storage
from .test_running_backups import POSTGRES, _file_exists, _path, _schedule, _successful
from .test_running_databases import REDIS
from .test_schedules import _outcome, _task
from .test_status import NGINX, _app, _deployment, _listed, _location, _service, _status, _uuid

BOX = "bench-second-server"
ALIAS = "second-server.test"


def _inside(*args):
    return docker("exec", BOX, "docker", *args)


def _address():
    ip = docker("inspect", "-f", "{{.NetworkSettings.Networks.coolify.IPAddress}}", BOX)
    return str(ipaddress.IPv4Address(ip))


def _ready():
    try:
        return _inside("info", "--format", "{{.ID}}")
    except subprocess.CalledProcessError:
        check(docker("inspect", "-f", "{{.State.Running}}", BOX) == "true",
              "The SSH host exited before Docker became ready")
        return None


def _build_host(request):
    # The build runs before key generation. Only this Dockerfile is in the build context.
    cmd = ["docker", "build", "--platform=linux/amd64", "--progress=plain", "-t", BOX, "fixtures/second-server"]
    try:
        build = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=240)
        if build.returncode == 0:
            return
        output, error = build.stdout, "Second host build failed"
    except subprocess.TimeoutExpired as exc:
        output, error = exc.stdout or b"", "Second host build timed out after 240s"
    tail = "\n".join(output.decode(errors="replace").splitlines()[-15:])
    Path("results/second-server-build.txt").write_text(tail + "\n")
    # The workflow uses --tb=no. Make the same lines visible in the job log.
    with request.config.pluginmanager.getplugin("capturemanager").global_and_fixture_disabled():
        for line in tail.splitlines():
            print("Host build | " + line)
    raise CheckFailed(error + ". See second-server-build.txt")


@pytest.fixture(scope="session")
def second_server(instance, request):
    """One private SSH host for the job, after the hosted-runner check in instance."""
    host(instance)
    instance.step = "Build the second Docker host"
    _build_host(request)
    instance.step = "Start a separate Docker daemon"
    # A registry in the second daemon has the same loopback address on both hosts.
    publish = ["-p", "127.0.0.1:18500:18500"] if {"PRSS-13", "PRSS-14"} & set(os.environ["CASES"].split()) else []
    docker("run", "-d", "--init", "--privileged", "--tmpfs", "/run", "--network", "coolify",
           "--network-alias", ALIAS, "--name", BOX, *publish, BOX)
    try:
        daemon = wait(_ready, "Docker on the second server", 25)
        check(daemon != docker("info", "--format", "{{.ID}}"), "Both servers use the same Docker daemon")
        instance.step = "Create the second server key through the API"
        private, public = _key_pair()
        key = instance.api("POST", "security/keys", 201, {"name": name(), "private_key": private})
        subprocess.run(["docker", "exec", "-i", BOX, "sh", "-c", "cat > /etc/ssh/bench.pub"],
                       input=public, text=True, capture_output=True, timeout=10, check=True)
        del private, public
        instance.step = "Register the second server without automatic validation"
        data = dict(name=name(), ip=_address(), port=22, user="root", private_key_uuid=key["uuid"],
                    instant_validate=False, proxy_type="none")
        yield instance.api("POST", "servers", 201, data)["uuid"]
    finally:
        docker("rm", "-fv", BOX)


def _validate(bench, server, online):
    route = f"servers/{server}"
    bench.step = "Validate the second server" if online else "Validate the stopped server"
    bench.api("POST", route + "/validate", 201, {})

    def matches():
        row = bench.api("GET", route)
        settings = row["settings"]
        if settings["is_reachable"] == online and (not online or settings["is_usable"]):
            return row

    return wait(matches, "a usable second server" if online else "an unreachable second server", 35)


@pytest.fixture
def remote(bench, second_server):
    settings = bench.api("GET", f"servers/{second_server}")["settings"]
    if not (settings["is_usable"] and settings["is_reachable"]):
        _validate(bench, second_server, True)
    return second_server


@contextmanager
def _outage(bench, server):
    bench.step = "Stop the second server"
    ip = _address()
    docker("stop", "-t", "15", BOX)
    try:
        _validate(bench, server, False)
        yield
    finally:
        step = bench.step
        bench.step = "Restart the second server with its Docker data"
        docker("start", BOX)
        wait(_ready, "the second Docker daemon after restart", 20)
        check(_address() == ip, "The Docker bridge changed the address of the test host")
        _validate(bench, server, True)
        bench.step = step


def _where(bench, server):
    return _location(bench) | {"server_uuid": server}


def _remote_container(bench, pattern, timeout=45):
    bench.step = "Locate the workload in both Docker daemons"
    selector = ("--filter", "name=^/" + pattern + "$", "--format", "{{.ID}}")

    def placed():
        check(not docker("ps", "-a", *selector), "The second server workload appeared on localhost")
        ids = _inside("ps", *selector).splitlines()
        check(len(ids) <= 1, "The second server runs duplicate workload containers")
        return ids[0] if ids else None

    return wait(placed, "a running container only on the second server", timeout)


def _deploy(bench, server, domain=None):
    where = _where(bench, server)
    route = _app(bench, where)
    if domain:
        bench.step = "Set the HTTP domain of the second server application"
        bench.api("PATCH", route, 200, {"domains": "http://" + domain, "is_force_https_enabled": False})
    _deployment(bench, route)
    return where, route, _remote_container(bench, _uuid(route) + "-.*", 10)


def _domains(bench, server):
    return {domain: row["ip"] for row in bench.api("GET", f"servers/{server}/domains")
            for domain in row["domains"]}


def _domain_app(bench, server):
    domain = name() + ".example.com"
    route = _app(bench, _where(bench, server), domains="http://" + domain)
    return _uuid(route), domain


def test_PRSS_01(bench, second_server):
    """Validate a second SSH server and give it a separate Docker destination."""
    row = _validate(bench, second_server, True)
    bench.step = "Compare the two hosts and their Docker destinations"
    check(row["ip"] == _address() and row["uuid"] != bench.server, "Validation returned the wrong host")
    servers = {s["uuid"]: s for s in bench.api("GET", "servers")}
    for uuid in (bench.server, second_server):
        check(uuid in servers and servers[uuid]["is_reachable"] and servers[uuid]["is_usable"],
              "A validated server is missing or offline in the server list")
    local = bench.api("GET", f"servers/{bench.server}/destinations")
    other = bench.api("GET", f"servers/{second_server}/destinations")
    check(len(other) == 1 and other[0]["network"] == "coolify", "Missing the second default destination")
    check(other[0]["uuid"] not in {d["uuid"] for d in local}, "The two servers share a destination UUID")
    wait(lambda: "coolify" in _inside("network", "ls", "--format", "{{.Name}}").splitlines(),
         "the default network on the second server", 10)


def test_PRSS_02(bench, remote):
    """Reconnect with a changed server name, address, SSH user and port."""
    route = f"servers/{remote}"
    before = bench.api("GET", route)
    changes = dict(name=name(), ip=ALIAS, port=2222, user="deploy")
    try:
        # A saved reachable flag from the old connection cannot pass the new validation.
        with _outage(bench, remote):
            bench.step = "Change the second server connection"
            bench.api("PATCH", route, 201, changes)
        bench.step = "Read the new connection after validation"
        after = bench.api("GET", route)
        check(all(after.get(k) == v for k, v in changes.items()), "A changed connection field was lost")
    finally:
        bench.api("PATCH", route, 201, {k: before[k] for k in changes})


def _finish(bench, *deployments):
    bench.step = "Wait for all requested deployments to finish"

    def done():
        states = [bench.api("GET", "deployments/" + uuid)["status"] for uuid in deployments]
        check(all(state in ("queued", "pending", "in_progress", "finished") for state in states),
              "A requested deployment ended without success")
        return all(state == "finished" for state in states)

    wait(done, "successful deployments", 80)


def _app_ids(engine, route, *, stopped=False):
    if engine is docker:
        return containers(_uuid(route), all_states=stopped)
    return engine("ps", "-aq" if stopped else "-q", "--filter", f"name=^/{_uuid(route)}-").splitlines()


def _one(engine, route):
    ids = _app_ids(engine, route)
    check(len(ids) == 1, "The selected server does not have one running application container")
    return ids[0]


def _cross_build(bench, remote, builder, target):
    build = docker if builder == bench.server else _inside
    run = docker if target == bench.server else _inside
    route = f"servers/{builder}"
    original = bench.api("GET", route)["settings"].get("server_role") or "both"
    bench.step = "Prepare the two hosts for one shared loopback registry"
    # Both implementations require a Docker config even for a registry without a login.
    config = """mkdir -p /root/.docker
test -f /root/.docker/config.json || printf '%s' '{"auths":{}}' > /root/.docker/config.json"""
    if builder == remote:
        docker("exec", BOX, "sh", "-ec", config)
    else:
        subprocess.run(["sudo", "-n", "sh", "-ec", config], check=True, capture_output=True, timeout=10)
    registry = _inside("run", "-d", "-p", "18500:5000", "registry:2.8.3")
    app = None
    try:
        wait(lambda: (reply := response_at("http://127.0.0.1:18500/v2/")) and reply.status_code == 200,
             "the registry on the runner loopback interface", 15)
        bench.step = "Make the empty server a dedicated build server"
        bench.api("PATCH", route, 201, {"server_role": "build"})
        marker = name()
        image = "localhost:18500/" + marker
        source = f"FROM {NGINX}\nRUN echo {marker} > /usr/share/nginx/html/index.html\n"
        app = _app(bench, _where(bench, target), dockerfile=source, use_build_server=True,
                   docker_registry_image_name=image, docker_registry_image_tag="1")
        _deployment(bench, app)
        bench.step = "Check the image on the builder and its contents on the deployment server"
        check(build("image", "ls", "-q", image), "The build server has no image for this deployment")
        check(not _app_ids(build, app, stopped=True), "The application was started on the build server")
        page = run("exec", _one(run, app), "wget", "-qO-", "http://127.0.0.1/")
        check(page == marker, "The deployment server did not serve the page from this build")
    finally:
        bench.api("PATCH", route, 201, {"server_role": original})
        _inside("rm", "-fv", registry)
        if app:
            bench.api("DELETE", app + "?docker_cleanup=false")
            wait(lambda: bench.http.get(app).status_code == 404, "the release of the deployment server", 30)


# The API rejects a build-only role on a server with resources. The planner
# preserves definition order, so run both directions before creating other apps.
def test_PRSS_13(bench, remote):
    """Build on the second server and run the resulting image on localhost."""
    _cross_build(bench, remote, remote, bench.server)


def test_PRSS_14(bench, remote):
    """Build on localhost and run the resulting image on the second server."""
    _cross_build(bench, remote, bench.server, remote)


def test_PRSS_03(bench, remote):
    """List only the applications assigned to each server in both resource views."""
    apps = {server: _uuid(_app(bench, _where(bench, server))) for server in (bench.server, remote)}
    for server, own in apps.items():
        bench.step = "Compare each server resource list with its own application"
        route = f"servers/{server}"
        for rows in (bench.api("GET", route + "/resources"), bench.api("GET", route + "?resources=1")["resources"]):
            check([r["uuid"] for r in rows if r["uuid"] in apps.values()] == [own],
                  "The server resource list omitted its application or included the other server's application")


def test_PRSS_04(bench, remote):
    """Group application domains by the address of the correct server."""
    _, local = _domain_app(bench, bench.server)
    _, other = _domain_app(bench, remote)
    bench.step = "Compare the domain lists on both servers"
    first, second = _domains(bench, bench.server), _domains(bench, remote)
    check(local in first and other not in first, "Localhost lists the wrong application domains")
    check(second.get(other) == _address() and local not in second, "The second server lists the wrong domains or IP")


def test_PRSS_05(bench, remote):
    """Keep a domain lookup by application UUID on the requested server."""
    app, domain = _domain_app(bench, remote)
    bench.step = "Look up the application on its own server"
    suffix = f"/domains?uuid={app}"
    check("http://" + domain in bench.api("GET", f"servers/{remote}" + suffix),
          "The application domain is missing from its own server")
    bench.step = "Look up the same application on localhost"
    result = bench.http.get(f"servers/{bench.server}" + suffix)
    check(result.status_code in (200, 404), f"Expected no match, got HTTP {result.status_code}")
    check(result.status_code == 404 or domain not in result.text,
          "The localhost domain lookup returned the second server's application domain")


def test_PRSS_06(bench, remote):
    """Report a stopped second server as unreachable and recover without changing localhost."""
    with _outage(bench, remote):
        bench.step = "Read both server states during the outage"
        states = {s["uuid"]: s["is_reachable"] for s in bench.api("GET", "servers")}
        check(states.get(bench.server) is True and states.get(remote) is False,
              "The server list does not isolate the outage to the second server")
    bench.step = "Read both server states after recovery"
    states = {s["uuid"]: s["is_reachable"] for s in bench.api("GET", "servers")}
    check(states.get(bench.server) and states.get(remote), "Both servers should be reachable after recovery")


def test_PRSS_07(bench, remote):
    """Stop reporting a running application after its server becomes unreachable."""
    where, route, _ = _deploy(bench, remote)
    _status(bench, route, "running", 20)
    with _outage(bench, remote):
        # Manual validation already marked the host unreachable. The container check
        # waits for three default Sentinel intervals, then the next minute and a worker.
        detail = _status(bench, route, "exited", 3 * 60 + 60 + 15)
        _listed(bench, where, route, detail["status"])


def test_PRSS_08(bench, remote):
    """After server recovery, detect an application that did not restart in Docker."""
    where, route, container = _deploy(bench, remote)
    _status(bench, route, "running", 20)
    bench.step = "Disable automatic restart for this container only"
    _inside("update", "--restart=no", container)
    with _outage(bench, remote):
        check(bench.api("GET", f"servers/{bench.server}")["settings"]["is_reachable"],
              "Localhost became unreachable while the second server was down")
    bench.step = "Check the container after the server restarts"
    check(_inside("inspect", "-f", "{{.State.Status}}", container) == "exited",
          "The fixture container did not stay stopped")
    detail = _status(bench, route, "exited", 70)
    _listed(bench, where, route, detail["status"])


def test_PRSS_09(bench, remote):
    """Serve an application from a Docker container only on the second server."""
    _, _, container = _deploy(bench, remote)
    bench.step = "Request the running application inside the second Docker host"
    page = _inside("exec", container, "wget", "-qO-", "http://127.0.0.1/")
    check("Welcome to nginx!" in page, "The application did not serve its default page")


def test_PRSS_10(bench, remote):
    """Start a healthy Redis database only on the second server."""
    data = _where(bench, remote) | {"image": REDIS}
    bench.step = "Create and start Redis on the second server"
    uuid = bench.api("POST", "databases/redis", 201, data)["uuid"]
    bench.api("POST", f"databases/{uuid}/start", 200, {})
    container = _remote_container(bench, uuid)
    bench.step = "Check Redis health in the second Docker daemon"
    wait(lambda: _inside("inspect", "-f", "{{.State.Health.Status}}", container) == "healthy",
         "a healthy Redis container", 35)


def test_PRSS_11(bench, remote):
    """Start both parts of a Compose service only on the second server."""
    _, uuid = _service(bench, _where(bench, remote), f"""services:
  web:
    image: {NGINX}
  cache:
    image: {REDIS}
""")
    _remote_container(bench, "web-" + uuid)
    _remote_container(bench, "cache-" + uuid)


def test_PRSS_12(bench, remote):
    """Route an HTTP domain through Traefik on the second server."""
    bench.step = "Start Traefik through the second server API"
    route = f"servers/{remote}/proxy"
    bench.api("PATCH", route, 200, {"proxy_type": "TRAEFIK"})
    wait(lambda: "coolify-proxy" in _inside("ps", "--format", "{{.Names}}").splitlines(),
         "Traefik on the second Docker host", 45)
    domain, marker = name() + ".example.com", name()
    _, _, container = _deploy(bench, remote, domain)
    bench.step = "Request the unique application page through the second server proxy"
    _inside("exec", container, "sh", "-c", 'printf %s "$1" > /usr/share/nginx/html/index.html', "sh", marker)
    url = "http://" + _address() + "/"

    def serves():
        try:
            response = httpx.get(url, headers={"Host": domain}, timeout=2, trust_env=False)
        except httpx.TransportError:
            return False
        return response.status_code == 200 and response.text == marker

    wait(serves, "the application marker through the second server proxy", 25)


def _destination(bench, server):
    rows = bench.api("GET", f"servers/{server}/destinations")
    return next(row["uuid"] for row in rows if row["network"] == "coolify")


def _both_hosts(bench, remote):
    app = _app(bench, _location(bench))
    _deployment(bench, app)
    primary = _one(docker, app)
    bench.step = "Attach the second destination to the running application"
    dest = _destination(bench, remote)
    route = app + "/destinations"
    bench.api("POST", route, 201, {"destination_uuid": dest})
    bench.step = "Deploy to the second destination only"
    target = route + "/" + dest
    result = bench.api("POST", target + "/deploy", 200, {})
    _finish(bench, result["deployment_uuid"])
    bench.step = "Compare the primary and additional application containers"
    check(_one(docker, app) == primary, "Deploying to the second server replaced the primary container")
    return app, target, primary, _one(_inside, app)


def test_PRSS_15(bench, remote):
    """Deploy to only the additional server and list the application on both servers."""
    app, _, _, _ = _both_hosts(bench, remote)
    bench.step = "Compare the two destinations with the two server inventories"
    rows = bench.api("GET", app + "/destinations")
    check(len(rows) == 2 and {r["server_uuid"]: r["is_primary"] for r in rows} ==
          {bench.server: True, remote: False}, "The application has the wrong primary or additional server")
    for server in (bench.server, remote):
        resources = bench.api("GET", f"servers/{server}/resources")
        check(sum(row["uuid"] == _uuid(app) for row in resources) == 1,
              "The application is missing or duplicated in a server inventory")


def test_PRSS_16(bench, remote):
    """Removing a live destination stops and removes only its copy of the application."""
    app, target, primary, other = _both_hosts(bench, remote)
    bench.step = "Remove the live additional destination through the API"
    bench.api("DELETE", target)
    rows = bench.api("GET", app + "/destinations")
    check(len(rows) == 1 and rows[0]["server_uuid"] == bench.server and rows[0]["is_primary"],
          "The application did not keep just the primary destination")
    bench.step = "Wait for removal of the original container on the detached server"
    # Allow one full minute between server checks and ten seconds of margin.
    state = ""
    try:
        wait(lambda: not _inside("ps", "-aq", "--filter", f"id={other}"), "the second container to disappear", 70)
    except CheckFailed:
        bench.step = "Check both servers and the original container state after 70 seconds"
        state = _inside("ps", "-a", "--filter", f"id={other}", "--format", "{{.State}}")
    check(_one(docker, app) == primary, "The primary container changed when the other server was detached")
    check(state != "running", "The original application container still runs on the detached server after 70s")
    check(not state, f"The original container remains on the detached server after 70s with Docker state {state}")
    check(not _app_ids(_inside, app, stopped=True), "Another application container remains on the detached server")


def test_PRSS_17(bench, remote):
    """Recover the primary application status after a stopped second destination is detached."""
    app, target, primary, other = _both_hosts(bench, remote)
    _status(bench, app, "running", 15)
    bench.step = "Stop only the second copy in Docker"
    _inside("stop", "-t", "5", other)
    check(not _app_ids(_inside, app) and _one(docker, app) == primary, "The two copies did not stop independently")
    _status(bench, app, "degraded", 70)
    bench.step = "Detach the stopped destination"
    bench.api("DELETE", target)
    _status(bench, app, "running", 10)
    check(_one(docker, app) == primary, "Detaching the stopped destination disturbed the primary container")


def _volume_app(bench, server, engine):
    route = _app(bench, _where(bench, server))
    _storage(bench, route, "/bench-data")
    _deployment(bench, route)
    container = _one(engine, route)
    marker = name()
    bench.step = "Write a unique file to the application volume"
    engine("exec", container, "sh", "-ec", 'echo "$1" > /bench-data/value', "sh", marker)
    check(engine("exec", container, "cat", "/bench-data/value") == marker, "The source file was not written")
    return route, marker


def _clone_across(bench, source, target):
    first, second = (docker, _inside) if source == bench.server else (_inside, docker)
    app, marker = _volume_app(bench, source, first)
    _status(bench, app, "running", 20)
    bench.step = "Clone the application and its volume data to the other server"
    data = dict(destination_uuid=_destination(bench, target), name=name(), clone_volumes=True)
    result = bench.api("POST", app + "/clone", 201, data)
    copy = "applications/" + result["uuid"]
    volumes = _mounted(bench, copy, "/bench-data")
    check(len(volumes) == 1, "The cloned application is missing its persistent storage")
    # The clone job transfers an archive over SSH before creating the destination volume.
    bench.step = "Wait for the background volume copy on the target server"
    wait(lambda: volumes[0]["name"] in second("volume", "ls", "-q").splitlines(), "the destination volume", 45)
    _deployment(bench, copy)
    bench.step = "Read the copied file and change only the clone"
    cloned = _one(second, copy)
    wait(lambda: second("exec", cloned, "sh", "-c", "cat /bench-data/value 2>/dev/null || true") == marker,
         "the copied marker in the clone's mounted volume", 10)
    second("exec", cloned, "sh", "-ec", "echo changed > /bench-data/value")
    bench.step = "Check that the original application came back with its own data"
    wait(lambda: _app_ids(first, app), "the running source after the copy", 25)
    check(first("exec", _one(first, app), "cat", "/bench-data/value") == marker,
          "The original application lost or shared its data")


def test_PRSS_18(bench, remote):
    """Clone a running application and its volume from localhost to the second server."""
    _clone_across(bench, bench.server, remote)


def test_PRSS_19(bench, remote):
    """Clone a running application and its volume from the second server to localhost."""
    _clone_across(bench, remote, bench.server)


def test_PRSS_20(bench, remote):
    """Keep a PostgreSQL backup and its test row on the database server."""
    data = _where(bench, remote) | {"image": POSTGRES}
    bench.step = "Start PostgreSQL on the second server"
    uuid = bench.api("POST", "databases/postgresql", 201, data)["uuid"]
    route = f"databases/{uuid}"
    bench.api("POST", route + "/start", 200, {})
    db = _remote_container(bench, uuid)
    wait(lambda: _inside("inspect", "-f", "{{.State.Health.Status}}", db) == "healthy", "healthy PostgreSQL", 30)
    bench.step = "Write a unique row before requesting the backup"
    marker = name()
    sql = f"CREATE TABLE probe_data (value text); INSERT INTO probe_data VALUES ('{marker}');"
    _inside("exec", db, "sh", "-ec",
            'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -Xq -v ON_ERROR_STOP=1 '
            '-U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"', "sh", sql)
    schedule = _schedule(bench, route)
    [record] = _successful(bench, schedule)
    bench.step = "Verify the backup filename on both servers and read only the test table"
    path = _path(record, "databases")
    check(not _file_exists(path), "The second server backup was written to localhost")
    try:
        table = docker("exec", BOX, "sh", "-ec",
                       'docker exec -i "$1" pg_restore --data-only --table=probe_data -f - < "$2"', "sh", db, path)
    except subprocess.CalledProcessError:
        raise CheckFailed("The second server backup is missing or unreadable by pg_restore") from None
    check(marker in table.splitlines(), "The backup on the second server does not contain the saved row")


def test_PRSS_21(bench, remote):
    """Run a scheduled task in the application on the second server."""
    _, route, container = _deploy(bench, remote)
    marker = name()
    task = _task(bench, route, f"echo {marker} > /tmp/second-task")
    try:
        bench.step = "Wait for the first scheduled minute on the second host"
        _outcome(bench, task, timeout=78)
        bench.step = "Check the task output in the selected container"
        value = _inside("exec", container, "sh", "-c", "cat /tmp/second-task 2>/dev/null || true")
        check(value == marker, "The successful scheduled task did not write to the second server")
    finally:
        bench.api("DELETE", task)


def test_PRSS_22(bench, remote):
    """Clean unused Docker volumes and networks only on the selected server."""
    _, app, container = _deploy(bench, remote)
    route = f"servers/{remote}/docker-cleanup"
    before = {row["uuid"] for row in bench.api("GET", route + "/executions")}
    bench.step = "Create unused volumes and networks with equal names on both Docker hosts"
    item = name()
    for engine in (docker, _inside):
        for kind in ("volume", "network"):
            engine(kind, "create", item)
    bench.step = "Run a manual cleanup only on the second server"
    bench.api("POST", route + "/run", 200, dict(delete_unused_volumes=True, delete_unused_networks=True))

    def finished():
        rows = bench.api("GET", route + "/executions")
        return next((r for r in rows if r["uuid"] not in before and r.get("finished_at")), None)

    record = wait(finished, "the completion of the second server cleanup", 65)
    check(record["status"] == "success", "The second server cleanup failed")
    bench.step = "Compare the matching Docker objects on both servers"
    for kind in ("volume", "network"):
        check(item not in _inside(kind, "ls", "--format", "{{.Name}}").splitlines(),
              f"The second server still has its unused {kind}")
        check(item in docker(kind, "ls", "--format", "{{.Name}}").splitlines(),
              f"The cleanup deleted the {kind} on localhost")
        docker(kind, "rm", item)
    check(_one(_inside, app) == container, "The cleanup disturbed the running application")


def test_PRSS_23(bench, remote):
    """Refuse ordinary server deletion while an application still runs there."""
    _, app, container = _deploy(bench, remote)
    bench.step = "Request server deletion without force"
    bench.api("DELETE", f"servers/{remote}", 400)
    bench.step = "Check that the refusal preserved the server, application and container"
    rows = bench.api("GET", f"servers/{remote}/resources")
    check(any(row["uuid"] == _uuid(app) for row in rows), "The refused deletion removed the application")
    check(_one(_inside, app) == container, "The refused deletion disturbed the application container")


@contextmanager
def _limits(bench, remote, second):
    bench.step = "Set the build limit of each server"
    limits = ((bench.server, 1), (remote, second))
    original = {}
    pending = []
    try:
        for server, limit in limits:
            route = f"servers/{server}"
            original[route] = bench.api("GET", route)["settings"]["concurrent_builds"]
            bench.api("PATCH", route, 201, {"concurrent_builds": limit})
        for server, limit in limits:
            check(int(bench.api("GET", f"servers/{server}")["settings"]["concurrent_builds"]) == limit,
                  "Saving one server limit changed the other server limit")
        yield pending
    finally:
        for uuid in pending:
            if bench.api("GET", "deployments/" + uuid)["status"] in ("queued", "pending", "in_progress"):
                bench.http.post(f"deployments/{uuid}/cancel", json={})
        for route, value in original.items():
            bench.api("PATCH", route, 201, {"concurrent_builds": value})


def _slow_app(bench, server, seconds):
    marker = name()
    source = f"FROM {NGINX}\nRUN sleep {seconds} && echo {marker} > /usr/share/nginx/html/index.html\n"
    return _app(bench, _where(bench, server), dockerfile=source), marker


def _helpers(engine):
    return set(engine("ps", "--format", "{{.Names}}").splitlines())


def _parallel(bench, remote, pending, seconds):
    local, local_marker = _slow_app(bench, bench.server, seconds)
    other, other_marker = _slow_app(bench, remote, seconds)
    for app in (local, other):
        pending.append(queue(bench, _uuid(app)))
    bench.step = "Observe both Docker build helpers at the same time"

    def overlap():
        check(all(bench.api("GET", "deployments/" + uuid)["status"] in ("queued", "pending", "in_progress")
                  for uuid in pending), "One deployment ended before the two build helpers overlapped")
        return pending[0] in _helpers(docker) and pending[1] in _helpers(_inside)

    wait(overlap, "one active build helper on each server", 45)
    return (local, local_marker), (other, other_marker)


def test_PRSS_25(bench, remote):
    """A single build slot on each server lets the two servers deploy at the same time."""
    with _limits(bench, remote, 1) as pending:
        first, second = _parallel(bench, remote, pending, 15)
        _finish(bench, *pending)
        bench.step = "Check both distinct build results in Docker"
        for engine, opposite, (app, marker) in ((docker, _inside, first), (_inside, docker, second)):
            check(not _app_ids(opposite, app, stopped=True), "A parallel deployment went to the wrong server")
            page = engine("exec", _one(engine, app), "wget", "-qO-", "http://127.0.0.1/")
            check(page == marker, "The parallel deployments served the wrong build result")


def test_PRSS_26(bench, remote):
    """A busy localhost queues work while the second server uses its second build slot."""
    with _limits(bench, remote, 2) as pending:
        local, _ = _slow_app(bench, bench.server, 2)
        other, _ = _slow_app(bench, remote, 8)
        _parallel(bench, remote, pending, 30)
        pending.append(queue(bench, _uuid(local)))
        pending.append(queue(bench, _uuid(other)))
        bench.step = "Compare a full one-slot server with a two-slot server"

        def admitted():
            active = _helpers(docker)
            check(pending[0] in active, "The local build ended before the slot comparison")
            check(pending[2] not in active and bench.api("GET", "deployments/" + pending[2])["status"] == "queued",
                  "Localhost admitted a second build while its only slot was busy")
            return {pending[1], pending[3]} <= _helpers(_inside)

        wait(admitted, "two active builds on the second server and one on localhost", 20)
        _finish(bench, *pending)
        bench.step = "Verify that both servers completed their second deployment"
        _one(docker, local)
        _one(_inside, other)


# This case consumes the session's second server. Keep it last in discovery order.
def test_PRSS_24(bench, remote):
    """Force deletion removes the server's application and volume but preserves localhost."""
    app, _ = _volume_app(bench, remote, _inside)
    container = _one(_inside, app)
    volume = _inside("inspect", "-f",
                     '{{range .Mounts}}{{if eq .Destination "/bench-data"}}{{.Name}}{{end}}{{end}}', container)
    check(volume and volume in _inside("volume", "ls", "-q").splitlines(), "No managed volume on the second server")
    bench.step = "Create an independent volume of the same name on localhost"
    check(volume not in docker("volume", "ls", "-q").splitlines(), "The local comparison volume already exists")
    docker("volume", "create", volume)
    try:
        bench.step = "Delete the second server with its resources"
        route = f"servers/{remote}"
        bench.api("DELETE", route + "?force=true&remove_resources_from_server=true")
        bench.step = "Verify that both resource records disappear"
        wait(lambda: bench.http.get(route).status_code == 404 and bench.http.get(app).status_code == 404,
             "removal of the server and its application", 60)
        bench.step = "Inspect both Docker daemons after server deletion"
        wait(lambda: not _app_ids(_inside, app, stopped=True), "removal of the application container", 15)
        wait(lambda: volume not in _inside("volume", "ls", "-q").splitlines(), "removal of the managed volume", 15)
        check(volume in docker("volume", "ls", "-q").splitlines(), "The deletion removed the local volume")
        check(bench.api("GET", f"servers/{bench.server}")["settings"]["is_reachable"],
              "The other server became unreachable after deletion")
    finally:
        if volume in docker("volume", "ls", "-q").splitlines():
            docker("volume", "rm", volume)
