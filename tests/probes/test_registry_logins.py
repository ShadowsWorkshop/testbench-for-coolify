"""Compare Docker Registries > Used by with actual private image pulls.

Use the PRUP-08 registry setup inside the second Docker host. Both servers
can reach the same private registry. The build test also uses the ordinary
test registry for its output, so a push cannot hide a missing base image.
"""

import re
import secrets
import signal
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..running import IMAGE, host, inspect, running
from . import test_build_server as builds
from . import test_compose_apps as compose
from . import test_running_releases as releases
from . import test_running_upkeep as upkeep
from . import test_second_server as second
from . import test_service_edits as edits
from .test_compose_apps import git_http  # noqa: F401 (local Git fixture)
from .test_image_reports import fixture_registry, run
from .test_status import _app, _location, _uuid


PRIVATE = "localhost:18501"
OUTPUT = "localhost:18500"


def _rows(bench, server):
    data = bench.api("GET", f"servers/{server}/registries")
    check(not data.get("error"), "Control failed. Coolify could not read the server registry list")
    return data["registries"]


@contextmanager
def _login(bench, server, user, password):
    route = f"servers/{server}/registries"
    entry = route + "/" + PRIVATE
    check(not any(r["registry"] == PRIVATE and r["logged_in"] for r in _rows(bench, server)),
          "Control failed. The new registry already has a server login")
    reply = bench.http.post(route, json=dict(registry=PRIVATE, username=user, password=password))
    check(reply.status_code == 200, f"Control failed. Server login returned HTTP {reply.status_code}")
    try:
        bench.api("POST", entry + "/check", 200, {})
        check(any(r["registry"] == PRIVATE and r["logged_in"] and r["username"] == user
                  for r in _rows(bench, server)), "Control failed. The server did not list the checked login")
        yield
    finally:
        bench.api("DELETE", entry)


@pytest.fixture(scope="module")
def registry(instance, request):
    # Same two-host layout as test_build_server.builder, with a second loopback
    # port for the private source. The registry seed uses a separate Docker config.
    primary = host(instance)
    fixture_registry(instance)
    run("docker", "pull", IMAGE)
    instance.step = "Prepare the test build server and two local registries"
    second._build_host(request)
    box = second.BOX
    docker("run", "-d", "--init", "--privileged", "--tmpfs", "/run", "--network", "coolify",
           "--network-alias", second.ALIAS, "--name", box, "-p", "127.0.0.1:18500:18500",
           "-p", "127.0.0.1:18501:18501", box)
    try:
        daemon = wait(second._ready, "the second Docker daemon", 25)
        check(daemon != docker("info", "--format", "{{.ID}}"), "Control failed. Both hosts use the same daemon")
        builder = second._register(instance)
        second._validate(instance, builder, True)
        with second._builder(instance, builder), TemporaryDirectory() as folder:
            user, password = name(), secrets.token_urlsafe(24)
            # Same call as test_running_upkeep._seed_registry, which works.
            entry = run("docker", "run", "--rm", "httpd:2.4.66-alpine", "htpasswd", "-nbB", user, password,
                        failure="Could not prepare the registry fixture")
            # Write it inside the host. A copy into its rootfs can be hidden by a mount.
            run("docker", "exec", "-i", box, "sh", "-c", "cat > /root/registry-users && test -s /root/registry-users",
                data=entry + "\n", failure="Could not save the registry fixture on the second host")
            private = second._inside(
                "run", "-d", "-p", "18501:5000", "-v", "/root/registry-users:/auth/htpasswd:ro",
                "-e", "REGISTRY_AUTH=htpasswd", "-e", "REGISTRY_AUTH_HTPASSWD_REALM=Testbench",
                "-e", "REGISTRY_AUTH_HTPASSWD_PATH=/auth/htpasswd", "registry:2.8.3")
            upkeep._status(PRIVATE, 401, "/v2/", header="www-authenticate", port=18501)
            config = Path(folder) / "docker"
            config.mkdir()
            login = subprocess.run(["docker", "--config", str(config), "login", PRIVATE, "--username", user,
                                    "--password-stdin"], input=password + "\n", text=True, timeout=30,
                                   capture_output=True)
            # Report only the HTTP status or a fixed word, no other text.
            found = re.findall(r"\b[45]\d\d\b|unauthorized|refused|timeout|EOF|HTTPS|credentials", login.stderr)
            check(login.returncode == 0, f"Could not prepare the publisher login. Reason {sorted(set(found))[:5]}")
            instance.step = "Save and check the registry login on both servers"
            with _login(instance, primary, user, password), _login(instance, builder, user, password):
                yield str(config), private, builder
    finally:
        docker("rm", "-fv", box)


