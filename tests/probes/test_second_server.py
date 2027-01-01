"""Compare a second SSH host with the runner's localhost server."""
import ipaddress
import json
import os
import re
import subprocess
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

import httpx
import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import containers, create, encoded, queue, response_at, set_marker, verify
from ..running import host, inspect, running, service
from .test_config_resources import _document
from .test_connections import _key_pair
from .test_copies import _mounted, _mv_db_ready, _storage
from .test_git_sources import _source as _github_source
from .test_import_restore import _import
from .test_mounts import _mount, _update
from .test_notifications import channel, messages, one, webhook
from .test_page_actions import _button, _named, _visible_dialog
from .test_page_forms import settle, shown, visit
from .test_page_server_keys import _new_key, _server_key
from .test_previews import MAIN, Repository
from .test_queue import _queued, _status as _deployment_state
from .test_running_backups import POSTGRES, _db, _executions, _file_exists, _host_output, _path, _query, _schedule, _successful
from .test_running_databases import REDIS, _proxy as _db_proxy
from .test_running_parts import _execute, _executions as _task_history, _restart, _web
from .test_schedules import _outcome, _task
from .test_status import NGINX, _app, _deployment, _listed, _location, _service, _status, _uuid
from .test_storage_backups import ADDRESS as S3_ADDRESS, PORT as S3_PORT, _object, _valid_storage, _volume
from .test_volume_restore import _archive, _data, _execution, _members, _start as _start_backup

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
    registry_cases = {"PRSS-13", "PRSS-14", "PRSS-51", "PRSS-52", "PRSS-53"}
    publish = ["-p", "127.0.0.1:18500:18500"] if registry_cases & set(os.environ["CASES"].split()) else []
    docker("run", "-d", "--init", "--privileged", "--tmpfs", "/run", "--network", "coolify",
           "--network-alias", ALIAS, "--name", BOX, *publish, BOX)
    try:
        daemon = wait(_ready, "Docker on the second server", 25)
        check(daemon != docker("info", "--format", "{{.ID}}"), "Both servers use the same Docker daemon")
        yield _register(instance)
    finally:
        docker("rm", "-fv", BOX)


def _register(bench):
    bench.step = "Create the second server key through the API"
    private, public = _key_pair()
    key = bench.api("POST", "security/keys", 201, {"name": name(), "private_key": private})
    subprocess.run(["docker", "exec", "-i", BOX, "sh", "-c", "cat > /etc/ssh/bench.pub"],
                   input=public, text=True, capture_output=True, timeout=10, check=True)
    del private, public
    bench.step = "Register the second server without automatic validation"
    data = dict(name=name(), ip=_address(), port=22, user="root", private_key_uuid=key["uuid"],
                instant_validate=False, proxy_type="none")
    return bench.api("POST", "servers", 201, data)["uuid"]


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


@contextmanager
def _registry(bench, builder):
    bench.step = "Prepare the two hosts for one shared loopback registry"
    # Both implementations require a Docker config even for a registry without a login.
    config = """mkdir -p /root/.docker
test -f /root/.docker/config.json || printf '%s' '{"auths":{}}' > /root/.docker/config.json"""
    if builder != bench.server:
        docker("exec", BOX, "sh", "-ec", config)
    else:
        subprocess.run(["sudo", "-n", "sh", "-ec", config], check=True, capture_output=True, timeout=10)
    registry = _inside("run", "-d", "-p", "18500:5000", "registry:2.8.3")
    try:
        _registry_ready()
        yield registry
    finally:
        _inside("rm", "-fv", registry)


def _registry_ready():
    wait(lambda: (reply := response_at("http://127.0.0.1:18500/v2/")) and reply.status_code == 200,
         "the registry on the runner loopback interface", 15)


@contextmanager
def _builder(bench, builder):
    route = f"servers/{builder}"
    original = bench.api("GET", route)["settings"].get("server_role") or "both"
    with _registry(bench, builder) as registry:
        bench.step = "Make the empty server a dedicated build server"
        bench.api("PATCH", route, 201, {"server_role": "build"})
        try:
            yield registry
        finally:
            bench.api("PATCH", route, 201, {"server_role": original})


def _page_source(marker):
    return f"FROM {NGINX}\nRUN echo {marker} > /usr/share/nginx/html/index.html\n"


def _registry_app(bench, target, dedicated=True):
    marker = name()
    image = "localhost:18500/" + marker
    app = _app(bench, _where(bench, target), dockerfile=_page_source(marker), use_build_server=dedicated,
               docker_registry_image_name=image, docker_registry_image_tag="1")
    return app, image, marker


def _cross_build(bench, remote, builder, target):
    build = docker if builder == bench.server else _inside
    run = docker if target == bench.server else _inside
    app = None
    try:
        with _builder(bench, builder):
            app, image, marker = _registry_app(bench, target)
            _deployment(bench, app)
            bench.step = "Check the image on the builder and its contents on the deployment server"
            check(build("image", "ls", "-q", image), "The build server has no image for this deployment")
            check(not _app_ids(build, app, stopped=True), "The application was started on the build server")
            page = run("exec", _one(run, app), "wget", "-qO-", "http://127.0.0.1/")
            check(page == marker, "The deployment server did not serve the page from this build")
    finally:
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


def _published_digest(image):
    repository = image.split("/", 1)[1]
    accept = ("application/vnd.docker.distribution.manifest.v2+json, "
              "application/vnd.docker.distribution.manifest.list.v2+json, "
              "application/vnd.oci.image.manifest.v1+json, application/vnd.oci.image.index.v1+json")
    response = httpx.head(f"http://127.0.0.1:18500/v2/{repository}/manifests/latest",
                          headers={"Accept": accept}, timeout=5, trust_env=False)
    digest = response.headers.get("Docker-Content-Digest", "")
    check(response.status_code == 200 and digest.startswith("sha256:"),
          "The registry has no manifest digest for the published image")
    return digest


def _serving(engine, app, marker):
    ids = _app_ids(engine, app)
    if len(ids) != 1:
        return None
    try:
        value = engine("exec", ids[0], "wget", "-qO-", "http://127.0.0.1/")
    except subprocess.CalledProcessError:
        return None
    return ids[0] if value == marker else None


def _next_page(bench, app):
    marker = name()
    bench.step = "Save different page content without changing the image name or tag"
    bench.api("PATCH", app, 200, {"dockerfile": encoded(_page_source(marker))})
    return marker


def _built_release(bench, app, image, marker):
    _deployment(bench, app)
    bench.step = "Compare the builder, registry and live application"
    check(_inside("image", "ls", "-q", image), "The builder lacks the application image")
    check(not _app_ids(_inside, app, stopped=True), "A workload appeared on the build server")
    container = wait(lambda: _serving(docker, app, marker), "the new page on localhost", 15)
    return container, _published_digest(image)


def test_PRSS_51(bench, remote):
    """Rebuild a tag on the second server and replace the cached release on localhost."""
    with _builder(bench, remote):
        app, image, first = _registry_app(bench, bench.server)
        original, digest = _built_release(bench, app, image, first)
        old_image = docker("inspect", "-f", "{{.Image}}", original)
        changed = _next_page(bench, app)
        current, updated = _built_release(bench, app, image, changed)
        check(digest != updated, "The registry still points at the original manifest")
        check(original != current and docker("inspect", "-f", "{{.Image}}", current) != old_image,
              "The deployment host kept the previous image after the tag changed")


def test_PRSS_52(bench, remote):
    """Keep the live release during a failed registry push and deploy the same change after recovery."""
    with _builder(bench, remote) as registry:
        app, image, first = _registry_app(bench, bench.server)
        original, digest = _built_release(bench, app, image, first)
        changed = _next_page(bench, app)
        bench.step = "Stop only the registry while the builder and localhost remain reachable"
        _inside("stop", "-t", "5", registry)
        check(response_at("http://127.0.0.1:18500/v2/") is None, "The registry still accepts requests")
        _deployment(bench, app, expected="failed")
        check(_serving(docker, app, first) == original, "The failed push disturbed the live application")
        bench.step = "Restart the same registry and retry the failed release"
        _inside("start", registry)
        _registry_ready()
        check(_published_digest(image) == digest, "The failed release changed the published tag")
        current, updated = _built_release(bench, app, image, changed)
        check(current != original and updated != digest, "The retry did not publish and deploy a new release")


def test_PRSS_53(bench, remote):
    """Deploy once on the primary and serve the same changed registry image on both servers."""
    with _registry(bench, bench.server):
        app, image, first = _registry_app(bench, bench.server, dedicated=False)
        _deployment(bench, app)
        wait(lambda: _serving(docker, app, first), "the original release on the primary", 15)
        original = _published_digest(image)
        bench.step = "Attach the second host without requesting a separate deployment"
        bench.api("POST", app + "/destinations", 201, {"destination_uuid": _destination(bench, remote)})
        changed = _next_page(bench, app)
        _deployment(bench, app)
        bench.step = "Verify the new page on both hosts after one deployment request"
        check(original != _published_digest(image), "The primary did not replace the registry image")
        wait(lambda: _serving(docker, app, changed) and _serving(_inside, app, changed),
             "the new page on both Docker hosts", 55)
        _status(bench, app, "running", 30)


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


def _proxy(bench, remote):
    bench.step = "Start Traefik through the second server API"
    route = f"servers/{remote}/proxy"
    bench.api("PATCH", route, 200, {"proxy_type": "TRAEFIK"})
    wait(lambda: "coolify-proxy" in _inside("ps", "--format", "{{.Names}}").splitlines(),
         "Traefik on the second Docker host", 45)


def _request_page(bench, domain, marker):
    bench.step = "Request the unique application page through the second server proxy"
    url = "http://" + _address() + "/"

    def serves():
        try:
            response = httpx.get(url, headers={"Host": domain}, timeout=2, trust_env=False)
        except httpx.TransportError:
            return False
        return response.status_code == 200 and response.text == marker

    wait(serves, "the application marker through the second server proxy", 25)


def test_PRSS_12(bench, remote):
    """Route an HTTP domain through Traefik on the second server."""
    _proxy(bench, remote)
    domain, marker = name() + ".example.com", name()
    _, _, container = _deploy(bench, remote, domain)
    _inside("exec", container, "sh", "-c", 'printf %s "$1" > /usr/share/nginx/html/index.html', "sh", marker)
    _request_page(bench, domain, marker)


def _destination(bench, server):
    rows = bench.api("GET", f"servers/{server}/destinations")
    return next(row["uuid"] for row in rows if row["network"] == "coolify")


def _deploy_copy(bench, target):
    bench.step = "Deploy to the second destination only"
    result = bench.api("POST", target + "/deploy", 200, {})
    _finish(bench, result["deployment_uuid"])


def _both_hosts(bench, remote, app=None):
    app = app or _app(bench, _location(bench))
    _deployment(bench, app)
    primary = _one(docker, app)
    bench.step = "Attach the second destination to the running application"
    dest = _destination(bench, remote)
    route = app + "/destinations"
    bench.api("POST", route, 201, {"destination_uuid": dest})
    target = route + "/" + dest
    _deploy_copy(bench, target)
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


def _copy_volume(bench, app, target, second, mount):
    _status(bench, app, "running", 20)
    bench.step = "Clone the application and its volume data to the other server"
    data = dict(destination_uuid=_destination(bench, target), name=name(), clone_volumes=True)
    result = bench.api("POST", app + "/clone", 201, data)
    copy = "applications/" + result["uuid"]
    volumes = _mounted(bench, copy, mount)
    check(len(volumes) == 1, "The cloned application is missing its persistent storage")
    # The clone job transfers an archive over SSH before creating the destination volume.
    bench.step = "Wait for the background volume copy on the target server"
    wait(lambda: volumes[0]["name"] in second("volume", "ls", "-q").splitlines(), "the destination volume", 45)
    _deployment(bench, copy)
    return copy


def _clone_across(bench, source, target):
    first, second = (docker, _inside) if source == bench.server else (_inside, docker)
    app, marker = _volume_app(bench, source, first)
    copy = _copy_volume(bench, app, target, second, "/bench-data")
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


def _pg_query(db, sql):
    return _inside("exec", db, "sh", "-ec",
                   'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -XAtq -v ON_ERROR_STOP=1 '
                   '-U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"', "sh", sql)


def _second_postgres(bench, remote, *, config=None, **fields):
    data = _where(bench, remote) | {"image": POSTGRES} | fields
    bench.step = "Start PostgreSQL on the second server"
    uuid = bench.api("POST", "databases/postgresql", 201, data)["uuid"]
    route = f"databases/{uuid}"
    if config:
        bench.api("POST", route + "/envs", 201, dict(key="PRSS_VALUE", value=config))
        bench.api("POST", route + "/storages", 201, dict(type="file", mount_path="/probe.txt", content=config))
    bench.api("POST", route + "/start", 200, {})
    db = _remote_container(bench, uuid)
    wait(lambda: _inside("inspect", "-f", "{{.State.Health.Status}}", db) == "healthy", "healthy PostgreSQL", 30)
    bench.step = "Write a unique row on the second server"
    marker = name()
    sql = f"CREATE TABLE probe_data (value text); INSERT INTO probe_data VALUES ('{marker}');"
    _pg_query(db, sql)
    return route, db, marker


def _second_backup(bench, remote):
    route, db, marker = _second_postgres(bench, remote)
    schedule = _schedule(bench, route)
    [record] = _successful(bench, schedule)
    bench.step = "Verify the backup filename on both servers and read only the test table"
    path = _path(record, "databases")
    check(not _file_exists(path), "The second server backup was written to localhost")
    return db, marker, path


