import os
import subprocess

import httpx
import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import queue
from ..running import host, inspect, proxy

IMAGE = "python:3.12.11-alpine3.22"
COMPOSE = "docker-compose.yaml"


def docker_checked(message, *args):
    try:
        return docker(*args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed(message) from None


def git(*args):
    try:
        return subprocess.check_output(
            ["git", "-c", "user.name=Testbench", "-c", "user.email=fixture@example.invalid",
             "-c", "core.hooksPath=/dev/null", *map(str, args)],
            env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_TERMINAL_PROMPT": "0"},
            text=True, timeout=30, stderr=subprocess.DEVNULL,
        ).strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The Git fixture command did not complete") from None


@pytest.fixture(scope="module")
def git_http(instance, tmp_path_factory):
    instance.step = "Start the runner Git HTTP fixture"
    directory = tmp_path_factory.mktemp("compose-git")
    server = name()
    gateway = docker_checked("Could not read the Docker host gateway", "network", "inspect",
                             "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}")
    check(gateway, "The Docker host gateway is missing")
    docker_checked("Could not start the Git HTTP fixture", "run", "-d", "--rm", "--name", server,
                   "-p", f"{gateway}::8080", "-v", f"{directory}:/repos:ro", IMAGE,
                   "python", "-m", "http.server", "8080", "--directory", "/repos")
    try:
        endpoint = docker_checked("Could not read the Git HTTP fixture port",
                                  "port", server, "8080/tcp")
        port = endpoint.partition("\n")[0].rpartition(":")[2]
        check(port.isdecimal(), "Docker did not publish the Git HTTP fixture port")
        origin = f"http://{gateway}:{port}"

        def ready():
            try:
                return httpx.get(origin + "/", timeout=2, trust_env=False).status_code == 200
            except httpx.TransportError:
                return False

        wait(ready, "the Git HTTP fixture", 30)
        yield directory, origin
    finally:
        docker_checked("Could not remove the Git HTTP fixture", "rm", "-f", server)


class Repository:
    def __init__(self, http, checkout):
        directory, origin = http
        self.checkout = checkout
        repo = name() + ".git"
        self.url = f"{origin}/{repo}"
        git("init", "--initial-branch=main", f"--separate-git-dir={directory / repo}", checkout)

    def publish(self, files):
        for relative, content in files.items():
            path = self.checkout / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git("-C", self.checkout, "add", "--", ".")
        git("-C", self.checkout, "commit", "-m", "Update Compose fixture")
        git("-C", self.checkout, "update-server-info")
        tip = git("-C", self.checkout, "rev-parse", "HEAD")
        advertised = git("ls-remote", self.url, "refs/heads/main")
        check(advertised.partition("\t")[0] == tip, "The HTTP repository did not advertise the fixture revision")


def register(bench, repo, **fields):
    server = host(bench)
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    bench.step = "Register the Git Compose application"
    application = bench.api("POST", "applications/public", 201, dict(
        project_uuid=project, environment_uuid=environment, server_uuid=server,
        git_repository=repo.url, git_branch="main", build_pack="dockercompose",
        docker_compose_location="/" + COMPOSE, is_git_shallow_clone_enabled=False,
        instant_deploy=False, is_auto_deploy_enabled=False, autogenerate_domain=False,
        name=name(),
    ) | fields)
    return application["uuid"]


def deploy(bench, app, *, expected="finished", start=False):
    if start:
        bench.step = "Start the stopped Compose application"
        deployment = bench.api("POST", f"applications/{app}/start", 200, {})["deployment_uuid"]
    else:
        deployment = queue(bench, app)
    bench.step = "Wait for the Git Compose deployment result"

    def terminal():
        state = bench.api("GET", f"deployments/{deployment}")["status"]
        if state in ("queued", "in_progress"):
            return False
        check(state == expected, f"The Git Compose deployment did not end as {expected}")
        return True

    wait(terminal, "a completed Git Compose deployment", 150)


def part(bench, app, service="web"):
    bench.step = "Find the running Compose service for the application"

    def find():
        ids = docker_checked("Could not list the Compose containers", "ps", "-q",
                             "--filter", f"name={app}",
                             "--filter", f"label=com.docker.compose.service={service}").splitlines()
        return inspect(ids[0]) if len(ids) == 1 else None

    return wait(find, "one running container for the Compose service", 45)


def run_in(container, *args):
    return docker_checked("Could not read the fixture inside the running container",
                          "exec", container["Id"], *args)


def read_env(container, key):
    return dict(item.partition("=")[::2] for item in container["Config"]["Env"]).get(key)


def web(extra="", *, service="web", image=True):
    return f"  {service}:\n" + (f"    image: {IMAGE}\n" if image else "") + """    init: true
    command: [sleep, '3600']
""" + extra


def test_PRDC_01(bench, git_http, tmp_path):
    """Build the selected target from a context relative to a nested Compose file."""
    bench.step = "Publish a nested Compose build with a custom Dockerfile"
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({
        "ops/stack.yml": "services:\n" + web("""    build:
      context: ./recipe
      dockerfile: Containerfile
      target: app
      args:
        PRDC_FLAVOR: requested
""", image=False),
        "ops/recipe/Containerfile": f"""FROM {IMAGE} AS app
ARG PRDC_FLAVOR
ENV PRDC_TARGET=${{PRDC_FLAVOR}}
FROM {IMAGE} AS other
ENV PRDC_TARGET=other
""",
    })
    app = register(bench, repo, docker_compose_location="/ops/stack.yml")
    deploy(bench, app)
    container = part(bench, app)
    bench.step = "Read the argument baked into the requested build target"
    check(read_env(container, "PRDC_TARGET") == "requested",
          "The container did not use the requested build target and argument")


def test_PRDC_02(bench, git_http, tmp_path):
    """Mount a tracked file relative to the nested Compose file."""
    bench.step = "Publish a Compose file with a relative read-only bind"
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({
        "ops/stack.yml": "services:\n" + web("    volumes: [./marker.txt:/marker.txt:ro]\n"),
        "ops/marker.txt": "from Compose directory\n",
        "marker.txt": "from repository root\n",
    })
    app = register(bench, repo, docker_compose_location="/ops/stack.yml",
                   is_preserve_repository_enabled=True)
    deploy(bench, app)
    container = part(bench, app)
    bench.step = "Read the mounted repository file"
    check(run_in(container, "cat", "/marker.txt") == "from Compose directory",
          "The bind did not use the file relative to the Compose file")


def test_PRDC_03(bench, git_http, tmp_path):
    """Load a tracked env file selected by a Compose variable fallback."""
    bench.step = "Publish a Compose file with an interpolated env file path"
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({
        COMPOSE: "services:\n" + web("    env_file: ${PRDC_ENV_PATH:-./probe.env}\n"),
        "probe.env": "PRDC_FROM_FILE=tracked\n",
    })
    app = register(bench, repo)
    deploy(bench, app)
    container = part(bench, app)
    bench.step = "Read the variable from the selected repository env file"
    check(read_env(container, "PRDC_FROM_FILE") == "tracked", "The selected env file did not reach the container")


def test_PRDC_04(bench, git_http, tmp_path):
    """Keep the Compose project identity when a custom start command runs again."""
    bench.step = "Publish the custom-start fixture"
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({COMPOSE: "services:\n" + web()})
    app = register(bench, repo, docker_compose_custom_start_command="docker compose up -d")
    deploy(bench, app)
    old = part(bench, app)
    route = f"applications/{app}"
    bench.step = "Wait for the application to report that it is running"
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the running application status", 60)
    bench.step = "Stop the Compose application"
    bench.api("POST", route + "/stop", 200, {"docker_cleanup": False})
    bench.step = "Wait for the application to report that it has stopped"
    wait(lambda: bench.api("GET", route)["status"].startswith("exited"), "the exited application status", 60)
    deploy(bench, app, start=True)
    current = part(bench, app)
    bench.step = "Compare the Compose project labels before and after the start"
    label = "com.docker.compose.project"
    project = old["Config"]["Labels"].get(label)
    check(project and current["Config"]["Labels"].get(label) == project,
          "The custom start command changed the application Compose project")


def test_PRDC_05(bench, git_http, tmp_path):
    """Resolve a custom build command env file from the application base directory."""
    bench.step = "Publish a Compose build below the repository root"
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({
        f"app/{COMPOSE}": "services:\n" + web("""    build:
      context: .
      args:
        PRDC_BUILD_FLAVOR: ${PRDC_BUILD_FLAVOR:-missing}
""", image=False),
        "app/Dockerfile": f"FROM {IMAGE}\nARG PRDC_BUILD_FLAVOR\nENV PRDC_IMAGE_FLAVOR=${{PRDC_BUILD_FLAVOR}}\n",
        "app/build-input.env": "PRDC_BUILD_FLAVOR=from-base-directory\n",
    })
    app = register(bench, repo, base_directory="/app",
                   docker_compose_custom_build_command="docker compose --env-file ./build-input.env build")
    deploy(bench, app)
    container = part(bench, app)
    bench.step = "Read the value baked into the image by the custom command"
    check(read_env(container, "PRDC_IMAGE_FLAVOR") == "from-base-directory",
          "The custom build did not use the base directory env file")


def test_PRDC_06(bench, git_http, tmp_path):
    """Remove a service that is absent from the next Git revision."""
    bench.step = "Publish a stack with two services"
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({COMPOSE: "services:\n" + web() + web(service="worker")})
    app = register(bench, repo)
    deploy(bench, app)
    removed = part(bench, app, "worker")
    bench.step = "Publish the new revision without the worker"
    repo.publish({COMPOSE: "services:\n" + web("    environment: {PRDC_REVISION: second}\n")})
    deploy(bench, app)
    current = part(bench, app)
    bench.step = "Check that the new revision runs and the old worker is gone"
    check(read_env(current, "PRDC_REVISION") == "second", "The remaining service did not apply the new revision")
    wait(lambda: inspect(removed["Id"]) is None, "removal of the old worker container", 30)


def test_PRDC_07(bench, git_http, tmp_path):
    """Route each service domain to its own internal port without publishing host ports."""
    proxy(bench)
    bench.step = "Publish two services with no published ports"
    repo = Repository(git_http, tmp_path / "checkout")
    web_host = name() + ".127.0.0.1.sslip.io"
    worker_host = name() + ".127.0.0.1.sslip.io"
    repo.publish({COMPOSE: f"""services:
  web:
    image: {IMAGE}
    init: true
    command: [python, -m, http.server, '8080']
  worker:
    image: {IMAGE}
    init: true
    command: [python, -m, http.server, '8081']
"""})
    app = register(bench, repo, docker_compose_domains=[
        {"name": "web", "domain": f"http://{web_host}:8080"},
        {"name": "worker", "domain": f"http://{worker_host}:8081"},
    ])
    deploy(bench, app)

    def responds(hostname):
        try:
            return httpx.get("http://127.0.0.1/", headers={"Host": hostname},
                             timeout=3, trust_env=False).status_code == 200
        except httpx.TransportError:
            return False

    bench.step = "Send a request to each domain through the proxy"
    wait(lambda: responds(web_host), "the web domain to return HTTP 200", 45)
    wait(lambda: responds(worker_host), "the worker domain to return HTTP 200", 45)


def test_PRDC_08(bench, git_http, tmp_path):
    """Keep the old container running when a new Git revision fails to build."""
    bench.step = "Publish a working Compose revision"
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({COMPOSE: "services:\n" + web("    environment: {PRDC_REVISION: working}\n")})
    app = register(bench, repo)
    deploy(bench, app)
    old = part(bench, app)
    bench.step = "Publish a revision with a Dockerfile that fails during build"
    repo.publish({
        COMPOSE: "services:\n" + web("    build: .\n", image=False),
        "Dockerfile": f"FROM {IMAGE}\nRUN false\n",
    })
    deploy(bench, app, expected="failed")
    bench.step = "Check that the previous container still runs"
    current = inspect(old["Id"])
    check(current and current["State"]["Running"], "The failed build stopped the previous container")
    check(read_env(current, "PRDC_REVISION") == "working", "The failed build replaced the working revision")


def test_PRDC_09(bench, git_http, tmp_path):
    """Keep retained volume data while removing an obsolete mount on redeploy."""
    bench.step = "Publish the Compose revision with both mounts"
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({
        COMPOSE: "services:\n" + web("    volumes: [kept:/kept, obsolete:/obsolete]\n")
        + "volumes: {kept: {}, obsolete: {}}\n",
    })
    app = register(bench, repo)
    deploy(bench, app)
    old = part(bench, app)
    bench.step = "Write fixture data into the volume that the next revision retains"
    run_in(old, "sh", "-c", "echo retained > /kept/probe")
    bench.step = "Publish the revision with only the retained mount"
    repo.publish({
        COMPOSE: "services:\n" + web("    volumes: [kept:/kept]\n") + "volumes: {kept: {}}\n",
    })
    deploy(bench, app)
    current = part(bench, app)
    bench.step = "Check the live mount list and the retained data"
    check(not any(mount["Destination"] == "/obsolete" for mount in current["Mounts"]),
          "The new revision still mounts the obsolete volume")
    check(run_in(current, "cat", "/kept/probe") == "retained", "The retained volume lost its data")


def test_PRDC_10(bench, git_http, tmp_path):
    """Mount a Compose config from a tracked file during a normal deployment."""
    bench.step = "Publish a stack with a config file in its repository"
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({
        COMPOSE: "services:\n" + web("""    configs:
      - source: message
        target: /probe-message
""") + "configs: {message: {file: ./message.txt}}\n",
        "message.txt": "tracked Compose config\n",
    })
    app = register(bench, repo)
    deploy(bench, app)
    container = part(bench, app)
    bench.step = "Read the mounted config file after deployment"
    check(run_in(container, "cat", "/probe-message") == "tracked Compose config",
          "The mounted config did not contain the tracked file")