@pytest.fixture(autouse=True)
def _minute(registry):
    def expired(*_):
        raise CheckFailed("Actual: the deployment and registry comparison exceeded 60 seconds")

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.alarm(60)
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _reads(container, repository):
    # Count only successful manifest reads. Keep the registry log out of all messages.
    lines = docker("exec", second.BOX, "docker", "logs", container, logs=True).splitlines()
    path = "/v2/" + repository + "/manifests/"
    return sum(path in line and ('" 200 ' in line or "http.response.status=200" in line)
               and ("GET" in line or "HEAD" in line) for line in lines)


@contextmanager
def _pull(bench, registry):
    config, container, _ = registry
    bench.step = "Publish a fresh private image and remove its local tag"
    repository = "team/" + name()
    ref = PRIVATE + "/" + repository + ":1"
    docker("tag", IMAGE, ref)
    run("docker", "--config", config, "push", ref, failure="Could not publish the private test image")
    docker("image", "rm", ref)
    check(not upkeep._exists("image", ref) and not second._inside("image", "ls", "-q", ref),
          "Control failed. A server already has the new private image tag")
    before = _reads(container, repository)
    yield ref
    bench.step = "Confirm that the private registry served this repository during deployment"
    wait(lambda: _reads(container, repository) > before, "a successful private manifest request", 5)


def _usage(bench, route, kind, *, server=None):
    bench.step = "Compare the registry Used by list with the deployed resource"
    resource = bench.api("GET", route)["name"]
    rows = _rows(bench, server or bench.server)
    check(any(r["registry"] == PRIVATE and r["logged_in"] for r in rows),
          "Actual: the server no longer lists the working registry login")
    return [row["registry"] for row in rows for item in row["used_by"]
            if item["type"] == kind and item["name"] == resource]


def _web(ref, part="web"):
    return f"  {part}:\n    image: '{ref}'\n    environment:\n      TEST_MARKER: {part}\n"


def _service_action(bench, route, action):
    bench.step = "Wait for the service " + action
    activity = bench.api("POST", route + "/" + action, 200, {})["activity_id"]

    def finished():
        status = bench.api("GET", f"{route}/activities/{activity}")["status"]
        check(status not in ("failed", "error", "cancelled"), "Actual: the service could not start")
        return status == "finished"

    wait(finished, "the service operation to finish", 30)


def _start(bench, route, ref, *, previous=None):
    _service_action(bench, route, "restart" if previous else "start")
    web = running(bench, "web-" + route.split("/")[1], previous=previous)
    check(web["Config"]["Image"] == ref, "Actual: the service runs a different image")
    releases.serves_in_container(bench, web, "web")
    return web["Id"]


def _service_control(bench, registry, *, extra=""):
    with _pull(bench, registry) as ref:
        route = edits._stopped(bench, "services:\n" + _web(ref) + extra)
        cid = _start(bench, route, ref)
    check(_usage(bench, route, "Service").count(PRIVATE) == 1,
          "Control failed. Used by did not list the service with a literal private image once")
    return route, cid


def test_PRPJ_35(bench, registry):
    """List a service under its private registry when a Compose variable sets the image."""
    # DockerRegistryLogins.php:174-178,272-284 and registrylogins/users.go:51-52,77
    # read the service part's image expression before Compose expands the variable.
    route, old = _service_control(bench, registry)
    with _pull(bench, registry) as ref:
        edits._edit(bench, route, "services:\n" + _web("${WEB_IMAGE:-" + ref + "}"))
        _start(bench, route, ref, previous=old)
    used = _usage(bench, route, "Service")
    check(used == [PRIVATE], f"Actual: the service pulled and serves the private image. Used by lists it "
          f"{used.count(PRIVATE)} times under its registry and {len(used) - used.count(PRIVATE)} elsewhere")