def _archive_row(db, marker, path):
    try:
        table = docker("exec", BOX, "sh", "-ec",
                       'docker exec -i "$1" pg_restore --data-only --table=probe_data -f - < "$2"', "sh", db, path)
    except subprocess.CalledProcessError:
        raise CheckFailed("The second server backup is missing or unreadable by pg_restore") from None
    check(marker in table.splitlines(), "The backup on the second server does not contain the saved row")


def test_PRSS_20(bench, remote):
    """Keep a PostgreSQL backup and its test row on the database server."""
    _archive_row(*_second_backup(bench, remote))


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


def test_PRSS_27(bench, remote):
    """Serve the original domain and volume from a clone after deleting the localhost application."""
    _proxy(bench, remote)
    mount, domain, marker = "/usr/share/nginx/html", name() + ".example.com", name()
    app = _app(bench, _location(bench), domains="http://" + domain)
    _storage(bench, app, mount)
    _deployment(bench, app)
    bench.step = "Write the source page and verify its domain on localhost"
    docker("exec", _one(docker, app), "sh", "-ec", 'printf %s "$1" > /usr/share/nginx/html/index.html', "sh", marker)
    check(domain in _domains(bench, bench.server), "The original domain is missing on localhost")
    copy = _copy_volume(bench, app, remote, _inside, mount)
    bench.step = "Check the page in the copied volume before deleting the source"
    cloned = _one(_inside, copy)
    wait(lambda: _inside("exec", cloned, "sh", "-c", "cat /usr/share/nginx/html/index.html 2>/dev/null || true")
         == marker, "the page in the copied volume", 10)
    wait(lambda: _app_ids(docker, app), "the source to resume after copying", 25)
    bench.step = "Delete the original application and wait for its container to disappear"
    bench.api("DELETE", app + "?delete_volumes=true&docker_cleanup=false")
    wait(lambda: bench.http.get(app).status_code == 404 and not _app_ids(docker, app, stopped=True),
         "removal of the original application and container", 40)
    bench.step = "Assign the original domain to the clone and redeploy it"
    bench.api("PATCH", copy, 200, {"domains": "http://" + domain, "is_force_https_enabled": False})
    _deployment(bench, copy)
    check(domain not in _domains(bench, bench.server) and _domains(bench, remote).get(domain) == _address(),
          "The domain did not move to the second server")
    check(not _app_ids(docker, copy, stopped=True), "A clone container appeared on localhost")
    _request_page(bench, domain, marker)


def _volume_files(engine, volume, kind):
    # Inspect the directory directly. Mounting a missing volume would create it.
    if volume not in engine("volume", "ls", "-q").splitlines():
        return None
    root = engine("volume", "inspect", "-f", "{{.Mountpoint}}", volume)
    check(root.startswith("/") and root.endswith("/_data"), "Unexpected Docker volume mountpoint")
    args = ("find", root, "-maxdepth", "2", "-type", "f", "-printf", "%P\\n")
    names = docker("exec", BOX, *args) if engine is _inside else _host_output(*args).decode()
    files = set(names.splitlines())
    if kind == "postgresql":
        return files & {"PG_VERSION", "global/pg_control"}
    return files


def _files_label(files):
    if files is None:
        return "absent"
    return "present [" + (", ".join(sorted(files)) or "empty") + "]"


def _database_copy(bench, route, target, kind, create_copy=None):
    engine = docker if target == bench.server else _inside
    mount = "/data" if kind == "redis" else "/var/lib/postgresql/data"
    required = {"dump.rdb"} if kind == "redis" else {"PG_VERSION", "global/pg_control"}
    source = _uuid(route)
    [original] = _mounted(bench, route, mount)
    saved = _volume_files(_inside, original["name"], kind)
    check(saved is not None and required <= saved,
          f"Source {mount} lacks the saved files. Source volume {_files_label(saved)}. Clone not requested")
    started = _inside("inspect", "-f", "{{.State.StartedAt}}", source)
    bench.step = "Clone the database and locate its volume on both servers before the first start"
    if create_copy:
        copy = create_copy()
    else:
        data = dict(destination_uuid=_destination(bench, target), name=name(), clone_volumes=True)
        copy = "databases/" + bench.api("POST", route + "/clone", 201, data)["uuid"]
    [storage] = _mounted(bench, copy, mount)
    volume = storage["name"]
    check(volume != original["name"], "The clone and source have the same managed volume name")

    def resumed():
        try:
            state = _inside("inspect", "-f", "{{.State.Status}} {{.State.StartedAt}}", source)
        except subprocess.CalledProcessError:
            return False  # The source container can be absent while the worker copies its data.
        return state.startswith("running ") and state != "running " + started

    def ready():
        return resumed() and required <= (_volume_files(engine, volume, kind) or set())

    try:
        wait(ready, "the copied files and a restarted source", 75)
    except CheckFailed:
        # A failed copy also restarts the source. Record the evidence before Docker can create a fresh volume.
        pass
    restarted = resumed()
    destination = _volume_files(engine, volume, kind)
    misplaced = _volume_files(_inside, volume, kind) if engine is docker else None
    details = (f"Before start, destination volume {_files_label(destination)}. "
               f"Source {'SAVE dump.rdb' if kind == 'redis' else 'PG_VERSION and pg_control'} present. "
               f"Source restarted={'yes' if restarted else 'no'}.")
    if engine is docker:
        details += f" Clone volume on source {_files_label(misplaced)}."
    # The worker starts the source only after the copy step. If it copied to the wrong
    # server, also require the completed files there and no active writer before testing GET.
    copied = required <= (destination or set())
    wrong_host = required <= (misplaced or set())
    idle = not any(daemon("ps", "-q", "--filter", "volume=" + volume) for daemon in (_inside, docker))
    read = "GET" if kind == "redis" else "SELECT"
    check(restarted and idle and (copied or wrong_host),
          f"{details} Copy completion unverified. {read} not run")
    bench.step = "Start the clone after the volume copy and wait for its database"
    try:
        bench.api("POST", copy + "/start", 200, {})
        if engine is docker:
            _mv_db_ready(bench, copy, kind)
        else:
            db = _remote_container(bench, _uuid(copy))
            wait(lambda: _inside("inspect", "-f", "{{.State.Health.Status}}", db) == "healthy",
                 "healthy Redis clone", 35)
    except CheckFailed as error:
        raise CheckFailed(f"{details} {read} not run. {error}") from None
    after = _volume_files(engine, volume, kind)
    details += f" After start, destination volume {_files_label(after)}."
    return _uuid(copy), copied and misplaced is None, details


