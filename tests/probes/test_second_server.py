"""Compare a second SSH host with the runner's localhost server."""
import ipaddress
import subprocess
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..running import host
from .test_connections import _key_pair
from .test_running_databases import REDIS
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
    docker("run", "-d", "--init", "--privileged", "--tmpfs", "/run", "--network", "coolify",
           "--network-alias", ALIAS, "--name", BOX, BOX)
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
        # The scheduled container check runs once a minute, separately from SSH validation.
        detail = _status(bench, route, "exited", 70)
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