def test_PRPJ_36(bench, registry):
    """Remove a service from Used by when its last private part disappears from Compose."""
    # parsers.php:2864-2869 and compose/parts.go:91-97 retain the removed part.
    # DockerRegistryLogins.php:174-178 and registrylogins/users.go:51-52 still count it.
    other = _web(IMAGE, "worker")
    route, old = _service_control(bench, registry, extra=other)
    uuid = route.split("/")[1]
    worker = running(bench, "worker-" + uuid)
    edits._edit(bench, route, "services:\n" + other)
    bench.step = "Apply the Compose edit and verify that only the worker remains"
    _service_action(bench, route, "restart")
    current = running(bench, "worker-" + uuid, previous=worker["Id"])
    releases.serves_in_container(bench, current, "worker")
    wait(lambda: inspect(old) is None and inspect("web-" + uuid) is None, "the old private part to disappear", 12)
    used = _usage(bench, route, "Service")
    check(IMAGE.split("/", 1)[0] in used, "Control failed. Used by omitted the remaining worker")
    check(PRIVATE not in used, "Actual: the private container is gone and the worker serves its page. "
          "Used by still says the service needs the removed part's registry")


def _application_control(bench, registry):
    with _pull(bench, registry) as ref:
        app, marker = releases.prepare(bench)
        releases.save(bench, app, docker_registry_image_name=ref.rsplit(":", 1)[0])
        web = releases.deploy_release(bench, app)
        releases.serves_in_container(bench, web, marker)
    check(_usage(bench, "applications/" + app, "Application") == [PRIVATE],
          "Control failed. Used by did not list the Docker Image application once")


def test_PRPJ_37(bench, registry, git_http, tmp_path):
    """List a Git Compose application beside a Docker Image application that uses the same login."""
    # ApplicationDeploymentJob.php:1061 and deploy/compose.go:107 pull the Compose images.
    # DockerRegistryLogins.php:166-168 and registrylogins/users.go:42-43,68-75
    # look only at docker_registry_image_name on the application.
    _application_control(bench, registry)
    with _pull(bench, registry) as ref:
        repo = compose.Repository(git_http, tmp_path / "source")
        repo.publish({compose.COMPOSE: "services:\n" + _web(ref)})
        app = compose.register(bench, repo)
        compose.deploy(bench, app)
        web = compose.part(bench, app)
        check(web["Config"]["Image"] == ref, "Control failed. Compose did not use the private image")
        releases.serves_in_container(bench, web, "web")
    used = _usage(bench, "applications/" + app, "Application")
    check(used.count(PRIVATE) == 1,
          f"Actual: both applications pulled private images and serve their pages. Used by lists the Docker "
          f"Image application once and the Git Compose application {used.count(PRIVATE)} times")


def test_PRPJ_38(bench, registry):
    """List the private base image registry and the output registry for a dedicated build server."""
    # DockerRegistryLogins.php:180-182,195-208 and registrylogins/users.go:92-98,117
    # list the output repository for the build. The Dockerfile also pulls a private base.
    builder = registry[2]
    _application_control(bench, registry)
    with _pull(bench, registry) as ref:
        marker = name()
        recipe = f"FROM {ref}\nENV TEST_MARKER={marker}\n"
        target = OUTPUT + "/team/" + name()
        route = _app(bench, _location(bench), dockerfile=recipe, ports_exposes="8080",
                     use_build_server=True, docker_registry_image_name=target, docker_registry_image_tag="1")
        state, flags, _ = builds._deploy(bench, route)
        check(state == "finished" and "builder" in flags,
              f"Actual: deployment {state}, dedicated build server selected {'builder' in flags}, "
              f"push failed {'push failed' in flags}")
        web = releases.live_release(bench, _uuid(route))
        check(web["Config"]["Image"].startswith(target) and not second._app_ids(second._inside, route),
              "Control failed. The deployment server did not run the build server's image")
        releases.serves_in_container(bench, web, marker)
    built = _usage(bench, route, "Build", server=builder)
    deployed = _usage(bench, route, "Application")
    check(OUTPUT in built and OUTPUT in deployed and PRIVATE not in deployed,
          "Control failed. The two servers did not list the registry used to deliver the build")
    check(PRIVATE in built, "Actual: the build server pulled a private base image and pushed the result. "
          "The application serves the new build. Used by lists only the output registry for this build")