def _redis(engine, container, *args):
    try:
        return engine("exec", container, "sh", "-ec", 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --raw -e "$@"',
                      "probe", *args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The Redis query failed") from None


def _clone_redis(bench, remote, target, page=None, environment=False):
    bench.step = "Start Redis on the second server"
    data = _where(bench, remote) | {"image": REDIS}
    uuid = bench.api("POST", "databases/redis", 201, data)["uuid"]
    route = "databases/" + uuid
    bench.api("POST", route + "/start", 200, {})
    _remote_container(bench, uuid)
    _status(bench, route, "running", 75)

    bench.step = "Persist a marker on the source before copying Redis"
    marker, changed = name(), name()
    wait(lambda: _inside("inspect", "-f", "{{.State.Health.Status}}", uuid) == "healthy", "healthy Redis", 35)
    check(_redis(_inside, uuid, "SET", "probe", marker) == "OK" and _redis(_inside, uuid, "SAVE") == "OK"
          and _redis(_inside, uuid, "GET", "probe") == marker, "Redis did not persist the source key")

    def dashboard():
        return _dashboard_clone(bench, page, data, uuid, environment)

    clone, placed, details = _database_copy(bench, route, target, "redis", dashboard if page else None)
    engine = docker if target == bench.server else _inside
    bench.step = "Read the key from the clone before changing it"
    try:
        value = _redis(engine, clone, "GET", "probe")
    except CheckFailed:
        raise CheckFailed(f"{details} GET returned an error") from None
    result = "the saved value" if value == marker else "another value" if value else "empty"
    check(placed and value == marker, f"{details} GET returned {result}")
    check(_redis(engine, clone, "SET", "probe", changed) == "OK" and
          _redis(engine, clone, "GET", "probe") == changed, "The Redis clone did not keep its update")
    check(_redis(_inside, uuid, "GET", "probe") == marker, "Updating the clone changed the original Redis key")


def test_PRSS_28(bench, remote):
    """Copy a Redis volume to localhost and keep writes on the two servers independent."""
    _clone_redis(bench, remote, bench.server)


def test_PRSS_37(bench, remote):
    """Clone Redis on the second server itself and verify the saved key and independent writes."""
    _clone_redis(bench, remote, remote)


def test_PRSS_38(bench, remote):
    """Clone a PostgreSQL volume from the second server to localhost and read the original row."""
    route, _, marker = _second_postgres(bench, remote)
    _status(bench, route, "running", 75)
    clone, placed, details = _database_copy(bench, route, bench.server, "postgresql")
    bench.step = "Read the saved PostgreSQL table on localhost"
    try:
        table = _query(clone, "postgresql", "SELECT to_regclass('public.probe_data')")
        value = _query(clone, "postgresql", "SELECT value FROM probe_data") if table else None
    except CheckFailed:
        raise CheckFailed(f"{details} SELECT returned an error") from None
    result = "the saved row" if value == marker else "different data" if table else "no table"
    check(placed and value == marker, f"{details} SELECT found {result}")
    check(_pg_query(_uuid(route), "SELECT value FROM probe_data") == marker, "The source lost its PostgreSQL row")


def test_PRSS_29(bench, remote):
    """Restore a second-server PostgreSQL backup on localhost without changing the source database."""
    db, marker, path = _second_backup(bench, remote)
    bench.step = "Change the source row after the backup"
    changed = name()
    _pg_query(db, f"UPDATE probe_data SET value = '{changed}'")
    target, local = _db(bench)
    with TemporaryDirectory() as directory:
        bench.step = "Transfer the completed archive to localhost for a server file import"
        archive = Path(directory) / Path(path).name
        docker("cp", BOX + ":" + path, str(archive))
        check(archive.is_file() and archive.stat().st_size > 0, "The transferred backup is empty")
        check(_import(bench, target, str(archive)) == "finished", "The import on localhost failed")
    bench.step = "Compare the restored snapshot with the later row on the second server"
    sql = "SELECT value FROM probe_data"
    check(_query(local, "postgresql", sql) == marker, "Localhost did not restore the row from the backup")
    check(_pg_query(db, sql) == changed, "The import replaced data on the source server")


def test_PRSS_30(bench, remote):
    """Run a scheduled task only in the second server's worker when both services have a worker."""
    compose = f"""services:
  web:
    image: {NGINX}
  worker:
    image: {NGINX}
"""
    _, local_id = _service(bench, _location(bench), compose)
    other, other_id = _service(bench, _where(bench, remote), compose)
    wait(lambda: {"web-" + local_id, "worker-" + local_id} <= _helpers(docker),
         "both localhost service containers", 35)
    _status(bench, other, "running", 75)
    worker = _remote_container(bench, "worker-" + other_id)
    sibling = _remote_container(bench, "web-" + other_id)
    marker = name()
    task = _task(bench, other, f"echo {marker} > /tmp/worker-task", container="worker")
    try:
        bench.step = "Wait for the scheduled minute and compare the two services"
        _outcome(bench, task, timeout=78)
        read = ("sh", "-c", "cat /tmp/worker-task 2>/dev/null || true")
        check(_inside("exec", worker, *read) == marker, "The second server worker did not run its task")
        check(not _inside("exec", sibling, *read), "The web container ran the worker task")
        for part in ("worker-", "web-"):
            check(not docker("exec", part + local_id, *read), "The second server task also ran on localhost")
    finally:
        bench.api("DELETE", task)


def test_PRSS_31(bench, remote):
    """Recover a build slot after the second server goes offline during a deployment."""
    app, marker = _slow_app(bench, remote, 15)
    control = _app(bench, _location(bench))
    with _limits(bench, remote, 1) as pending:
        interrupted = queue(bench, _uuid(app))
        pending.append(interrupted)
        bench.step = "Wait for the deployment to run on the second server before stopping it"
        wait(lambda: interrupted in _helpers(_inside) and _deployment_state(bench, interrupted) == "in_progress",
             "an active deployment and its second server helper", 35)
        with _outage(bench, remote):
            bench.step = "Deploy a control application while the second server is down"
            pending.append(queue(bench, _uuid(control)))
            _finish(bench, pending[-1])
            primary = _one(docker, control)
        bench.step = "Check the interrupted deployment after SSH and Docker recover"
        wait(lambda: _deployment_state(bench, interrupted) not in ("queued", "pending", "in_progress"),
             "a final state for the interrupted deployment", 45)
        check(_deployment_state(bench, interrupted) == "failed",
              "The interrupted deployment did not end as failed")
        check(not _app_ids(_inside, app), "The interrupted first build left a running application")
        pending.append(queue(bench, _uuid(app)))
        _finish(bench, pending[-1])
        bench.step = "Read the new build on the recovered server and verify the control container"
        page = _inside("exec", _one(_inside, app), "wget", "-qO-", "http://127.0.0.1/")
        check(page == marker, "The recovered server did not serve the new deployment")
        check(_one(docker, control) == primary and not _app_ids(docker, app, stopped=True),
              "The retry changed localhost or ran on the wrong host")


def test_PRSS_32(bench, remote):
    """Change SSH address and port with a live volume and redeploy on the same Docker host."""
    app, marker = _volume_app(bench, remote, _inside)
    original = _one(_inside, app)
    route = f"servers/{remote}"
    before = bench.api("GET", route)
    try:
        bench.step = "Switch to the second SSH port and the server's Docker network alias"
        bench.api("PATCH", route, 201, {"ip": ALIAS, "port": 2222})
        current = _validate(bench, remote, True)
        check(current["ip"] == ALIAS and int(current["port"]) == 2222, "The new SSH endpoint was not saved")
        check(_one(_inside, app) == original, "Editing the SSH endpoint replaced the live application")
        _deployment(bench, app)
        bench.step = "Read the original volume from the replacement container on the second host"
        replacement = _remote_container(bench, _uuid(app) + "-.*", 15)
        check(replacement != original, "The application was not redeployed through the new endpoint")
        check(_inside("exec", replacement, "sh", "-c", "cat /bench-data/value 2>/dev/null || true") == marker,
              "The redeployed container lost its data after the SSH change")
        _status(bench, app, "running", 25)
        rows = bench.api("GET", route + "/resources")
        check(sum(row["uuid"] == _uuid(app) for row in rows) == 1, "The SSH change lost or duplicated the application")
    finally:
        step = bench.step
        bench.api("PATCH", route, 201, {"ip": before["ip"], "port": before["port"]})
        _validate(bench, remote, True)
        bench.step = step


def test_PRSS_33(bench, remote):
    """Redeploy an edited file mount to the additional server and keep the primary container."""
    app = _app(bench, _location(bench))
    path = "/usr/share/nginx/html/fixture.txt"
    original, edited = name(), name()
    storage = _mount(bench, _uuid(app), path, content=original)
    _, target, primary, other = _both_hosts(bench, remote, app)
    read = ("sh", "-c", 'cat "$1" 2>/dev/null || true', "sh", path)
    bench.step = "Check the initial managed file in both containers"
    for engine, container in ((docker, primary), (_inside, other)):
        check(engine("exec", container, *read) == original,
              "The managed file is absent or wrong before the edit")
    _update(bench, _uuid(app), storage, content=edited)
    _deploy_copy(bench, target)
    bench.step = "Read the edited mount inside the replacement container on the second server"
    replacement = _one(_inside, app)
    check(_one(docker, app) == primary and replacement != other, "The wrong destination was redeployed")
    check(_inside("exec", replacement, *read) == edited, "The additional server did not mount the edited file")


def test_PRSS_34(bench, remote):
    """Refresh the additional server's .env and runtime value without redeploying localhost."""
    app = _app(bench, _location(bench))
    original, edited = name(), name()
    data = dict(key="PRSS_VALUE", value=original, is_runtime=True, is_buildtime=False)
    bench.api("POST", app + "/envs", 201, data)
    _, target, primary, other = _both_hosts(bench, remote, app)
    path = "/data/coolify/applications/" + _uuid(app) + "/.env"
    read = ("sh", "-c", 'printf %s "$PRSS_VALUE"')
    bench.step = "Verify the original runtime value on both servers"
    for engine, container in ((docker, primary), (_inside, other)):
        check(engine("exec", container, *read) == original,
              "The original variable did not reach both servers")
    bench.api("PATCH", app + "/envs", 201, data | {"value": edited})
    _deploy_copy(bench, target)
    bench.step = "Compare the two running values and the second server's .env file"
    replacement = _one(_inside, app)
    check(replacement != other and _one(docker, app) == primary, "The wrong container was replaced")
    check(docker("exec", primary, *read) == original,
          "The additional deployment changed the primary container's environment")
    check(_inside("exec", replacement, *read) == edited,
          "The second server kept the old runtime variable")
    # Only read the generated test value. Never include the environment file in a report.
    line = docker("exec", BOX, "sh", "-c", 'grep "^PRSS_VALUE=" "$1" || true', "sh", path)
    check(edited in line and original not in line, "The generated .env file did not replace the old value")


def test_PRSS_35(bench, remote):
    """Free one of two busy servers and start only that server's queued build."""
    with _limits(bench, remote, 1) as pending:
        local, _ = _slow_app(bench, bench.server, 2)
        other, _ = _slow_app(bench, remote, 8)
        _parallel(bench, remote, pending, 35)
        local_busy, second_busy = pending
        local_next = _queued(bench, pending, _uuid(local))
        second_next = _queued(bench, pending, _uuid(other))
        bench.step = "Cancel the second server build while localhost still has a full queue"
        bench.api("POST", f"deployments/{second_busy}/cancel", 200, {})

        def admitted():
            active = _helpers(docker)
            check(local_busy in active, "The localhost build ended before the queue comparison")
            check(local_next not in active and _deployment_state(bench, local_next) == "queued",
                  "Freeing the second server also released a busy localhost slot")
            return second_next in _helpers(_inside)

        wait(admitted, "only the second server to start its next build", 25)
        _finish(bench, local_busy, local_next, second_next)
        bench.step = "Check the cancelled job and the two completed applications"
        check(_deployment_state(bench, second_busy) == "cancelled-by-user", "The cancelled build restarted")
        _one(docker, local)
        _one(_inside, other)


def _on_server(bench, server, uuid):
    return any(row["uuid"] == uuid for row in bench.api("GET", f"servers/{server}/resources"))


def _clone_choice(bench, page, field, label=None):
    # Each listbox keeps its options visible briefly during the closing animation.
    selector = "#clone-resource-" + field
    bench.step = "Open the clone " + field + " list"
    trigger = shown(page.locator(selector + "-trigger"), "the " + field + " button")
    wait(trigger.is_enabled, "an enabled " + field + " button", 10)
    trigger.press("Enter")
    bench.step = "Select the localhost " + field + " in its own list"
    panel = page.locator(selector + "-panel")
    options = panel.get_by_role("option")
    if label:
        options = options.filter(has_text=label)
    choice = shown(options, "the localhost " + field + " option")
    check(options.count() == 1, "The clone " + field + " selection is ambiguous")
    selected = choice.inner_text().strip()
    choice.press("Enter")
    wait(lambda: not panel.is_visible() and selected in trigger.inner_text(),
         "the selected " + field + " on the closed button", 10)


def _dashboard_clone(bench, page, data, source, environment):
    project, env = data["project_uuid"], data["environment_uuid"]
    base = f"/project/{project}/environment/{env}"
    visit(bench, page, base + ("/clone" if environment else f"/database/{source}/resource-operations"))
    bench.step = "Select Clone volume data before choosing the destination"
    shown(page.get_by_role("checkbox", name="Clone volume data"), "the volume checkbox").check()
    settle(page)
    if environment:
        bench.step = "Choose localhost for the new environment"
        label, action = name(), "Clone to environment"
        shown(page.get_by_label("New name", exact=True), "the environment name input").fill(label)
        choices = page.locator("button.clone-destinations-table-grid").filter(has_text="localhost")
        shown(choices, "the localhost destination").click()
    else:
        action = "Clone resource"
        _clone_choice(bench, page, "server", "localhost")
        _clone_choice(bench, page, "destination")
    settle(page)
    bench.step = "Confirm the temporary stop and volume copy"
    shown(_button(page, action), action).click()
    dialog = shown(_visible_dialog(page), "the volume copy confirmation")
    if _button(dialog, "Continue").first.is_visible():
        _button(dialog, "Continue").click()
    shown(_button(dialog, action), "the final clone action").click()
    bench.step = "Identify the new database by environment and server"
    if environment:
        row = wait(lambda: _named(bench.api("GET", f"projects/{project}/environments"), label),
                   "the cloned environment", 30)
        env = row["uuid"]

    def copies():
        rows = bench.api("GET", f"projects/{project}/{env}").get("redis") or []
        return [row["uuid"] for row in rows if row["uuid"] != source]

    ids = wait(copies, "a new Redis database in the selected environment", 30)
    check(len(ids) == 1 and _on_server(bench, bench.server, ids[0]),
          "The dashboard did not assign one new database to localhost")
    return "databases/" + ids[0]


def test_PRSS_39(bench, remote, page):
    """Clone Redis to localhost in the dashboard and check the saved key and both Docker hosts."""
    _clone_redis(bench, remote, bench.server, page)


def test_PRSS_40(bench, remote, page):
    """Clone an environment to localhost in the dashboard and read its saved Redis key."""
    _clone_redis(bench, remote, bench.server, page, environment=True)


def _local_clone(bench, route, volumes=False):
    data = dict(destination_uuid=_destination(bench, bench.server), name=name(), clone_volumes=volumes)
    bench.step = "Create a clone on localhost"
    uuid = bench.api("POST", route + "/clone", 201, data)["uuid"]
    check(uuid != _uuid(route), "The clone API returned the original UUID")
    return route.split("/")[0] + "/" + uuid


def _read_file(engine, container, path):
    return engine("exec", container, "sh", "-c", 'cat "$1" 2>/dev/null || true', "sh", path)


def _volume_service(bench, remote):
    marker = name()
    route, uuid = _service(bench, _where(bench, remote), f"""services:
  web:
    image: {NGINX}
    environment:
      PRSS_VALUE: {marker}
    volumes:
      - state:/probe
      - type: bind
        source: ./probe.txt
        target: /probe.txt
        content: '{marker}'
volumes:
  state: {{}}
""")
    source = _remote_container(bench, "web-" + uuid)
    _inside("exec", source, "sh", "-ec", 'echo "$1" > /probe/value', "sh", marker)
    _check_service_data(_inside, source, marker)
    _status(bench, route, "running", 55)
    return route, marker


def _check_service_data(engine, container, marker):
    check(_read_file(engine, container, "/probe/value") == marker, "The service volume lost its marker")
    _check_config(engine, container, marker)


def _local_service(bench, route):
    bench.api("POST", route + "/start", 200, {})
    return running(bench, "web-" + _uuid(route))["Id"]


def test_PRSS_41(bench, remote):
    """Clone a service to localhost and verify its volume, mounted file and independent writes."""
    route, marker = _volume_service(bench, remote)
    copy = _local_clone(bench, route, volumes=True)
    [storage] = _mounted(bench, copy, "/probe")
    volume = storage["name"]
    bench.step = "Find the service marker on localhost before starting the clone"
    wait(lambda: "value" in (_volume_files(docker, volume, "service") or set()),
         "the copied service file on localhost", 55)
    check(_volume_files(_inside, volume, "service") is None, "A clone volume also appeared on the source")
    clone = _local_service(bench, copy)
    _check_service_data(docker, clone, marker)
    docker("exec", clone, "sh", "-ec", "echo changed > /probe/value")
    source = _remote_container(bench, "web-" + _uuid(route))
    _check_service_data(_inside, source, marker)


def test_PRSS_42(bench, remote):
    """Clone an application file mount across servers and edit only the localhost copy."""
    route = _app(bench, _where(bench, remote))
    marker, changed = name(), name()
    _mount(bench, _uuid(route), "/probe.txt", content=marker)
    _deployment(bench, route)
    source = _one(_inside, route)
    check(_read_file(_inside, source, "/probe.txt") == marker, "The original file mount was not ready")
    copy = _local_clone(bench, route)
    _deployment(bench, copy)
    check(_read_file(docker, _one(docker, copy), "/probe.txt") == marker, "The clone lost its file content")
    files = bench.api("GET", copy + "/storages")["file_storages"]
    mounts = [row for row in files if row["mount_path"] == "/probe.txt"]
    check(len(mounts) == 1, "The clone has no unique editable file mount")
    _update(bench, _uuid(copy), mounts[0]["uuid"], content=changed)
    _deployment(bench, copy)
    check(_read_file(docker, _one(docker, copy), "/probe.txt") == changed, "The cloned mount ignored the edit")
    check(_read_file(_inside, source, "/probe.txt") == marker, "The clone edit changed the original file")


def test_PRSS_43(bench, remote):
    """Clone Redis configuration and a managed file to localhost without copying any volume data."""
    marker = name()
    data = _where(bench, remote) | dict(image=REDIS, redis_conf=encoded("tcp-keepalive 77\n"))
    uuid = bench.api("POST", "databases/redis", 201, data)["uuid"]
    route = "databases/" + uuid
    bench.api("POST", route + "/storages", 201, dict(type="file", mount_path="/probe.txt", content=marker))
    bench.api("POST", route + "/start", 200, {})
    _remote_container(bench, uuid)
    wait(lambda: _inside("inspect", "-f", "{{.State.Health.Status}}", uuid) == "healthy", "healthy Redis", 35)

    def verify(engine, container):
        config = _redis(engine, container, "CONFIG", "GET", "tcp-keepalive").splitlines()
        mounted = _read_file(engine, container, "/probe.txt") == marker
        custom = config == ["tcp-keepalive", "77"]
        check(mounted and custom, f"Redis managed file correct={mounted}, custom configuration active={custom}")

    bench.step = "Read the original file and active Redis setting"
    verify(_inside, uuid)
    copy = _local_clone(bench, route)
    bench.api("POST", copy + "/start", 200, {})
    clone = _mv_db_ready(bench, copy, "redis")
    bench.step = "Read the file and active Redis setting on localhost"
    verify(docker, clone)


@contextmanager
def _watched_app(bench, remote):
    # Prove the team's webhook reaches this job before testing a missing failure notification.
    path = webhook(bench, "deployment_success")
    try:
        app, marker = _volume_app(bench, remote, _inside)
        one(bench, path, "deployment_success", seconds=35, application_uuid=_uuid(app))
        title = _status(bench, app, "running", 25)["name"]
        [volume] = _mounted(bench, app, "/bench-data")
        yield app, marker, volume["name"], path, title
    finally:
        step = bench.step
        channel(bench, "webhook", webhook_enabled=False)
        bench.step = step


def _copy_notice(path, title):
    return any(title in row.get("message", "") and
               any(word in row["message"].lower() for word in ("clone", "volume", "migrat"))
               for row in messages(path, "general", success=False))


@contextmanager
def _blocked_archive(bench, volume):
    # The worker must chmod the parent, then mkdir the volume-specific staging directory.
    # A regular file there fails mkdir. No volume data or Docker configuration is changed.
    bench.step = "Block only this volume's temporary archive on the second server"
    base = "/data/coolify/clone"
    check(volume and "/" not in volume and volume not in (".", ".."), "Unexpected staging directory name")
    path = base + "/" + volume
    docker("exec", BOX, "mkdir", "-p", base)
    docker("exec", BOX, "sh", "-ec", 'set -C; : > "$1"', "sh", path)
    try:
        before = docker("exec", BOX, "stat", "-c", "%z", base)
        yield lambda: docker("exec", BOX, "stat", "-c", "%z", base) != before
    finally:
        docker("exec", BOX, "rm", "-f", "--", path)


def _source_marker(volume, marker):
    root = _inside("volume", "inspect", "-f", "{{.Mountpoint}}", volume)
    return _read_file(docker, BOX, root + "/value") == marker


def _failed_transfer(bench, remote, request, migrate):
    with _watched_app(bench, remote) as (app, marker, volume, path, title):
        with _blocked_archive(bench, volume) as attempted:
            if migrate:
                _request_migration(bench, app)
                target = volume
            else:
                copy = _local_clone(bench, app, volumes=True)
                [storage] = _mounted(bench, copy, "/bench-data")
                target = storage["name"]
            bench.step = "Verify that the worker reached the blocked archive"
            wait(attempted, "an archive staging attempt on the source", 30)
            bench.step = "Check for a team notification about this failed copy"
            try:
                wait(lambda: _copy_notice(path, title), "a copy error naming this application", 55)
            except CheckFailed:
                pass  # Include both servers' final state in the failure.
            notified = _copy_notice(path, title)
            if notified and not migrate:
                wait(lambda: _app_ids(_inside, app), "automatic restart of the source after failure", 35)
            original = _on_server(bench, remote, _uuid(app)) and not _on_server(bench, bench.server, _uuid(app))
            intact = _source_marker(volume, marker)
            running_source = bool(_app_ids(_inside, app))
            empty = _volume_files(docker, target, "app") is None
            if not migrate:
                check(not _app_ids(docker, copy, stopped=True), "The failed clone started on localhost")
            details = (f"Source assigned={original}, data intact={intact}, running={running_source}. "
                       f"Target volume absent={empty}. Copy error webhook within 55s={notified}.")
        _report(request, details)
        check(notified and original and intact and empty and (migrate or running_source), details)


def test_PRSS_44(bench, remote, request):
    """Report a failed application volume clone and restore the running source with its data."""
    _failed_transfer(bench, remote, request, migrate=False)


def _request_migration(bench, route, collision=False):
    bench.step = "Move the existing UUID to localhost with its persistent data"
    destination = _destination(bench, bench.server)
    payload = dict(destination_uuid=destination, migrate_volumes=True)
    response = bench.http.post(route + "/migrate", json=payload, timeout=60)
    if collision and response.status_code in (400, 409, 422):
        message = response.json().get("message", "").lower()
        check("volume" in message and any(word in message for word in ("exist", "conflict", "used")),
              "The migration was refused without a volume conflict message")
        return False
    check(response.status_code == 200, f"POST /migrate returned HTTP {response.status_code}")
    result = response.json()
    check(result.get("uuid") == _uuid(route) and result.get("destination_uuid") == destination,
          "The migration response has the wrong resource or destination")
    check(result.get("async") and result.get("volume_jobs") == 1, "The move did not queue one volume transfer")
    return True


def _old_file(path):
    return docker("exec", BOX, "sh", "-c", 'if test -f "$1"; then echo yes; fi', "sh", path) == "yes"


def _old_state(route, volume, file):
    uuid = _uuid(route)
    pattern = {"applications": uuid + "-.*", "services": "web-" + uuid, "databases": uuid}[route.split("/")[0]]
    base = "/data/coolify/" + route

    def state(pattern):
        return _inside("ps", "-a", "--filter", "name=^/" + pattern + "$", "--format", "{{.State}}") or "absent"

    result = dict(container=state(pattern), volume=volume in _inside("volume", "ls", "-q").splitlines(),
                  compose=any(_old_file(base + "/docker-compose." + ext) for ext in ("yml", "yaml")),
                  env=_old_file(base + "/.env"), mounted_file=_old_file(file))
    if route.startswith("databases/"):
        result.update(proxy=state(uuid + "-proxy"), proxy_config=_old_file(base + "/proxy/nginx.conf"))
    return result


def _report(request, message):
    # Passing cases also report old-server state. Only fixed labels, states and booleans are public.
    with request.config.pluginmanager.getplugin("capturemanager").global_and_fixture_disabled():
        print(request.node.name.replace("test_", "").replace("_", "-") + " | " + message)


def _migrate(bench, remote, request, route, source, mount):
    [storage] = _mounted(bench, route, mount)
    volume = storage["name"]
    file = _inside("inspect", "-f", '{{range .Mounts}}{{if eq .Destination "/probe.txt"}}{{.Source}}{{end}}{{end}}',
                   source)
    check(file.startswith("/"), "The source has no bind mount for /probe.txt")
    before = _old_state(route, volume, file)
    check(before["volume"] and before["mounted_file"] and before["container"] == "running",
          "The migration source is incomplete")
    check(volume not in docker("volume", "ls", "-q").splitlines(), "Destination volume already present")
    _request_migration(bench, route)
    bench.step = "Wait for the move to finish before redeployment"
    uuid = _uuid(route)
    try:
        wait(lambda: _on_server(bench, bench.server, uuid) and not _on_server(bench, remote, uuid),
             "the same UUID only on localhost", 60)
    finally:
        after = _old_state(route, volume, file)
        _report(request, f"Original host before {before}, after {after}")
    check(volume in docker("volume", "ls", "-q").splitlines(),
          "The destination changed before the target volume arrived")
    return after


def _check_old_host(after):
    check("running" not in after["container"] and after.get("proxy") != "running",
          f"A workload or its public proxy still runs on the old host. Old host {after}")


def _check_config(engine, container, marker):
    check(_read_file(engine, container, "/probe.txt") == marker, "The managed file lost its content")
    check(engine("exec", container, "sh", "-c", 'printf %s "$PRSS_VALUE"') == marker,
          "The runtime variable lost its value")


def test_PRSS_45(bench, remote, request):
    """Migrate an application with a named volume, a file mount and a runtime variable."""
    app = _app(bench, _where(bench, remote))
    marker = name()
    _storage(bench, app, "/bench-data")
    _mount(bench, _uuid(app), "/probe.txt", content=marker)
    bench.api("POST", app + "/envs", 201, dict(key="PRSS_VALUE", value=marker, is_runtime=True, is_buildtime=False))
    _deployment(bench, app)
    source = _one(_inside, app)
    _check_config(_inside, source, marker)
    _inside("exec", source, "sh", "-ec", 'echo "$1" > /bench-data/value', "sh", marker)
    check(_read_file(_inside, source, "/bench-data/value") == marker, "The original volume was not ready")
    after = _migrate(bench, remote, request, app, source, "/bench-data")
    _deployment(bench, app)
    target = _one(docker, app)
    bench.step = "Read the migrated volume, file and variable inside the replacement application"
    check(_read_file(docker, target, "/bench-data/value") == marker, "The migrated app lost its volume data")
    _check_config(docker, target, marker)
    _check_old_host(after)


def _postgres_public(engine, port):
    try:
        result = engine("run", "--rm", "--network", "host", "--entrypoint", "pg_isready",
                        POSTGRES, "-h", "127.0.0.1", "-p", str(port))
        return "accepting connections" in result
    except subprocess.CalledProcessError:
        return False


def test_PRSS_46(bench, remote, request):
    """Migrate PostgreSQL with data, file, variable, backup schedule and a public proxy."""
    port, config = 18446, name()
    route, db, marker = _second_postgres(bench, remote, config=config, is_public=True, public_port=port)
    uuid = _uuid(route)
    _check_config(_inside, db, config)
    wait(lambda: _inside("ps", "-q", "--filter", f"name=^/{uuid}-proxy$", "--filter", f"publish={port}"),
         "a public PostgreSQL proxy on the source", 35)
    wait(lambda: _postgres_public(_inside, port), "PostgreSQL at the original host port", 15)
    _status(bench, route, "running", 55)
    schedule = _schedule(bench, route, backup_now=False, enabled=True, frequency="0 0 1 1 *")
    after = _migrate(bench, remote, request, route, db, "/var/lib/postgresql/data")
    bench.api("POST", route + "/start", 200, {})
    target = _mv_db_ready(bench, route, "postgresql")
    bench.step = "Read the migrated PostgreSQL row and configuration on localhost"
    check(_query(target, "postgresql", "SELECT value FROM probe_data") == marker, "The migrated row changed")
    _check_config(docker, target, config)
    row = _status(bench, route, "running", 55)
    check(row["is_public"] and int(row["public_port"]) == port, "The migrated public port setting changed")
    bench.step = "Run the existing backup schedule and locate its new archive"
    schedules = bench.api("GET", route + "/backups")
    check(any(item["uuid"] == schedule.split("/")[-1] and item["enabled"] for item in schedules),
          "The backup schedule disappeared or was disabled during the move")
    bench.api("PATCH", schedule, 200, {"backup_now": True})
    [execution] = _successful(bench, schedule)
    archive = _path(execution, "databases")
    check(_file_exists(archive) and not _old_file(archive), "The old schedule did not write only to localhost")
    _db_proxy(bench, uuid, port)
    wait(lambda: _postgres_public(docker, port), "PostgreSQL at the migrated host port", 15)
    _check_old_host(after)


def test_PRSS_47(bench, remote, request):
    """Migrate a Compose service and verify its volume, bind mount and environment on localhost."""
    route, marker = _volume_service(bench, remote)
    after = _migrate(bench, remote, request, route, "web-" + _uuid(route), "/probe")
    target = _local_service(bench, route)
    bench.step = "Check the migrated service data and configuration"
    _check_service_data(docker, target, marker)
    _check_old_host(after)


def _seed_collision(bench, volume):
    # For clones, Coolify generates the volume name. Seed it after creation of the API
    # record while the source stops. Only count a collision if our fixture got there first.
    bench.step = "Reserve the destination name with two files before extraction"
    owner = name()
    check(volume not in docker("volume", "ls", "-q").splitlines(), "Could not stage a collision before the copy")
    docker("volume", "create", "--label", "bench=" + owner, volume)
    check(docker("volume", "inspect", "-f", '{{index .Labels "bench"}}', volume) == owner,
          "The worker created the destination before the collision fixture")
    root = docker("volume", "inspect", "-f", "{{.Mountpoint}}", volume)
    check(root.startswith("/var/lib/docker/volumes/") and root.endswith("/_data"), "Unexpected target mountpoint")
    _host_output("sh", "-ec", 'set -C; echo "$2" > "$1/only-local"; echo "$2" > "$1/value"', "sh", root, owner)
    check(all(_host_output("cat", root + "/" + key).decode().strip() == owner for key in ("value", "only-local")),
          "The worker reached the volume before setup could prove the collision")
    return root, owner


def _collision(bench, remote, request, migrate):
    with _watched_app(bench, remote) as (app, marker, volume, path, title):
        before = _one(_inside, app)
        if not migrate:
            copy = _local_clone(bench, app, volumes=True)
            [storage] = _mounted(bench, copy, "/bench-data")
            volume = storage["name"]
        root, owner = _seed_collision(bench, volume)
        refused = migrate and not _request_migration(bench, app, collision=True)
        bench.step = "Check whether Coolify refused, reported or wrote over the existing files"

        try:
            wait(lambda: refused or _copy_notice(path, title), "a volume conflict report", 55)
        except CheckFailed:
            pass  # Check the final files even when no error reached the team.

        def value(key):
            file = root + "/" + key
            return _host_output("cat", file).decode().strip() if _file_exists(file) else None

        current = value("value")
        retained = value("only-local") == owner
        notified = _copy_notice(path, title)
        moved = _on_server(bench, bench.server, _uuid(app))
        restarted = any(container != before for container in _app_ids(_inside, app))
        status = "source" if current == marker else "original" if current == owner else "missing or changed"
        evidence = (f"Conflict refused={refused}, copy error webhook within 55s={notified}, "
                    f"source reassigned={moved}, restarted={restarted}. "
                    f"Destination value={status}, destination-only file retained={retained}.")
        _report(request, evidence)
        check((refused or notified) and not moved and current == owner and retained, evidence)


def test_PRSS_48(bench, remote, request):
    """Report a migration volume name conflict and protect the existing files on localhost."""
    _collision(bench, remote, request, migrate=True)


def test_PRSS_49(bench, remote, request):
    """Report a failed migration and keep the original assignment and volume data."""
    _failed_transfer(bench, remote, request, migrate=True)


def test_PRSS_50(bench, remote, request):
    """Report an application clone volume name conflict and protect the existing files on localhost."""
    _collision(bench, remote, request, migrate=False)


def test_PRSS_54(bench, remote):
    """Stop both application copies and start both with one updated runtime variable."""
    app, _, primary, other = _both_hosts(bench, remote)
    _status(bench, app, "running", 30)
    bench.step = "Stop the whole application through its main API route"
    bench.api("POST", app + "/stop?docker_cleanup=false", 200, {})
    wait(lambda: not _app_ids(docker, app) and not _app_ids(_inside, app),
         "the application to stop on both hosts", 45)
    _status(bench, app, "exited", 75)
    marker = name()
    bench.step = "Update the variable while stopped and start the application once"
    bench.api("POST", app + "/envs", 201, dict(key="PRSS_START", value=marker, is_runtime=True, is_buildtime=False))
    deployment = bench.api("POST", app + "/start", 200, {})["deployment_uuid"]
    _finish(bench, deployment)
    bench.step = "Read the new runtime variable from both restarted copies"
    wait(lambda: _app_ids(_inside, app), "the additional server to start automatically", 45)
    for engine, original in ((docker, primary), (_inside, other)):
        current = _one(engine, app)
        check(current != original, "The start reused a container from before the variable change")
        check(engine("exec", current, "sh", "-c", 'printf %s "$PRSS_START"') == marker,
              "A server started with a stale runtime variable")
    _status(bench, app, "running", 30)


def test_PRSS_57(bench, remote):
    """Change the key of a live second server and deploy again without changing localhost."""
    app, marker = _volume_app(bench, remote, _inside)
    before = _one(_inside, app)
    local = _app(bench, _location(bench))
    _deployment(bench, local)
    control = _one(docker, local)
    route = "servers/" + remote
    original = _server_key(bench, remote)["uuid"]
    primary_key = _server_key(bench, bench.server)["uuid"]
    port = bench.api("GET", route)["port"]
    bench.step = "Authorize a second throwaway public key on the running SSH host"
    private, public = _key_pair()
    new_key = bench.api("POST", "security/keys", 201, {"name": name(), "private_key": private})["uuid"]
    del private
    subprocess.run(["docker", "exec", "-i", BOX, "sh", "-ec",
                    "cd /etc/ssh && cat > bench.next && cp bench.pub bench.previous && cat bench.next >> bench.pub"],
                   input=public, text=True, capture_output=True, check=True, timeout=10)
    del public
    try:
        bench.step = "Select the new key and remove the former public key from the second server"
        bench.api("PATCH", route, 201, {"private_key_uuid": new_key})
        check(_server_key(bench, remote)["uuid"] == new_key, "The second server saved the wrong key")
        docker("exec", BOX, "cp", "/etc/ssh/bench.next", "/etc/ssh/bench.pub")
        # Use the other listener for a fresh SSH connection, independent of any existing master.
        bench.api("PATCH", route, 201, {"port": 2222})
        _validate(bench, remote, True)
        check(_one(_inside, app) == before, "Selecting a new key interrupted the running application")
        _deployment(bench, app)
        bench.step = "Check the redeployed volume and the unchanged primary host"
        current = _one(_inside, app)
        check(current != before and _read_file(_inside, current, "/bench-data/value") == marker,
              "The deployment with the new key did not preserve the mounted data")
        check(_server_key(bench, bench.server)["uuid"] == primary_key and _one(docker, local) == control,
              "The second server key change disturbed localhost")
    finally:
        step = bench.step
        docker("exec", BOX, "sh", "-ec", "cd /etc/ssh && cat bench.previous bench.next > bench.pub")
        bench.api("PATCH", route, 201, {"private_key_uuid": original, "port": port})
        docker("exec", BOX, "sh", "-ec", "cd /etc/ssh && mv bench.previous bench.pub && rm bench.next")
        _validate(bench, remote, True)
        bench.step = step


def test_PRSS_58(bench, remote):
    """Interrupt a running remote PostgreSQL dump and retry the same backup after recovery."""
    route, db, marker = _second_postgres(bench, remote)
    _status(bench, route, "running", 55)
    bench.step = "Hold the fixture table until pg_dump waits for a read lock"
    # Only this case owns the table. The transaction also expires if the outage never starts.
    sql = "BEGIN; LOCK TABLE probe_data IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(75); ROLLBACK"
    _inside("exec", "-d", db, "sh", "-ec",
            'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -XAtq -v ON_ERROR_STOP=1 '
            '-U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"', "sh", sql)
    locks = ("SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid=l.pid "
             "WHERE l.relation='probe_data'::regclass AND ")
    wait(lambda: _pg_query(db, locks + "l.granted AND l.mode='AccessExclusiveLock'") == "1",
         "the test transaction to acquire its lock", 10)
    schedule = _schedule(bench, route)
    bench.step = "Confirm the backup is in progress inside PostgreSQL before disconnecting"
    wait(lambda: _pg_query(db, locks + "NOT l.granted AND a.application_name='pg_dump'") == "1",
         "a pg_dump process waiting for the fixture table", 35)
    [active] = _executions(bench, schedule)
    check(active["status"] in ("running", "in_progress"), "The active dump has no running execution")
    partial = _path(active, "databases") if active.get("filename") else None
    with _outage(bench, remote):
        bench.step = "Check that localhost stayed available during the backup outage"
        check(bench.api("GET", f"servers/{bench.server}")["settings"]["is_reachable"],
              "The backup outage marked localhost unreachable")

    def terminal():
        return next((row for row in _executions(bench, schedule) if row["uuid"] == active["uuid"]
                     and row["status"] not in ("running", "in_progress", "queued", "pending")), None)

    bench.step = "Read the interrupted backup result and verify the original row"
    failed = wait(terminal, "a terminal state for the interrupted PostgreSQL dump", 45)
    check(failed["status"] == "failed", "The interrupted dump did not report failure")
    current = _remote_container(bench, _uuid(route), 35)
    wait(lambda: _inside("inspect", "-f", "{{.State.Health.Status}}", current) == "healthy",
         "healthy PostgreSQL after the outage", 35)
    check(_pg_query(current, "SELECT value FROM probe_data") == marker, "The original row did not recover")
    _status(bench, route, "running", 75)
    bench.step = "Run the same schedule again and inspect the new archive"
    bench.api("PATCH", schedule, 200, {"backup_now": True})
    [retry] = _successful(bench, schedule, previous=(active["uuid"],))
    path = _path(retry, "databases")
    check(not _file_exists(path), "The backup retry wrote to localhost")
    _archive_row(current, marker, path)
    if partial and partial != path and _old_file(partial):
        bench.step = "Check whether Coolify still tracks the partial dump on the recovered host"
        tracked = any(row.get("filename") == partial for row in _executions(bench, schedule))
        check(tracked, "The retry succeeded but a partial dump remains on the second host without a filename in history")


def _disk_usage():
    return int(docker("exec", BOX, "df", "/", "--output=pcent").splitlines()[-1].strip().rstrip("%"))


def test_PRSS_59(bench, remote):
    """Check remote cleanup disk readings and protect a stopped additional application container."""
    app, _, primary, other = _both_hosts(bench, remote)
    bench.step = "Stop only the additional copy and prepare two matching disposable helpers"
    _inside("stop", "-t", "5", other)
    item = name()
    for engine in (docker, _inside):
        engine("create", "--name", item, "--label", "coolify.managed=true", NGINX)
    path = f"servers/{remote}/docker-cleanup"
    local = f"servers/{bench.server}/docker-cleanup/executions"
    previous = {r["uuid"] for r in bench.api("GET", path + "/executions")}
    local_ids = {r["uuid"] for r in bench.api("GET", local)}
    bench.step = "Run only the second server cleanup and compare the disk figures with df"
    before = _disk_usage()
    bench.api("POST", path + "/run", 200, dict(delete_unused_volumes=False, delete_unused_networks=False))

    def finished():
        return next((r for r in bench.api("GET", path + "/executions")
                     if r["uuid"] not in previous and r.get("finished_at")), None)

    record = wait(finished, "a completed remote cleanup", 70)
    after = _disk_usage()
    check(record["status"] == "success", "The remote cleanup failed")
    check({r["uuid"] for r in bench.api("GET", local)} == local_ids,
          "The remote cleanup changed the localhost execution list")
    selector = ("ps", "-aq", "--filter", "name=^/" + item + "$")
    check(not _inside(*selector) and docker(*selector), "The cleanup did not remove only the remote helper")
    check(_one(docker, app) == primary and other in _app_ids(_inside, app, stopped=True)
          and _inside("inspect", "-f", "{{.State.Status}}", other) == "exited",
          "Cleanup changed the primary or removed the stopped additional application")
    usage = re.search(r"Disk usage before: (\d+)%, Disk usage after: (\d+)%", record.get("message") or "")
    check(usage, "The remote cleanup omitted its disk readings")
    # df rounds to percent and the daemon can write during the two SSH requests.
    check(abs(int(usage[1]) - before) <= 1 and abs(int(usage[2]) - after) <= 1,
          f"Remote df reported {before}% then {after}%, cleanup reported {usage[1]}% then {usage[2]}%")


def test_PRSS_60(bench, remote):
    """Keep a second-server PostgreSQL backup only in S3 and read its saved row from the object."""
    storage, bucket = _valid_storage(bench)
    bench.step = "Check that the second host can reach the runner's MinIO fixture"
    try:
        docker("exec", BOX, "curl", "-fsS", "--max-time", "5", f"http://{S3_ADDRESS}:{S3_PORT}/minio/health/live")
    except subprocess.CalledProcessError:
        raise CheckFailed("MinIO is unreachable from the second server before the backup") from None
    route, db, marker = _second_postgres(bench, remote)
    _status(bench, route, "running", 55)
    schedule = _schedule(bench, route, save_s3=True, s3_storage_uuid=storage, disable_local_backup=True)
    [record] = _successful(bench, schedule)
    bench.step = "Download the unique bucket object and check both hosts for local copies"
    path = _path(record, "databases")
    data = _object(bucket, path)
    check(data.startswith(b"PGDMP") and int(record["size"]) == len(data), "The S3 dump is incomplete")
    wait(lambda: not _file_exists(path) and not _old_file(path), "no local dump on either Docker host", 20)
    check(record.get("s3_uploaded", True) and record.get("local_storage_deleted", True),
          "Backup history disagrees with the S3 object or the removal of the local dump")
    bench.step = "Read the PostgreSQL table directly from the downloaded S3 bytes"
    result = subprocess.run(["docker", "exec", "-i", BOX, "docker", "exec", "-i", db, "pg_restore",
                             "--data-only", "--table=probe_data", "-f", "-"],
                            input=data, capture_output=True, timeout=30)
    check(result.returncode == 0 and marker.encode() in result.stdout.splitlines(),
          "The object does not contain the row saved on the second server")


def _custom_destination(bench, server, engine, network):
    bench.step = "Create a fresh Docker network destination on the selected host"
    row = bench.api("POST", f"servers/{server}/destinations", 201, dict(name=name(), network=network))
    check(row["server_uuid"] == server and row["network"] == network,
          "The new destination has the wrong server or Docker network")
    wait(lambda: network in engine("network", "ls", "--format", "{{.Name}}").splitlines(),
         "the new Docker network on the selected host", 20)
    return row["uuid"]


def _joined(engine, container, network):
    network_id = engine("network", "inspect", "-f", "{{.Id}}", network)
    joined = engine("inspect", "-f", "{{range .NetworkSettings.Networks}}{{println .NetworkID}}{{end}}", container)
    return network_id in joined.splitlines()


# Create extra destinations after cases which rely on a single default network.
def test_PRSS_55(bench, remote):
    """Deploy to two custom destinations with the same network name on different servers."""
    network = name()
    local = _custom_destination(bench, bench.server, docker, network)
    second = _custom_destination(bench, remote, _inside, network)
    check(local != second, "Two servers share a destination UUID")
    app = _app(bench, _location(bench), destination_uuid=local)
    _deployment(bench, app)
    primary = _one(docker, app)
    check(_joined(docker, primary, network), "The primary application missed its custom network")
    bench.step = "Attach the namesake network on the second host by destination UUID"
    route = app + "/destinations"
    bench.api("POST", route, 201, {"destination_uuid": second})
    _deploy_copy(bench, route + "/" + second)
    bench.step = "Compare both Docker network IDs and the two destination records"
    check(_one(docker, app) == primary and _joined(_inside, _one(_inside, app), network),
          "The additional deployment replaced the primary or missed the second custom network")
    rows = bench.api("GET", route)
    actual = {(r["uuid"], r["server_uuid"], r["is_primary"]) for r in rows if r["network"] == network}
    check(len(rows) == 2 and actual == {(local, bench.server, True), (second, remote, False)},
          "The destination list confused the two networks of the same name")


def test_PRSS_56(bench, remote):
    """Refuse deleting a network destination attached only as an additional server before deployment."""
    network = name()
    second = _custom_destination(bench, remote, _inside, network)
    app = _app(bench, _location(bench), destination_uuid=_destination(bench, bench.server))
    _deployment(bench, app)
    primary = _one(docker, app)
    bench.step = "Attach the additional destination without deploying a container there"
    route = app + "/destinations"
    bench.api("POST", route, 201, {"destination_uuid": second})

    def attached():
        return any(row["uuid"] == second and not row["is_primary"] and row["server_uuid"] == remote
                   for row in bench.api("GET", route))

    check(attached() and not _app_ids(_inside, app, stopped=True), "Expected an attached, idle destination")
    bench.step = "Delete the destination itself while the application still references it"
    response = bench.http.delete("destinations/" + second)
    bench.step = "Check the destination record, application link and Docker network after deletion was requested"
    present = any(r["uuid"] == second for r in bench.api("GET", f"servers/{remote}/destinations"))
    linked = attached()
    exists = network in _inside("network", "ls", "--format", "{{.Name}}").splitlines()
    check(_one(docker, app) == primary, "The destination deletion disturbed the primary container")
    check(response.status_code == 409 and present and linked and exists,
          f"Expected HTTP 409. Got HTTP {response.status_code}. Destination present={present}, "
          f"additional link present={linked}, Docker network present={exists}")


_API_ATTACHED = "Destination has attached resources, detach first."
_PAGE_ATTACHED = "You must delete all resources before deleting this destination."


def _destination_message(body):
    # Livewire snapshots and Docker errors can contain much more than the message.
    for message in (_API_ATTACHED, _PAGE_ATTACHED, "active endpoints", "failed to remove network",
                    "network is in use", "Internal Server Error", "Server Error", "Deleted."):
        if message.lower() in body.lower():
            return message
    return "redirect" if '"redirect"' in body else "unrecognized response"


def _delete_destination(bench, second, label, page):
    if page is None:
        bench.step = "Delete the destination with a running additional application via the API"
        try:
            response = bench.http.delete("destinations/" + second, timeout=50)
            return response.status_code, _destination_message(response.text)
        except httpx.TransportError:
            return None, "transport error"

    visit(bench, page, f"/destination/{second}/danger")
    bench.step = "Confirm deletion of the custom destination on its Danger Zone page"
    trigger = shown(_button(page, re.compile("^Delete destination$", re.I)), "the destination delete button")
    if trigger.is_disabled():
        return None, "disabled"
    trigger.click()
    modal = shown(_visible_dialog(page), "the destination confirmation dialog")
    fields = modal.locator('input[type="text"]:not([readonly])').filter(visible=True)
    if not fields.count() and _button(modal, "Continue").first.is_visible():
        _button(modal, "Continue").first.click()
    shown(fields, "the destination name confirmation").fill(label)

    def submitted(reply):
        if bench.php:
            return (reply.request.method == "POST" and re.search(r"/livewire(?:-[a-z0-9]+)?/update", reply.url)
                    and re.search(r'"method"\s*:\s*"delete"', reply.request.post_data or "") is not None)
        return reply.request.method == "DELETE" and second in reply.url

    with page.expect_response(submitted, timeout=50000) as result:
        shown(_button(modal, "Permanently Delete"), "the final destination delete button").click()
    response = result.value
    return response.status, _destination_message(response.text())


def _live_destination(bench, remote, request, page=None):
    network, domain, marker = name(), name() + ".example.com", name()
    second = _custom_destination(bench, remote, _inside, network)
    destinations = f"servers/{remote}/destinations"
    label = next(row["name"] for row in bench.api("GET", destinations) if row["uuid"] == second)
    if "coolify-proxy" not in _inside("ps", "--format", "{{.Names}}").splitlines():
        _proxy(bench, remote)
    app = _app(bench, _location(bench), destination_uuid=_destination(bench, bench.server))
    bench.api("PATCH", app, 200, {"domains": "http://" + domain, "is_force_https_enabled": False})
    _deployment(bench, app)
    primary = _one(docker, app)
    route = app + "/destinations"
    bench.api("POST", route, 201, {"destination_uuid": second})
    _deploy_copy(bench, route + "/" + second)
    other = _one(_inside, app)
    bench.step = "Serve a unique page only from the running additional container"
    check(_joined(_inside, other, network), "The additional container did not join the new network")
    _inside("exec", other, "sh", "-c", 'printf %s "$1" > /usr/share/nginx/html/index.html', "sh", marker)
    template = '{{with index .NetworkSettings.Networks "' + network + '"}}{{.IPAddress}}{{end}}'
    ip = ipaddress.IPv4Address(_inside("inspect", "-f", template, other))
    proxy = "http://" + _address() + "/"

    def direct():
        try:
            return docker("exec", BOX, "curl", "-fsS", "--max-time", "2", f"http://{ip}/") == marker
        except subprocess.CalledProcessError:
            return False

    def routed():
        try:
            result = httpx.get(proxy, headers={"Host": domain}, timeout=2, trust_env=False)
            return result.status_code == 200 and result.text == marker
        except httpx.TransportError:
            return False

    def snapshot(phase):
        state = _inside("ps", "-a", "--filter", "id=" + other, "--format", "{{.State}}") or "absent"
        networks = []
        if state != "absent":
            try:
                links = _inside("inspect", "-f", "{{range $n, $v := .NetworkSettings.Networks}}{{println $n}}{{end}}", other)
                for link in links.splitlines():
                    networks.append("custom" if link == network else link if link in ("coolify", "bridge") else "other")
            except subprocess.CalledProcessError:
                state = "removed during inspection"
        exists = network in _inside("network", "ls", "--format", "{{.Name}}").splitlines()
        proxy_link = exists and _joined(_inside, "coolify-proxy", network)
        answers, via_proxy = direct(), routed()
        live = _app_ids(_inside, app)
        _report(request, f"{phase} | original={state} networks={','.join(networks) or 'none'} "
                f"network_exists={exists} proxy_joined={proxy_link} running_copies={len(live)} "
                f"direct_HTTP={answers} proxy_HTTP={via_proxy} nginx_local={_serving(_inside, app, marker) == other}")
        return live == [other] and "custom" in networks and exists and answers, proxy_link, via_proxy

    def linked():
        return any(row["uuid"] == second and not row["is_primary"] and row["server_uuid"] == remote
                   for row in bench.api("GET", route))

    wait(direct, "the marker from the second host over the custom network", 15)
    try:
        wait(routed, "the additional copy through Traefik", 15)
    except CheckFailed:
        pass  # A missing route before deletion cannot prove an outage caused by deletion.
    before, had_proxy, served = snapshot("before destination delete")
    check(before and linked(), "The live additional destination or its link was missing before deletion")
    code, message = _delete_destination(bench, second, label, page)
    _report(request, f"destination delete HTTP={code} message={message}")
    bench.step = "Check the destination and both running copies before stopping the application"
    present = any(row["uuid"] == second for row in bench.api("GET", destinations))
    attached = linked()
    primary_ok = _app_ids(docker, app) == [primary]
    _report(request, f"destination_present={present} additional_link_present={attached} primary_running={primary_ok}")
    live, proxy_link, answers = snapshot("after destination delete")

    # Keep collecting evidence even if the destination or the link disappeared.
    bench.step = "Stop the application and check the original container on the second host"
    stop = bench.http.post(app + "/stop?docker_cleanup=false", json={}, timeout=50)
    try:
        wait(lambda: not _app_ids(docker, app) and not _app_ids(_inside, app), "both copies to stop", 45)
    except CheckFailed:
        pass
    stopped = not _app_ids(docker, app) and not _app_ids(_inside, app)
    snapshot(f"after application stop HTTP={stop.status_code} both_stopped={stopped}")

    bench.step = "Delete the application and check for an orphan on the second host"
    delete = bench.http.delete(app + "?docker_cleanup=false", timeout=50)
    try:
        wait(lambda: bench.http.get(app).status_code == 404 and not _app_ids(_inside, app, stopped=True)
             and not _app_ids(docker, app, stopped=True), "application and both containers to disappear", 70)
    except CheckFailed:
        pass
    gone = bench.http.get(app).status_code == 404
    remaining = _app_ids(_inside, app, stopped=True)
    local = _app_ids(docker, app, stopped=True)
    snapshot(f"after application delete HTTP={delete.status_code} app_gone={gone} primary_gone={not local} "
             f"remaining={len(remaining)} orphan={gone and bool(remaining)}")
    check(stop.status_code == 200 and stopped, "Application stop did not stop both copies")
    check(delete.status_code == 200 and gone and not remaining and not local, "Incomplete application deletion")
    check(present and attached and primary_ok and live, "Destination deletion disturbed a running application")
    check((not had_proxy or proxy_link) and (not served or answers), "The live destination lost its proxy connection")
    refused = (code, message) == (409, _API_ATTACHED) if page is None else message in (_PAGE_ATTACHED, "disabled")
    check(refused, f"Expected refusal for attached resources. Got HTTP {code} message={message}")


def test_PRSS_61(bench, remote, request):
    """Protect a live additional destination in the API and retain control of both application copies."""
    _live_destination(bench, remote, request)


def test_PRSS_62(bench, remote, page, request):
    """Protect a live additional destination on its Danger Zone page and retain control of both copies."""
    _live_destination(bench, remote, request, page)


@contextmanager
def _authorize_on_box(entry):
    docker("exec", BOX, "cp", "/etc/ssh/bench.pub", "/etc/ssh/bench.saved")
    try:
        subprocess.run(["docker", "exec", "-i", BOX, "sh", "-c", "cat >> /etc/ssh/bench.pub"],
                       input=entry, text=True, capture_output=True, timeout=10, check=True)
        yield
    finally:
        docker("exec", BOX, "mv", "/etc/ssh/bench.saved", "/etc/ssh/bench.pub")


def _git_reason(row):
    # Git errors can include private addresses. Only return known phrases.
    error = (row.get("error") or "").lower()
    if "the git source of this application" in error and "does not exist" in error:
        return "Git source no longer exists"
    for phrase in ("permission denied", "host key verification failed", "detected dubious ownership",
                   "could not resolve hostname", "connection refused", "not a git repository",
                   "could not read from remote repository", "could not read the commit",
                   "coolify.json was not found", "no server to read the repository"):
        if phrase in error:
            return phrase
    return "no matching plan"


@contextmanager
def _git_config_link(bench, remote, tmp_path, *, plan_on_localhost=False):
    bench.step = "Put the sample Git repository on the second server"
    repo = Repository(tmp_path)
    resource = {"type": "postgresql"}
    if plan_on_localhost:
        resource["server"] = bench.api("GET", "servers/" + bench.server)["name"]
    tip = repo.commit(MAIN, {"coolify.json": json.dumps(_document({"sample": resource}))}, repo.base)
    path = f"/home/deploy/{repo.slug}.git"
    docker("cp", str(repo.git_dir), BOX + ":" + path)
    docker("exec", BOX, "chown", "-R", "deploy", path)
    private, public = _key_pair()
    key = bench.api("POST", "security/keys", 201, {"name": name(), "private_key": private})["uuid"]
    del private
    with _authorize_on_box(public):
        bench.step = "Link coolify.json and check that Coolify reads the sample once"
        data = dict(project=name(), environment="production", mode="git", auto_apply=False,
                    repository=f"ssh://deploy@{_address()}:22{path}", branch="main",
                    source_type="deploy_key", source_uuid=key, server_uuid=remote,
                    destination_uuid=_destination(bench, remote))
        link = "config/links/" + bench.api("POST", "config/links", 201, data)["uuid"]
        try:
            first = wait(lambda: bench.api("GET", link + "/revisions"), "the first Git read", 45)[0]
            check(first.get("commit_sha") == tip and first.get("status") == "waiting_approval",
                  f"First Git read failed ({_git_reason(first)}).")
            yield key, link, first["uuid"], tip
        finally:
            bench.http.delete(link)


def _reread_config(bench, request, link, original, tip):
    bench.step = "Check whether Coolify can still read the same file"
    reply = bench.http.post(link + "/apply", json={}, timeout=60)
    row = reply.json() if reply.status_code in (202, 422) else {}
    fresh = bool(row.get("uuid")) and row["uuid"] != original
    ok = (reply.status_code == 202 and fresh and row.get("commit_sha") == tip
          and row.get("status") == "waiting_approval")
    result = "same file read" if ok else _git_reason(row)
    _report(request, f"Git read after delete HTTP={reply.status_code} | {result}")
    return ok


def test_PRSS_63(bench, remote, request, tmp_path):
    """Protect the deploy key that reads coolify.json on a second server before the first approval."""
    with _git_config_link(bench, remote, tmp_path) as (key, link, original, tip):
        bench.step = "Delete the key used only by the working Git configuration link"
        code = bench.http.delete("security/keys/" + key).status_code
        saved = any(row["uuid"] == key for row in bench.api("GET", "security/keys"))
        linked = bench.api("GET", link)["server_uuid"] == remote
        _report(request, f"key delete HTTP={code} key_present={saved} link_on_second_server={linked}")
        readable = _reread_config(bench, request, link, original, tip)
        check(code == 422 and saved and linked and readable,
              f"Expected HTTP 422 for an in-use deploy key. Got HTTP {code}, key present={saved}, "
              f"Git read after deletion succeeded={readable}")


def test_PRSS_64(bench, remote, page, request, tmp_path):
    """Delete unused SSH keys in the dashboard and keep a working coolify.json deploy key."""
    with _git_config_link(bench, remote, tmp_path) as (key, link, original, tip):
        unused = _new_key(bench)
        login = _server_key(bench, remote)["uuid"]
        keys = {item["uuid"]: item["name"] for item in bench.api("GET", "security/keys")}
        check(len({unused, key, login}) == 3 and {unused, key, login} <= keys.keys(),
              "Expected separate unused, Git and server keys before cleanup")
        visit(bench, page, "/security/private-key")
        bench.step = "Read the usage badge of the key which just fetched coolify.json"
        edit = shown(_button(page, "Edit " + keys[key]), "the deploy key in the key list")
        row = edit.locator("xpath=../..")
        badge = shown(row.get_by_text(re.compile(r"^\s*(Unused|In use)\s*$", re.I)), "the key usage badge")
        marked_unused = badge.inner_text().strip().lower() == "unused"
        bench.step = "Confirm Delete unused keys and wait for the unused control key to disappear"
        shown(_button(page, re.compile("^Delete unused( keys)?$", re.I)), "Delete unused keys").click()
        dialog = shown(_visible_dialog(page), "the unused key confirmation dialog")
        shown(_button(dialog, re.compile("^(Confirm|Continue)$", re.I)), "the cleanup confirmation").click()

        def cleaned():
            saved = {item["uuid"] for item in bench.api("GET", "security/keys")}
            return (saved,) if unused not in saved else None

        saved, = wait(cleaned, "removal of the unused control key", 25)
        _report(request, f"deploy_key_marked_unused={marked_unused} unused_removed=True "
                f"deploy_key_present={key in saved} server_key_present={login in saved}")
        readable = _reread_config(bench, request, link, original, tip)
        check(not marked_unused and key in saved and login in saved and readable,
              f"After unused key cleanup, Git key marked unused={marked_unused}, key present={key in saved}, "
              f"server key present={login in saved}, Git read after cleanup succeeded={readable}")


def test_PRSS_65(bench, remote, page, request):
    """Name the SFTP storage that still prevents key deletion after the second server changes keys."""
    route = "servers/" + remote
    original = _server_key(bench, remote)["uuid"]
    title, storage_name = name(), name()
    private, public = _key_pair()
    key = bench.api("POST", "security/keys", 201, {"name": title, "private_key": private})["uuid"]
    del private
    bench.step = "Use one key for the second server and a saved SFTP backup destination"
    with _authorize_on_box(public):
        try:
            bench.api("PATCH", route, 201, {"private_key_uuid": key})
            check(_server_key(bench, remote)["uuid"] == key, "The second server did not select the shared key")
            # Only save the reference. Do not validate the endpoint or send a backup.
            data = dict(type="sftp", name=storage_name, endpoint=f"sftp://{S3_ADDRESS}", key="probe",
                        private_key_uuid=key, is_usable=False)
            storage = "s3-storages/" + bench.api("POST", "s3-storages", 201, data)["uuid"]
        finally:
            bench.api("PATCH", route, 201, {"private_key_uuid": original})

    bench.step = "Check the only remaining use before trying to delete the old server key"
    check(_server_key(bench, remote)["uuid"] == original and bench.api("GET", storage)["private_key_uuid"] == key,
          "Expected only the SFTP storage to retain the key")
    code = bench.http.delete("security/keys/" + key).status_code
    check(code == 422, f"Expected HTTP 422 for the SFTP key. Got HTTP {code}")
    visit(bench, page, "/security/private-key")
    bench.step = "Compare the dashboard key list and the Used by section of the key editor"
    edit = shown(_button(page, "Edit " + title), "the former server key")
    marked = edit.locator("xpath=../..").get_by_text("In use", exact=True).is_visible()
    edit.click()
    editor = shown(page.get_by_role("dialog", name="Edit Private Key"), "the private key editor")
    shown(editor.get_by_text("Used by", exact=True), "the key usage section")
    disabled = shown(_button(editor, "Delete"), "the key delete button").is_disabled()
    empty = editor.get_by_text("Nothing uses this key.", exact=True).is_visible()
    listed = editor.get_by_text(storage_name, exact=True).is_visible()
    _report(request, f"key delete HTTP={code} marked_in_use={marked} delete_disabled={disabled} "
            f"nothing_uses_this_key={empty} storage_listed={listed}")
    check(marked and disabled and listed and not empty,
          f"HTTP 422 for the saved SFTP key. In use={marked}, Delete disabled={disabled}, "
          f"'Nothing uses this key.'={empty}, storage listed={listed}")


# The deletion cases must follow the cases that need the original server.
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


def test_PRSS_36(bench, second_server):
    """Delete a server with a queued deployment while a localhost build continues."""
    remote = second_server
    # PRSS-24 can have removed the registration in a full run. Reuse the same Docker daemon.
    if "PRSS-24" in os.environ["CASES"].split() and bench.http.get(f"servers/{remote}").status_code == 404:
        remote = _register(bench)
    _validate(bench, remote, True)
    route = f"servers/{remote}"
    bench.step = "Give the second server one slot and prepare a waiting application"
    bench.api("PATCH", route, 201, {"concurrent_builds": 1})
    waiting = _app(bench, _where(bench, remote))
    pending = []
    (control, marker), (busy, _) = _parallel(bench, remote, pending, 30)
    local_job, remote_job = pending
    queued = _queued(bench, pending, _uuid(waiting))
    bench.step = "Delete the second server while the first build runs and the second waits"
    check(remote_job in _helpers(_inside) and _deployment_state(bench, queued) == "queued",
          "The second server was no longer busy with one deployment waiting")
    bench.api("DELETE", route + "?force=true&remove_resources_from_server=true")
    bench.step = "Wait for the deleted server and its applications to disappear"
    wait(lambda: all(bench.http.get(path).status_code == 404 for path in (route, busy, waiting)),
         "removal of the server and both applications", 65)
    _finish(bench, local_job)
    bench.step = "Verify the independent localhost build and both deleted deployments"
    page = docker("exec", _one(docker, control), "wget", "-qO-", "http://127.0.0.1/")
    check(page == marker, "Deleting the second server interrupted the localhost deployment")

    def ended(job):
        response = bench.http.get("deployments/" + job)
        if response.status_code == 404:
            return True
        check(response.status_code == 200, "Could not read the deployment after server deletion")
        status = response.json()["status"]
        check(status != "finished", "A deployment succeeded after its server was deleted")
        return status in ("failed", "cancelled-by-user", "skipped")

    wait(lambda: ended(queued), "the queued deployment to disappear or end after server deletion", 20)
    wait(lambda: ended(remote_job), "the active deployment to disappear or end after server deletion", 20)
    bench.step = "Wait for the cancelled build helpers to stop and be removed from both servers"

    def remaining():
        found = []
        for engine, server in ((_inside, "second server"), (docker, "localhost")):
            rows = engine("ps", "-a", "--format", "{{.Names}} {{.State}}")
            states = dict(row.split() for row in rows.splitlines())
            for job, role in ((remote_job, "active"), (queued, "queued")):
                if job in states:
                    found.append(f"{role} helper on {server} is {states[job]}")
        return found

    # The parallel 30s control build has already finished. Allow a full default
    # stop grace period (30s) plus 20s for the worker and Docker's --rm cleanup.
    try:
        wait(lambda: not remaining(), "removal of both deployment helpers", 50)
    except CheckFailed:
        left = remaining()
        check(not left, "After 50s of cleanup, " + ", ".join(left))
    for engine in (_inside, docker):
        check(not _app_ids(engine, waiting, stopped=True), "The queued application ran after server deletion")
        check(not _app_ids(engine, busy, stopped=True), "The active application survived server deletion")


def test_PRSS_66(bench, second_server, request, tmp_path):
    """Keep a working Git link when deleting the server used only to read coolify.json for localhost."""
    remote = second_server
    if bench.http.get("servers/" + remote).status_code == 404:
        remote = _register(bench)
    _validate(bench, remote, True)
    route = "servers/" + remote
    with _git_config_link(bench, remote, tmp_path, plan_on_localhost=True) as (key, link, original, tip):
        bench.step = "Check the second server only reads the repository and has no deployed resources"
        check(bench.api("GET", link)["server_uuid"] == remote, "The link did not select the second server")
        check(not bench.api("GET", route + "/resources"), "This case needs a server with no other resources")
        bench.step = "Delete the Git reader without force and inspect the existing link"
        code = bench.http.delete(route).status_code
        server = bench.http.get(route).status_code
        reader = bench.api("GET", link)["server_uuid"]
        saved = any(row["uuid"] == key for row in bench.api("GET", "security/keys"))
        _report(request, f"server delete HTTP={code} server GET HTTP={server} link_has_reader={bool(reader)} "
                f"key_present={saved} host_running={bool(_ready())}")
        readable = _reread_config(bench, request, link, original, tip)
        check(saved and reader and readable and (server == 200 or reader != remote),
              f"Deleting the Git reader returned HTTP {code}, server GET HTTP {server}, "
              f"link has a reader={bool(reader)}, key present={saved}, Git read after deletion succeeded={readable}")


@contextmanager
def _pending_plan(bench, destination):
    project = bench.project()
    title = bench.api("GET", "projects/" + project)["name"]
    bench.step = "Link production to coolify.json and leave the first database plan for approval"
    data = dict(project=title, environment="production", mode="api", auto_apply=False,
                server_uuid=bench.server, destination_uuid=destination)
    row = bench.api("POST", "config/links", 201, data)
    link = "config/links/" + row["uuid"]
    try:
        check(row["destination_uuid"] == destination, "The link did not select the requested destination")
        file = {"file": json.dumps(_document({"sample": {"type": "postgresql"}}))}
        first = bench.api("POST", link + "/apply", 200, file)
        check(first["status"] == "waiting_approval", "The first plan did not wait for approval")
        yield f"projects/{project}/environments/{row['environment_uuid']}", link, file, first["uuid"]
    finally:
        bench.http.delete(link)


def _link_warning(change):
    return any(word in change.text.lower() for word in ("coolify.json", "config link", "configuration link", "warning"))


def _repeat_plan(bench, request, change, link, file, original, detail):
    bench.step = "Submit the same coolify.json file again without approving any resources"
    reply = bench.http.post(link + "/apply", json=file)
    revision = reply.json() if reply.status_code in (200, 422) else {}
    fresh = bool(revision.get("uuid")) and revision["uuid"] != original
    works = reply.status_code == 200 and fresh and revision.get("status") == "waiting_approval"
    reason = next((text for text in ("more than one destination", "file has no environment")
                   if text in (revision.get("error") or "").lower()), "no new plan")
    if reply.status_code == 404:
        reason = "link not found"
    warning = _link_warning(change)
    result = (f"change HTTP={change.status_code}, link warning={warning}, {detail}, "
              f"same file HTTP={reply.status_code}, {'new plan ready' if works else reason}")
    _report(request, result)
    check(change.status_code in (200, 400, 409, 422) and
          (works or (change.status_code == 200 and warning and reply.status_code in (404, 422))), result)


def test_PRSS_67(bench, request):
    """Protect a Docker destination that a coolify.json link uses before its first approval."""
    server = host(bench)
    created = []
    try:
        # After deleting the selected network, two choices must remain. Otherwise Coolify picks the only one.
        for _ in range(2):
            created.append(_custom_destination(bench, server, docker, name()))
        selected = created[-1]
        with _pending_plan(bench, selected) as (_, link, file, original):
            bench.step = "Delete only the destination saved on the link"
            change = bench.http.delete("destinations/" + selected)
            saved = bench.api("GET", link)["destination_uuid"] == selected
            _repeat_plan(bench, request, change, link, file, original, f"destination still selected={saved}")
    finally:
        for destination in created:
            bench.http.delete("destinations/" + destination)


def test_PRSS_68(bench, request):
    """Warn before renaming the environment named in a working coolify.json file sent by API."""
    with _pending_plan(bench, _destination(bench, host(bench))) as (environment, link, file, original):
        bench.step = "Rename production with a plan waiting for approval"
        change = bench.http.patch(environment, json={"name": "staging"})
        renamed = bench.api("GET", link)["environment"] == "staging"
        _repeat_plan(bench, request, change, link, file, original, f"link now names staging={renamed}")


def _delete_with_plan(bench, request, *, whole_project):
    with _pending_plan(bench, _destination(bench, host(bench))) as (environment, link, file, original):
        target = environment.split("/environments/")[0] if whole_project else environment
        bench.step = "Delete the project" if whole_project else "Delete only the linked environment"
        change = bench.http.delete(target)
        history = bench.http.get(link + "/revisions")
        kept = history.status_code == 200 and any(row["uuid"] == original for row in history.json())
        _repeat_plan(bench, request, change, link, file, original,
                     f"history HTTP={history.status_code}, pending plan still listed={kept}")


def test_PRSS_69(bench, request):
    """Warn before deleting an environment with a coolify.json plan waiting for approval."""
    _delete_with_plan(bench, request, whole_project=False)


def test_PRSS_70(bench, request):
    """Warn before deleting a project whose production environment has a pending coolify.json plan."""
    _delete_with_plan(bench, request, whole_project=True)


@contextmanager
def _github_repository(repo):
    """Serve one sample with Git's HTTP backend because Coolify requests a shallow clone."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def serve(self):
            url = urlsplit(self.path)
            path = {"GET": "info/refs", "POST": "git-upload-pack"}[self.command]
            if url.path not in (f"/{repo.full_name}/{path}", f"/{repo.full_name}.git/{path}"):
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length", 0))
            result = subprocess.run(
                ["git", "http-backend"], input=self.rfile.read(length), capture_output=True, timeout=15,
                env=dict(os.environ, GIT_PROJECT_ROOT=str(repo.git_dir.parent), GIT_HTTP_EXPORT_ALL="1",
                         PATH_INFO=f"/{repo.git_dir.name}/{path}", QUERY_STRING=url.query,
                         REQUEST_METHOD=self.command, CONTENT_TYPE=self.headers.get("Content-Type", ""),
                         CONTENT_LENGTH=str(length), HTTP_GIT_PROTOCOL=self.headers.get("Git-Protocol", "")))
            headers, _, body = result.stdout.partition(b"\r\n\r\n")
            if result.returncode or b"Status:" in headers or not body:
                self.send_error(500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/x-git-upload-pack-" +
                             ("advertisement" if self.command == "GET" else "result"))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = serve

    # GitHub App checkouts drop custom ports. Give this repository port 80 on its own Docker address.
    gateway = docker("network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
    with HTTPServer((gateway, 0), Handler) as server:
        conf = repo.work_tree.parent / "default.conf"
        conf.write_text("server { listen 80; access_log off; location / { proxy_set_header Authorization ''; "
                        f"proxy_pass http://{gateway}:{server.server_port}; }} }}")
        docker("run", "-d", "--name", repo.slug, "-v", f"{conf}:/etc/nginx/conf.d/default.conf:ro", NGINX)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            address = docker("inspect", "-f", "{{.NetworkSettings.Networks.bridge.IPAddress}}", repo.slug)
            yield f"http://{ipaddress.IPv4Address(address)}"
        finally:
            server.shutdown()
            worker.join()
            docker("rm", "-f", repo.slug)


def test_PRSS_71(bench, request, tmp_path):
    """Keep a GitHub App that only a working coolify.json link uses."""
    server = host(bench)
    repo = Repository(tmp_path)
    contents = json.dumps(_document({"sample": {"type": "postgresql"}}))
    tip = repo.commit(MAIN, {"coolify.json": contents}, repo.base)
    with _github_repository(repo) as origin:
        source = _github_source(bench, html_url=origin)
        bench.step = "Check the first coolify.json read through the local GitHub App"
        data = dict(project=name(), environment="production", mode="git", auto_apply=False,
                    repository=repo.full_name, branch="main", source_type="github_app", source_uuid=source["uuid"],
                    server_uuid=server, destination_uuid=_destination(bench, server))
        link = "config/links/" + bench.api("POST", "config/links", 201, data)["uuid"]
        try:
            first = wait(lambda: bench.api("GET", link + "/revisions"), "the first GitHub App read", 45)[0]
            check(first.get("commit_sha") == tip and first.get("status") == "waiting_approval",
                  f"First GitHub App read failed ({_git_reason(first)}).")
            bench.step = "Delete the GitHub App while the link still uses it"
            change = bench.http.delete(f"github-apps/{source['id']}")
            saved = any(item["id"] == source["id"] for item in bench.api("GET", "github-apps"))
            linked = bench.http.get(link).status_code == 200
            warning = _link_warning(change)
            _report(request, f"GitHub App delete HTTP={change.status_code}, link warning={warning}, "
                    f"source present={saved}, link present={linked}")
            readable = _reread_config(bench, request, link, first["uuid"], tip)
            check((change.status_code in (400, 409, 422) and saved and linked and readable)
                  or (change.status_code == 200 and (warning or readable)),
                  f"GitHub App delete HTTP={change.status_code}, link warning={warning}, source present={saved}, "
                  f"link present={linked}, same commit read={readable}")
        finally:
            bench.http.delete(link)


def _notice(reply):
    # Only report whether Coolify mentions a dependency. Responses can contain application settings.
    check(reply.status_code in (200, 400, 409, 422), f"Unexpected change response HTTP {reply.status_code}")
    body = reply.json()
    message = str(body.get("message", "")).lower()
    return bool(body.get("warning") or body.get("warnings") or
                any(word in message for word in ("in use", "used by", "referenc", "depend", "shared volume",
                                                 "scheduled task", "backup schedule", "warning")))


def _change_shared_variable(bench, request, *, rename):
    host(bench)
    project, app, _, _ = create(bench)
    marker = name()
    scope = "project" if rename else "team"
    route = f"projects/{project}/envs" if rename else "team/envs"
    key = "PRSS_" + name().replace("-", "_").upper()
    reference = "{{" + scope + "." + key + "}}"
    bench.step = "Use a shared variable as the text served by the application"
    saved = bench.api("POST", route, 201, {"key": key, "value": marker})
    set_marker(bench, app, reference)
    _finish(bench, queue(bench, app))
    verify(bench, app, marker)
    before = containers(app)[0]

    item = f"{route}/{saved['id']}"
    bench.step = "Rename the project variable" if rename else "Delete the team variable"
    change = bench.http.patch(item, json={"key": key + "_NEW"}) if rename else bench.http.delete(item)
    warned = _notice(change)
    keys = {row["key"] for row in bench.api("GET", route)}
    changed = key not in keys and (not rename or key + "_NEW" in keys)
    details = f"change HTTP={change.status_code}, changed={changed}, warning={warned}"
    _report(request, details)
    check(changed == (change.status_code == 200), "The shared variable list disagrees with the response")

    # Change an unrelated setting to require a new container even if the image did not change.
    bench.api("POST", f"applications/{app}/envs", 201,
              dict(key="PRSS_RELEASE", value="second", is_runtime=True, is_buildtime=False))
    deployment = queue(bench, app)
    bench.step = "Check the next deployment and read its HTTP response"
    state = wait(lambda: status if (status := _deployment_state(bench, deployment))
                 in ("finished", "failed", "cancelled") else None, "the new deployment to finish", 80)
    check(state == "finished", f"{details}, next deployment {state}")

    def page_text():
        ids = containers(app)
        if len(ids) != 1 or ids[0] == before:
            return None
        address = docker("inspect", "-f", "{{.NetworkSettings.Networks.coolify.IPAddress}}", ids[0])
        response = response_at(f"http://{ipaddress.IPv4Address(address)}:8080/")
        return response if response is not None and response.status_code == 200 else None

    body = wait(page_text, "the new application container to serve HTTP 200", 30).text
    result = "original value" if body == marker else "literal reference" if body == reference else "different value"
    _report(request, f"new deployment finished, HTTP 200 served {result}")
    check(body == marker or (changed and warned), f"{details}, the new application served {result}")


def test_PRSS_72(bench, request):
    """Warn before deleting a team variable used by a running application."""
    _change_shared_variable(bench, request, rename=False)


def test_PRSS_73(bench, request):
    """Warn or update the application reference when its project variable is renamed."""
    _change_shared_variable(bench, request, rename=True)


def _edit_stack(bench, request, route, compose):
    change = bench.http.patch(route, json={"docker_compose_raw": encoded(compose)})
    warned = _notice(change)
    _report(request, f"Compose edit HTTP={change.status_code}, warning={warned}")
    check(change.status_code == 200 or warned, "The Compose edit failed without a reason about the dependency")
    return change.status_code == 200, warned


def test_PRSS_74(bench, request):
    """Warn before removing the target of an enabled service task while two other parts stay online."""
    marker = name()
    keep = "services:\n" + _web("web", name()) + _web("api", name())
    route, (web, api, worker) = service(bench, keep + _web("worker", marker), "web", "api", "worker")
    _status(bench, route, "running")
    task = _task(bench, route, "cat /tmp/index.html", frequency="@yearly", container="worker")
    first = _execute(bench, task, "success")
    check((first.get("message") or "").strip() == marker, "The first task did not read the worker's file")

    bench.step = "Remove just the worker from the Compose file"
    saved, warned = _edit_stack(bench, request, route, keep)
    if not saved:
        return
    _restart(bench, route, web, api)
    wait(lambda: inspect(worker["Name"].lstrip("/")) is None, "the worker container to be removed", 40)
    _status(bench, route, "running")
    bench.step = "Check the saved task and run it again while both remaining parts run"
    tasks = bench.api("GET", route + "/scheduled-tasks")
    row = next((t for t in tasks if t["uuid"] == task.rsplit("/", 1)[1]), None)
    enabled = bool(row and row.get("enabled"))
    stale = bool(row and row.get("container") == "worker")
    result = f"worker removed, task listed={bool(row)}, enabled={enabled}, still targets worker={stale}"
    _report(request, result)
    if not enabled:
        return
    previous = {item["uuid"] for item in _task_history(bench, task)}
    bench.api("POST", task + "/execute", 200, {})
    last = wait(lambda: next((item for item in _task_history(bench, task) if item["uuid"] not in previous
                              and item["status"] in ("success", "skipped", "failed") and item.get("finished_at")), None),
                "the task after removal of the worker", 55)
    missing = "no valid container" in (last.get("message") or "").lower()
    result += f", next task={last['status']}, no valid container={missing}"
    _report(request, result)
    check(warned or (last["status"] == "success" and (last.get("message") or "").strip() == marker), result)


def _volume_stack(volume, *, external=None):
    declaration = f"    name: {external}\n    external: true\n" if external else ""
    web = _web("web", "fixture", f"    volumes:\n      - {volume}:/data\n")
    return f"services:\n{web}volumes:\n  {volume}:\n{declaration}"


def _mounted_volume(row):
    matches = [m["Name"] for m in row["Mounts"] if m["Type"] == "volume" and m["Destination"] == "/data"]
    check(len(matches) == 1, "Docker did not mount one named volume at /data")
    return matches[0]


def _write_marker(row, value):
    docker("exec", row["Id"], "sh", "-ec", 'printf %s "$1" > /data/marker', "sh", value)
    check(docker("exec", row["Id"], "cat", "/data/marker") == value, "The live volume lost the test file")


def _backup_marker(bench, path):
    saved = _execution(bench, path, _start_backup(bench, path))
    with _archive(saved) as archive:
        member = _members(archive).get("marker")
        return _data(archive, member) if member else None


def test_PRSS_75(bench, request):
    """Warn if replacing a service volume leaves its backup schedule archiving the old data."""
    route, [web] = service(bench, _volume_stack("original"), "web")
    old, new = name(), name()
    _write_marker(web, old)
    path = _volume(bench, route, "/data")
    schedule = bench.api("PUT", path, 201, {"enabled": True, "frequency": "0 0 1 1 *", "save_s3": False})
    check(schedule["enabled"] and _backup_marker(bench, path) == old.encode(),
          "The initial volume backup did not contain the live file")

    bench.step = "Keep the service part and mount path but replace the named volume"
    saved, warned = _edit_stack(bench, request, route, _volume_stack("replacement"))
    if not saved:
        return
    [current] = _restart(bench, route, web)
    check(_mounted_volume(current) != _mounted_volume(web), "Docker still uses the original volume")
    _write_marker(current, new)
    bench.step = "Run the original backup schedule and compare the archive with the active volume"
    response = bench.http.get(path)
    check(response.status_code in (200, 404), f"Schedule lookup HTTP {response.status_code}")
    if response.status_code == 404 or not response.json()["enabled"]:
        _report(request, "The old schedule is no longer active")
        return
    check(response.json()["uuid"] == schedule["uuid"], "Another schedule replaced the original one")
    archived = _backup_marker(bench, path)
    result = (f"warning={warned}, original schedule enabled, backup succeeded, "
              f"old data={archived == old.encode()}, current data={archived == new.encode()}")
    _report(request, result)
    check(warned or archived == new.encode(), result)


def test_PRSS_76(bench, request):
    """Protect a volume that a stopped second service still mounts when the owner is deleted."""
    owner, [writer] = service(bench, _volume_stack("records"), "web")
    volume = _mounted_volume(writer)
    marker = name()
    _write_marker(writer, marker)
    reader, [client] = service(bench, _volume_stack("shared", external=volume), "web")
    check(_mounted_volume(client) == volume and docker("exec", client["Id"], "cat", "/data/marker") == marker,
          "The second service could not read the owner's file")
    reader_name = client["Name"].lstrip("/")
    _status(bench, reader, "running")
    bench.step = "Stop the reader in Coolify so Docker releases its mount"
    bench.api("POST", reader + "/stop?docker_cleanup=false", 200, {})
    wait(lambda: inspect(reader_name) is None, "removal of the stopped reader container", 45)
    _status(bench, reader, "exited")
    check(volume in docker("volume", "ls", "-q").splitlines(), "Stopping the reader removed the volume")
    folder = "/data/coolify/" + owner
    _host_output("test", "-d", folder)

    bench.step = "Delete only the owner with default volume handling and no Docker cleanup"
    change = bench.http.delete(owner + "?docker_cleanup=false")
    warned = _notice(change)
    if change.status_code == 200:
        # Both implementations delete the configuration folder after processing the volumes.
        wait(lambda: _host_output("test", "-d", folder, allow_missing=True) is None,
             "the owner deletion job to remove its folder", 50)
    present = volume in docker("volume", "ls", "-q").splitlines()
    linked = any(row["name"] == volume for row in bench.api("GET", reader + "/storages")["persistent_storages"])
    result = (f"owner delete HTTP={change.status_code}, warning={warned}, "
              f"reader still lists volume={linked}, Docker volume present={present}")
    _report(request, result)
    bench.step = "Start the reader again and check its saved file"
    start = bench.http.post(reader + "/start", json={})
    current = None
    if start.status_code == 200:
        try:
            current = wait(lambda: row if (row := inspect(reader_name)) and row["State"]["Running"] else None,
                           "the second service to restart", 40)
        except CheckFailed:
            if present:
                raise
    intact = bool(current and docker("exec", current["Id"], "sh", "-c", "cat /data/marker 2>/dev/null || true") == marker)
    result += f", reader start HTTP={start.status_code}, running={bool(current)}, file intact={intact}"
    _report(request, result)
    check(intact or (change.status_code == 200 and warned), result)
