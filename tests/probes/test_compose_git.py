"""Exercise Compose applications from a local Git repository on the runner."""
import json
import re
from contextlib import contextmanager, suppress

import httpx

from ..bench import CheckFailed, check, name, wait
from ..deployment import containers, encoded, queue
from ..running import host, inspect, proxy
from .test_compose_apps import (
    COMPOSE, IMAGE, Repository, docker_checked, git, git_http, part, read_env, register, run_in, web,
)
from .test_copies import _mv_create_app, _mv_get_file, _mv_put_file, _storage
from .test_import_restore import POSTGRES, _db, _file, _query
from .test_mounts import _matches, _mount, _update
from .test_previews import _history
from .test_services import service


def _publish(bench, git_http, tmp_path, files):
    bench.step = "Publish a local Git repository with the Compose fixture"
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish(files)
    return repo


def _terminal(bench, deployment, timeout=65):
    def terminal():
        row = bench.api("GET", f"deployments/{deployment}")
        state = row["status"]
        bench.step = f"Wait for a terminal deployment, last state {state}"
        return row if state not in ("queued", "in_progress", "pending") else False

    return wait(terminal, "the terminal deployment state", timeout)


def _deploy(bench, app, expected="finished", timeout=65, *, raw=False):
    deployment = queue(bench, app)
    row = _terminal(bench, deployment, timeout)
    state = row["status"]
    if state != expected:
        raise CheckFailed(f"Expected deployment {expected}, got {state}{_failure_hint(row, raw=raw)}")
    return deployment


def _parts(app, service, *, all_states=False):
    ids = docker_checked("Could not list the application containers", "ps", "-aq" if all_states else "-q",
                         "--filter", f"name={app}",
                         "--filter", f"label=com.docker.compose.service={service}").splitlines()
    return [row for container in ids if (row := inspect(container)) is not None]


def _failure_hint(deployment, *, raw=False):
    # Report recognized diagnostics without publishing log content or file paths.
    logs = json.dumps(deployment.get("logs") or "").lower()
    markers = (
        ("starting new application", "container start"),
        ("pulling image-based services", "image pull"),
        ("pulling & building required images", "image build"),
        ("starting deployment of", "repository or Compose preparation"),
    )
    errors = (
        ("invalid memory address", "nil pointer"),
        ("invalid project name", "invalid Compose project name"),
        ("no configuration file provided", "Compose file missing"),
        ("no services defined", "Compose file has no services"),
        ("undefined network", "undefined Compose network"),
        ("must be a mapping", "invalid Compose mapping"),
        ("no such file or directory", "file missing"),
        ("permission denied", "permission denied"),
        ("sql: no rows in result set", "database row missing"),
    )
    stage = next((label for marker, label in markers if marker in logs), "")
    error = next((label for marker, label in errors if marker in logs), "")
    hint = ", ".join(filter(None, (stage, error)))
    stage_hint = f" ({hint})" if hint else ""
    last_error = _raw_error(deployment) if raw else ""
    return stage_hint + (f" | deployment error: {last_error}" if last_error else "")


_ERROR_WORDS = frozenset("""
a access add address allocated already an and api application argument as assigned bash be bind
by cannot check cli command compose configuration connect connection container could daemon denied
directory docker does engine error exist exists expected failed file flag for found from get
has invalid is it json listen local mapping mode must name named network no not of on operation
or permission port project provided refused required resource running selected service shell source start
supported syntax that the this to type unable undefined unix unknown unsupported use valid value
version was with wrong yaml --env-file --project-directory --project-name
""".split())
_PATH = re.compile(r"(?<![\w.])/(?:[\w.\-]+/)*[\w.\-]+")
_TOKEN = re.compile(r"[^\s:,.!?()\[\]'\x22]+")
_START_ERROR_LIMIT = 200


def _raw_error(deployment):
    logs = deployment.get("logs") or []
    if isinstance(logs, str):
        try:
            logs = json.loads(logs)
        except ValueError:
            return ""
    if isinstance(logs, dict):
        logs = list(logs.values())
    if not isinstance(logs, list):
        return ""
    outputs = [entry.get("output", "") for entry in logs if isinstance(entry, dict)]
    failures = [output for output in outputs if isinstance(output, str) and "Deployment failed:" in output]
    if not failures:
        return ""
    failure = failures[-1]
    _, separator, reason = failure.partition("\nError: ")
    if not separator:
        _, _, reason = failure.partition("Deployment failed: ")
    line = next((text.strip() for text in reason.splitlines() if text.strip()), "")
    if not line or len(line) > _START_ERROR_LIMIT or any(symbol in line for symbol in ("=", "@", "://", "$")):
        return ""
    line = _PATH.sub("[path]", line)
    return _TOKEN.sub(lambda match: match[0] if match[0].lower() in _ERROR_WORDS or match[0] == "path"
                      else "[redacted]", line)


@contextmanager
def _direct_compose(repo):
    command = ("compose", "--project-name", name(), "--project-directory", str(repo.checkout),
               "--file", str(repo.checkout / COMPOSE))
    try:
        yield command
    finally:
        with suppress(CheckFailed):
            docker_checked("Could not remove the direct Compose fixture", *command,
                           "down", "--volumes", "--rmi", "local")


def _docker_reference(bench, repo, assertion, *, build=False):
    bench.step = "Check the same Git Compose file with Docker Compose directly"
    build_flags = ("--build",) if build else ()
    with _direct_compose(repo) as command:
        docker_checked("Direct Docker Compose did not meet the fixture assertion", *command,
                       "run", "--rm", "--no-deps", "-T", *build_flags, "web", "sh", "-ec", assertion)


def test_PRCQ_01(bench, git_http, tmp_path):
    """Deploy the Compose file in a repository subfolder."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("    environment: {PRCQ_LOCATION: root}\n"),
        f"ops/{COMPOSE}": "services:\n" + web("    environment: {PRCQ_LOCATION: nested}\n"),
    })
    app = register(bench, repo, docker_compose_location=f"/ops/{COMPOSE}")
    _deploy(bench, app)
    container = part(bench, app)
    bench.step = "Read the marker from the chosen Compose file"
    check(read_env(container, "PRCQ_LOCATION") == "nested", "The root Compose file supplied the container")


def test_PRCQ_02(bench, git_http, tmp_path):
    """Build the selected target from a different context and Dockerfile."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("""    build:
      context: ./worker
      dockerfile: containers/Workerfile
      target: selected
""", image=False),
        "worker/containers/Workerfile": f"""FROM {IMAGE} AS selected
COPY marker.txt /marker.txt
FROM {IMAGE} AS final
RUN echo wrong-stage >/marker.txt
""",
        "worker/marker.txt": "selected-context\n",
    })
    app = register(bench, repo)
    _deploy(bench, app)
    container = part(bench, app)
    bench.step = "Read the built file from the requested context and target"
    check(run_in(container, "cat", "/marker.txt") == "selected-context",
          "The requested context, Dockerfile or target did not supply the running image")


def test_PRCQ_03(bench, git_http, tmp_path):
    """Use a Compose build argument without changing its matching runtime variable."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("""    build:
      context: .
      args: {PRCQ_PHASE: build}
    environment: {PRCQ_PHASE: runtime}
""", image=False),
        "Dockerfile": f"""FROM {IMAGE}
ARG PRCQ_PHASE
RUN printf '%s' "$PRCQ_PHASE" >/phase
""",
    })
    _docker_reference(bench, repo, 'test "$(cat /phase)" = build && test "$PRCQ_PHASE" = runtime', build=True)
    app = register(bench, repo)
    _deploy(bench, app)
    container = part(bench, app)
    bench.step = "Read the build artifact and the runtime environment"
    check(run_in(container, "cat", "/phase") == "build", "The image did not receive the Compose build argument")
    check(read_env(container, "PRCQ_PHASE") == "runtime", "The build argument replaced the runtime value")


def test_PRCQ_04(bench, git_http, tmp_path):
    """Give BuildKit the Compose build secret from a tracked fixture file."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("""    build:
      context: .
      secrets: [sample]
""", image=False) + "secrets:\n  sample:\n    file: ./sample.txt\n",
        "Dockerfile": f"""FROM {IMAGE}
RUN --mount=type=secret,id=sample,required=true test "$(cat /run/secrets/sample)" = fixture && touch /used-fixture
""",
        "sample.txt": "fixture\n",
    })
    app = register(bench, repo)
    _deploy(bench, app)
    container = part(bench, app)
    bench.step = "Check that only the build could read the fixture file"
    run_in(container, "sh", "-c", "test -f /used-fixture && test ! -e /run/secrets/sample")


def test_PRCQ_05(bench, git_http, tmp_path):
    """Load a required env file and ignore a missing optional env file."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("""    env_file:
      - path: ./tracked.env
        required: true
      - path: ./optional.env
        required: false
"""),
        "tracked.env": "PRCQ_ENV_FILE=loaded\n",
    })
    app = register(bench, repo)
    _deploy(bench, app)
    container = part(bench, app)
    bench.step = "Read the required env file value in the running container"
    check(read_env(container, "PRCQ_ENV_FILE") == "loaded", "The tracked env file did not reach the container")


def test_PRCQ_06(bench, git_http, tmp_path):
    """Keep an inactive profile stopped during a default Compose deployment."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web() + web("    profiles: [extra-work]\n", service="extra"),
    })
    app = register(bench, repo)
    _deploy(bench, app)
    part(bench, app)
    bench.step = "Check that Docker did not create an inactive-profile container"
    check(not _parts(app, "extra", all_states=True), "An inactive profile created a container")


def test_PRCQ_07(bench, git_http, tmp_path):
    """Wait for a one-time dependency to finish before starting its consumer."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: f"""services:
  init-job:
    image: {IMAGE}
    restart: "no"
    command: [sh, -c, 'sleep 2 && echo ready > /shared/ready']
    volumes: [shared:/shared]
  web:
    image: {IMAGE}
    command: [sh, -c, 'test -f /shared/ready && exec sleep 3600']
    volumes: [shared:/shared]
    depends_on:
      init-job:
        condition: service_completed_successfully
volumes:
  shared: {{}}
""",
    })
    app = register(bench, repo)
    _deploy(bench, app)
    container = part(bench, app)
    ended = _parts(app, "init-job", all_states=True)
    bench.step = "Check the completed dependency and its consumer"
    check(len(ended) == 1 and ended[0]["State"]["Status"] == "exited" and ended[0]["State"]["ExitCode"] == 0,
          "The one-time dependency did not exit successfully")
    check(run_in(container, "cat", "/shared/ready") == "ready", "The consumer did not see the initialized marker")


def test_PRCQ_08(bench, git_http, tmp_path):
    """Mount a read-only bind file from the Git checkout."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("""    volumes:
      - type: bind
        source: ./data/marker.txt
        target: /marker.txt
        read_only: true
"""),
        "data/marker.txt": "tracked-bind\n",
    })
    _docker_reference(bench, repo, 'test "$(cat /marker.txt)" = tracked-bind')
    app = register(bench, repo, is_preserve_repository_enabled=True)
    _deploy(bench, app)
    container = part(bench, app)
    bench.step = "Read the tracked bind file and check its mount mode"
    check(run_in(container, "sh", "-c", "if test -f /marker.txt; then echo file; fi") == "file",
          "The tracked bind source was not mounted as a regular file")
    check(run_in(container, "cat", "/marker.txt") == "tracked-bind", "The bind mount did not read the tracked file")
    check(any(row["Destination"] == "/marker.txt" and row["Type"] == "bind" and not row["RW"]
              for row in container["Mounts"]), "Docker did not mount the tracked file read-only")


def test_PRCQ_09(bench, git_http, tmp_path):
    """Mount a Compose runtime secret only in the service that requests it."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("    secrets: [sample]\n") + web(service="other") +
        "secrets:\n  sample:\n    file: ./sample.txt\n",
        "sample.txt": "fixture-runtime\n",
    })
    _docker_reference(bench, repo, 'test "$(cat /run/secrets/sample)" = fixture-runtime')
    app = register(bench, repo, is_preserve_repository_enabled=True)
    _deploy(bench, app)
    target, other = part(bench, app), part(bench, app, "other")
    bench.step = "Check which containers can read the tracked runtime secret"
    check(run_in(target, "cat", "/run/secrets/sample") == "fixture-runtime",
          "The requested runtime secret did not reach its service")
    check(run_in(other, "sh", "-c", "if test -e /run/secrets/sample; then echo present; fi") == "",
          "The runtime secret was also mounted in another service")


def _http_part(service, port, marker):
    command = ["python", "-c",
               "import http.server as h; "
               f"Handler=type('Handler',(h.BaseHTTPRequestHandler,),{{'do_GET':lambda self:"
               f"(self.send_response(200),self.end_headers(),self.wfile.write({marker.encode()!r}))}}); "
               f"h.HTTPServer(('',{port}),Handler).serve_forever()"]
    return f"  {service}:\n    image: {IMAGE}\n    command: {json.dumps(command)}\n"


def test_PRCQ_10(bench, git_http, tmp_path):
    """Route two paths on one hostname to the correct Compose services and ports."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + _http_part("web", 8080, "web-body") + _http_part("worker", 8081, "worker-body"),
    })
    proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    app = register(bench, repo, docker_compose_domains=[
        {"name": "web", "domain": f"http://{hostname}:8080/web"},
        {"name": "worker", "domain": f"http://{hostname}:8081/worker"},
    ])
    _deploy(bench, app)
    bench.step = "Request both paths through the local proxy"

    def routes_match():
        try:
            results = [httpx.get("http://127.0.0.1/" + path, headers={"Host": hostname}, timeout=2, trust_env=False)
                       for path in ("web", "worker")]
        except httpx.TransportError:
            return False
        return [(row.status_code, row.text) for row in results] == [(200, "web-body"), (200, "worker-body")]

    wait(routes_match, "both paths to reach their own service and port", 15)



def test_PRCQ_11(bench, git_http, tmp_path):
    """Load a Compose include relative to the configured base directory."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("    environment: {PRCQ_INCLUDE: root}\n"),
        f"stack/{COMPOSE}": "include: [./parts/worker.yaml]\nservices:\n" + web(),
        "stack/parts/worker.yaml": "services:\n" + web("    environment: {PRCQ_INCLUDE: nested}\n", service="worker"),
    })
    app = register(bench, repo, base_directory="/stack")
    _deploy(bench, app)
    worker = part(bench, app, "worker")
    bench.step = "Read the environment from the included Compose file"
    check(read_env(worker, "PRCQ_INCLUDE") == "nested", "The include did not load from the configured base directory")


def test_PRCQ_12(bench, git_http, tmp_path):
    """Apply the argument supplied by the custom Compose build command."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("    build: .\n", image=False),
        "Dockerfile": f"""FROM {IMAGE}
ARG PRCQ_CUSTOM=default
RUN printf '%s' "$PRCQ_CUSTOM" >/custom
""",
    })
    app = register(bench, repo, docker_compose_custom_build_command="docker compose build --build-arg PRCQ_CUSTOM=custom")
    _deploy(bench, app)
    container = part(bench, app)
    bench.step = "Read the image marker set by the custom build command"
    check(run_in(container, "cat", "/custom") == "custom", "The custom build argument did not reach the image")


def test_PRCQ_13(bench, git_http, tmp_path):
    """Start the profile selected by the custom Compose start command."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web() + web("    profiles: [extra-work]\n", service="extra"),
    })
    app = register(bench, repo, docker_compose_custom_start_command="docker compose --profile extra-work up -d")
    _deploy(bench, app)
    part(bench, app)
    part(bench, app, "extra")


def test_PRCQ_14(bench, git_http, tmp_path):
    """Keep a generated password when a new service replaces a renamed service."""
    config = "    environment:\n      PRCQ_PASSWORD: ${SERVICE_PASSWORD_PRCQSHARED}\n"
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web(config) + web(config, service="worker"),
    })
    app = register(bench, repo)
    _deploy(bench, app, timeout=38)
    previous = part(bench, app, "worker")
    password = read_env(previous, "PRCQ_PASSWORD")
    bench.step = "Check that the first two services have the same generated value"
    check(bool(password) and password == read_env(part(bench, app), "PRCQ_PASSWORD"),
          "The first deployment did not share one generated password")
    bench.step = "Rename the worker service in Git"
    repo.publish({COMPOSE: "services:\n" + web(config) + web(config, service="replacement")})
    _deploy(bench, app, timeout=38)
    replacement = part(bench, app, "replacement")
    bench.step = "Check the new service, its generated password and old container removal"
    check(read_env(replacement, "PRCQ_PASSWORD") == password, "The rename changed the shared generated password")
    check(read_env(part(bench, app), "PRCQ_PASSWORD") == password, "The rename changed the surviving service password")
    wait(lambda: inspect(previous["Id"]) is None, "removal of the old worker container", 10)


def _raw_network(bench, git_http, tmp_path, *, network=False, alias=False):
    worker_name = "worker-alias" if alias else "worker"
    web_network = "    networks: [inside]\n" if network else ""
    worker_network = ("    networks:\n      inside:\n        aliases: [worker-alias]\n" if alias else web_network)
    networks = "networks:\n  inside: {}\n" if network else ""
    config = f"""services:
  web:
    image: {IMAGE}
    command: [sleep, '3600']
{web_network}  worker:
    image: {IMAGE}
    command: [sleep, '3600']
{worker_network}{networks}"""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: config})
    lookup = ("python", "-c", "import socket,sys; print(socket.gethostbyname(sys.argv[1]))", worker_name)
    bench.step = "Check the same network and service names with Docker Compose directly"
    with _direct_compose(repo) as command:
        docker_checked("Direct Docker Compose did not start the raw fixture", *command, "up", "-d")
        worker_id = docker_checked("Direct Docker Compose did not list the worker", *command, "ps", "-q", "worker")
        worker = inspect(worker_id) if worker_id else None
        check(worker is not None, "Direct Docker Compose did not create a worker container")
        target = docker_checked("Direct Docker Compose could not resolve the worker",
                                *command, "exec", "-T", "web", *lookup)
        check(target in _network_addresses(worker), "Direct Docker Compose resolved an unexpected address")

    app = register(bench, repo, is_raw_compose_deployment_enabled=True)
    _deploy(bench, app, raw=True)
    web_part, worker = part(bench, app), part(bench, app, "worker")
    bench.step = "Resolve the worker from the other raw Compose service"
    target = run_in(web_part, *lookup)
    check(target in _network_addresses(worker), "The raw Compose worker resolved to an unexpected address")


def _network_addresses(container):
    return {network["IPAddress"] for network in container["NetworkSettings"]["Networks"].values()}


def test_PRCQ_15(bench, git_http, tmp_path):
    """Resolve a network alias declared in a raw Git Compose file."""
    _raw_network(bench, git_http, tmp_path, network=True, alias=True)


def test_PRCQ_16(bench, git_http, tmp_path):
    """Resolve a service on an explicit raw Git Compose network."""
    _raw_network(bench, git_http, tmp_path, network=True)


def test_PRCQ_17(bench, git_http, tmp_path):
    """Resolve a service on the default raw Git Compose network."""
    _raw_network(bench, git_http, tmp_path)


def _minimal_compose(service="web"):
    return f"services:\n  {service}:\n    image: {IMAGE}\n    command: [sleep, '3600']\n"


def test_PRCQ_18(bench, git_http, tmp_path):
    """Start one image-based service in a raw Git Compose application."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _minimal_compose()})
    _docker_reference(bench, repo, "true")
    app = register(bench, repo, is_raw_compose_deployment_enabled=True)
    _deploy(bench, app, raw=True)
    part(bench, app)


def test_PRCQ_19(bench, git_http, tmp_path):
    """Build and start one service in a raw Git Compose application."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n  web:\n    build: .\n    command: [sleep, '3600']\n",
        "Dockerfile": f"FROM {IMAGE}\nRUN echo raw-build > /marker.txt\n",
    })
    _docker_reference(bench, repo, 'test "$(cat /marker.txt)" = raw-build', build=True)
    app = register(bench, repo, is_raw_compose_deployment_enabled=True)
    _deploy(bench, app, raw=True)
    container = part(bench, app)
    bench.step = "Read the file from the raw Compose build"
    check(run_in(container, "cat", "/marker.txt") == "raw-build", "The raw Compose container did not use its built image")


def test_PRCQ_20(bench):
    """Start the equivalent Docker Compose Empty service without Git."""
    project = bench.project()
    server = host(bench)
    bench.step = "Create a service from the supplied Compose file without a repository"
    service = bench.api("POST", "services", 201, dict(
        project_uuid=project, environment_name="production", server_uuid=server,
        name=name(), docker_compose_raw=encoded(_minimal_compose()), instant_deploy=False))["uuid"]
    bench.step = "Start the service created from the supplied Compose file"
    bench.api("POST", f"services/{service}/start", 200, {})
    bench.step = "Wait for the image-based container outside the application deployment path"

    def started():
        return any(row["State"]["Running"] for row in _parts(service, "web"))

    wait(started, "the Docker Compose Empty container to run", 45)


def _written_compose_service(app):
    # Read only the shape of the runner's generated file, never the file contents.
    path = f"/var/www/html/storage/app/applications/{app}/docker-compose.yaml"
    script = r"""if ! test -f "$1"; then echo missing;
elif grep -Eq '^services: *\{\}$' "$1"; then echo empty;
elif grep -q '^  web:' "$1"; then echo web;
else echo other; fi"""
    return docker_checked("Could not inspect the generated Compose file on the runner",
                          "exec", "coolify", "sh", "-c", script, "sh", path)


def test_PRCQ_21(bench, git_http, tmp_path):
    """Compare the first raw Git Compose deployment with a forced redeployment."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _minimal_compose()})
    app = register(bench, repo, is_raw_compose_deployment_enabled=True)
    rows = []
    written = []
    for attempt in ("first", "second"):
        bench.step = f"Queue the {attempt} raw Compose deployment"
        deployments = bench.api("POST", "deploy", 200, {"uuid": app, "force": True})["deployments"]
        check(len(deployments) == 1 and deployments[0].get("deployment_uuid"),
              "The deploy API did not return a deployment")
        rows.append(_terminal(bench, deployments[0]["deployment_uuid"], timeout=38))
        written.append(_written_compose_service(app))
    bench.step = "Compare the results after both manual deployments"
    check(rows[0]["deployment_uuid"] != rows[1]["deployment_uuid"], "The redeploy reused the first deployment")
    if any(row["status"] != "finished" for row in rows):
        states = [row["status"] + _failure_hint(row, raw=True) for row in rows]
        states = [f"{state}, generated services {shape}" for state, shape in zip(states, written)]
        raise CheckFailed(f"First deployment: {states[0]}. Second deployment: {states[1]}.")
    part(bench, app)


def test_PRCQ_22(bench, git_http, tmp_path):
    """Start a new raw Git Compose application with instant deploy."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _minimal_compose()})
    app = register(bench, repo, is_raw_compose_deployment_enabled=True, instant_deploy=True)
    bench.step = "Find the deployment created by the instant deploy request"

    def deployment_id():
        reply = bench.api("GET", f"deployments/applications/{app}")
        rows = reply.get("deployments", []) if isinstance(reply, dict) else reply
        return rows[0]["deployment_uuid"] if rows else None

    deployment = wait(deployment_id, "the instant application deployment", 12)
    row = _terminal(bench, deployment, timeout=65)
    if row["status"] != "finished":
        raise CheckFailed(f"The instant deployment got {row['status']}{_failure_hint(row, raw=True)}")
    part(bench, app)



def _stack_marker(marker):
    return "services:\n" + web(f"    environment: {{PRCQ_REVISION: {marker}}}\n")


def _live_marker(bench, app, expected):
    container = part(bench, app)
    bench.step = "Check the Git revision marker in the live container"
    check(read_env(container, "PRCQ_REVISION") == expected, "The running service used a different Git revision or file")


def _git_head(repo):
    return git("-C", repo.checkout, "rev-parse", "HEAD")


def test_PRCQ_23(bench, git_http, tmp_path):
    """Use a new Compose file location on the deployment immediately after the edit."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: _stack_marker("default"),
        "alternate.yaml": _stack_marker("alternate"),
    })
    app = register(bench, repo)
    _deploy(bench, app, timeout=38)
    _live_marker(bench, app, "default")
    bench.step = "Save a different Compose location"
    bench.api("PATCH", f"applications/{app}", 200, {"docker_compose_location": "/alternate.yaml"})
    _deploy(bench, app, timeout=38)
    _live_marker(bench, app, "alternate")


def test_PRCQ_24(bench, git_http, tmp_path):
    """Use the Dockerfile location saved just before the first Git deployment."""
    repo = _publish(bench, git_http, tmp_path, {
        "Dockerfile": f"FROM {IMAGE}\nRUN echo default >/marker\nCMD [\"sleep\", \"3600\"]\n",
        "Alternate.Dockerfile": f"FROM {IMAGE}\nRUN echo alternate >/marker\nCMD [\"sleep\", \"3600\"]\n",
    })
    project = bench.project()
    server = host(bench)
    bench.step = "Create a Dockerfile application from the Git repository"
    app = bench.api("POST", "applications/public", 201, dict(
        name=name(), project_uuid=project, environment_name="production", server_uuid=server,
        git_repository=repo.url, git_branch="main", build_pack="dockerfile", ports_exposes="8080",
        autogenerate_domain=False, instant_deploy=False, is_git_shallow_clone_enabled=False,
        health_check_enabled=False))["uuid"]
    bench.step = "Save the alternate Dockerfile location just before deploying"
    bench.api("PATCH", f"applications/{app}", 200, {"dockerfile_location": "/Alternate.Dockerfile"})
    _deploy(bench, app)

    def running():
        active = containers(app)
        return inspect(active[0]) if len(active) == 1 else None

    container = wait(running, "the running Dockerfile application", 15)
    bench.step = "Read the file from the built image"
    check(run_in(container, "cat", "/marker") == "alternate", "The deployment built the original Dockerfile")


def test_PRCQ_25(bench, git_http, tmp_path):
    """Build a Compose service with a file from a pinned Git submodule."""
    bench.step = "Publish a local repository to use as the submodule"
    child = Repository(git_http, tmp_path / "submodule")
    child.publish({"marker.txt": "from-submodule\n"})
    bench.step = "Add the submodule and publish the parent Compose repository"
    repo = Repository(git_http, tmp_path / "checkout")
    git("-C", repo.checkout, "submodule", "add", child.url, "vendor/fixture")
    repo.publish({
        COMPOSE: "services:\n" + web("    build: .\n", image=False),
        "Dockerfile": f"FROM {IMAGE}\nCOPY vendor/fixture/marker.txt /marker\n",
    })
    app = register(bench, repo, is_git_submodules_enabled=True)
    _deploy(bench, app)
    container = part(bench, app)
    bench.step = "Read the file copied from the submodule at build time"
    check(run_in(container, "cat", "/marker") == "from-submodule", "The image did not include the Git submodule file")


def test_PRCQ_26(bench, git_http, tmp_path):
    """Keep a tracked LFS pointer when Git LFS downloads are disabled."""
    pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:" + "a" * 64 + "\nsize 12\n"
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("    build: .\n", image=False),
        ".gitattributes": "artifact.bin filter=lfs diff=lfs merge=lfs -text\n",
        "artifact.bin": pointer,
        "Dockerfile": f"FROM {IMAGE}\nCOPY artifact.bin /artifact.bin\n",
    })
    app = register(bench, repo, is_git_lfs_enabled=False)
    _deploy(bench, app)
    container = part(bench, app)
    bench.step = "Compare the file in the image with the committed LFS pointer"
    check(run_in(container, "cat", "/artifact.bin") == pointer.strip(),
          "The image did not contain the committed LFS pointer with downloads disabled")


def test_PRCQ_27(bench, git_http, tmp_path):
    """Deploy a Git commit through the API when it changes only an unwatched Compose env file."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("    env_file: [./revision.env]\n"),
        "revision.env": "PRCQ_REVISION=original\n",
    })
    app = register(bench, repo, is_auto_deploy_enabled=True, watch_paths=COMPOSE)
    _deploy(bench, app, timeout=38)
    _live_marker(bench, app, "original")
    bench.step = "Commit a change outside the automatic deployment watch path"
    repo.publish({"revision.env": "PRCQ_REVISION=manual\n"})
    _deploy(bench, app, timeout=38)
    _live_marker(bench, app, "manual")


def test_PRCQ_28(bench, git_http, tmp_path):
    """Deploy the pinned Git commit after the branch has moved forward."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _stack_marker("pinned")})
    first = _git_head(repo)
    repo.publish({COMPOSE: _stack_marker("tip")})
    app = register(bench, repo, git_commit_sha=first)
    _deploy(bench, app)
    _live_marker(bench, app, "pinned")


def test_PRCQ_29(bench, git_http, tmp_path):
    """Deploy the Compose file from a Git tag after the branch has moved."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _stack_marker("tagged")})
    git("-C", repo.checkout, "tag", "release-fixture")
    repo.publish({COMPOSE: _stack_marker("tip")})
    bench.step = "Check that the local Git server advertises the tag"
    check(git("ls-remote", repo.url, "refs/tags/release-fixture"), "The fixture Git server did not advertise the tag")
    app = register(bench, repo, git_branch="release-fixture")
    _deploy(bench, app)
    _live_marker(bench, app, "tagged")


def test_PRCQ_30(bench, git_http, tmp_path):
    """Deploy a Git branch whose name contains a slash."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _stack_marker("main")})
    git("-C", repo.checkout, "checkout", "-b", "fixture/alternate")
    (repo.checkout / COMPOSE).write_text(_stack_marker("branch"), encoding="utf-8")
    git("-C", repo.checkout, "commit", "-am", "Change the slash branch fixture")
    git("-C", repo.checkout, "update-server-info")
    bench.step = "Check that the local Git server advertises the slash branch"
    advertised = git("ls-remote", repo.url, "refs/heads/fixture/alternate")
    check(advertised.partition("\t")[0] == _git_head(repo), "The fixture server did not advertise the slash branch")
    app = register(bench, repo, git_branch="fixture/alternate")
    _deploy(bench, app)
    _live_marker(bench, app, "branch")


def test_PRCQ_31(bench, git_http, tmp_path):
    """Roll a Git Compose application back to its earlier deployed commit."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _stack_marker("first")})
    first = _git_head(repo)
    app = register(bench, repo)
    _deploy(bench, app, timeout=27)
    _live_marker(bench, app, "first")
    repo.publish({COMPOSE: _stack_marker("second")})
    _deploy(bench, app, timeout=27)
    _live_marker(bench, app, "second")
    bench.step = "Request rollback to the first successful Git commit"
    row = bench.api("POST", f"applications/{app}/rollback", 200, {"commit": first})
    check(row.get("deployment_uuid"), "The rollback did not return a deployment")
    result = _terminal(bench, row["deployment_uuid"], timeout=27)
    check(result["status"] == "finished", f"The rollback ended as {result['status']}")
    _live_marker(bench, app, "first")


def test_PRCQ_32(bench, git_http, tmp_path):
    """Keep two applications on one Git repository independent when each uses a different Compose file."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: _stack_marker("one"),
        "other.yaml": _stack_marker("two"),
    })
    first = register(bench, repo)
    second = register(bench, repo, docker_compose_location="/other.yaml")
    _deploy(bench, first, timeout=38)
    before = part(bench, first)
    _deploy(bench, second, timeout=38)
    _live_marker(bench, second, "two")
    current = part(bench, first)
    bench.step = "Check that deploying the second application left the first container intact"
    check(current["Id"] == before["Id"] and read_env(current, "PRCQ_REVISION") == "one",
          "The second application replaced the first application container")



def _import_result(bench, route, activity):
    def ended():
        state = bench.api("GET", f"{route}/imports/{activity}")["status"]
        return state if state not in ("queued", "pending", "running", "in_progress") else None

    return wait(ended, "the terminal import result", 32)


def test_PRCQ_33(bench):
    """Serialize two imports into the same PostgreSQL database or refuse the overlap."""
    route, container = _db(bench, "postgresql", POSTGRES)
    _query(container, "postgresql", "CREATE TABLE race_probe (marker text); INSERT INTO race_probe VALUES ('initial');")
    first = _file("SELECT pg_sleep(7); UPDATE race_probe SET marker = 'first';\n")
    second = _file("UPDATE race_probe SET marker = 'second';\n")
    bench.step = "Queue the delayed import and immediately request the later import"
    earlier = bench.api("POST", route + "/imports", 202, {"source": "server", "path": first})["id"]
    later = bench.http.post(route + "/imports", json={"source": "server", "path": second})
    if later.status_code != 202:
        message = later.text.lower()
        check(later.status_code in (400, 409, 422, 429) and
              any(word in message for word in ("already", "in progress", "another", "busy", "running")),
              f"The overlapping import returned unexpected HTTP {later.status_code}")
        check(_import_result(bench, route, earlier) == "finished", "The first import did not finish")
        later_id = bench.api("POST", route + "/imports", 202, {"source": "server", "path": second})["id"]
    else:
        later_id = later.json()["id"]
        check(_import_result(bench, route, earlier) == "finished", "The first accepted import did not finish")
    check(_import_result(bench, route, later_id) == "finished", "The later import did not finish")
    bench.step = "Read the database after both imports finish"
    check(_query(container, "postgresql", "SELECT marker FROM race_probe") == "second",
          "The older import overwrote the result of the later import")


def _live_application(bench, app):
    bench.step = "Find the running application container"

    def running():
        active = containers(app)
        return inspect(active[0]) if len(active) == 1 else None

    return wait(running, "one running application container", 14)


def test_PRCQ_34(bench):
    """Mount the copied data when deploying a clone immediately after the create response."""
    route, _ = _mv_create_app(bench)
    app = route.split("/")[1]
    _storage(bench, route, "/probe")
    _deploy(bench, app, timeout=32)
    source = _live_application(bench, app)
    _mv_put_file(source, "source-data")
    destination = bench.api("GET", f"servers/{bench.server}/destinations")[0]["uuid"]
    title = name()
    bench.step = "Clone the application with its volume and deploy the clone immediately"
    clone = bench.api("POST", route + "/clone", 201, {
        "destination_uuid": destination, "clone_volumes": True, "name": title})["uuid"]
    _deploy(bench, clone, timeout=38)
    target = _live_application(bench, clone)
    bench.step = "Read the copied volume in the first running clone"
    check(_mv_get_file(target) == "source-data", "The clone started without the copied volume data")
    check(bench.api("GET", f"applications/{clone}")["name"] == title, "The volume copy changed the clone name")


def test_PRCQ_35(bench):
    """Keep the last of two file storage edits in the record and the first running container."""
    route, _ = _mv_create_app(bench)
    app = route.split("/")[1]
    target = "/bench/race.txt"
    storage = _mount(bench, app, target, content="created")
    _update(bench, app, storage, content="older")
    _update(bench, app, storage, content="newest")
    _deploy(bench, app)
    container = _live_application(bench, app)
    bench.step = "Read the saved file content and compare it with its mount"

    def matches():
        row = next((entry for entry in bench.api("GET", route + "/storages")["file_storages"]
                    if entry["uuid"] == storage), {})
        return row.get("content") == "newest" and _matches(container, target, "newest")

    wait(matches, "the latest saved content to reach the running container", 12)


_GATED_GIT = """
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import time

gate = Path("/gate")
delay = float((gate / "delay").read_text())
class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?", 1)[0].endswith("/info/refs"):
            try:
                (gate / "entered").touch(exist_ok=False)
            except FileExistsError:
                pass
            else:
                end = time.monotonic() + delay
                while time.monotonic() < end and not (gate / "release").exists():
                    time.sleep(0.05)
        return super().do_GET()

ThreadingHTTPServer(("", 8080), lambda *args: Handler(*args, directory="/repos")).serve_forever()
"""


@contextmanager
def _hold_first_git_request(bench, repo, git_http, tmp_path, *, delay=28):
    directory, origin = git_http
    gate = tmp_path / "git-gate"
    gate.mkdir()
    (gate / "delay").write_text(str(delay), encoding="utf-8")
    server = name()
    gateway = origin.split("://", 1)[1].rsplit(":", 1)[0]
    bench.step = "Start the fixture that can pause the first Git read"
    docker_checked("Could not start the controlled Git server", "run", "-d", "--rm", "--name", server,
                   "-p", f"{gateway}::8080", "-v", f"{directory}:/repos:ro", "-v", f"{gate}:/gate",
                   IMAGE, "python", "-c", _GATED_GIT)
    original = repo.url
    try:
        port = docker_checked("Could not read the controlled Git port", "port", server, "8080/tcp")
        port = port.partition("\n")[0].rpartition(":")[2]
        check(port.isdecimal(), "The controlled Git server has no port")
        address = f"http://{gateway}:{port}"

        def ready():
            try:
                return httpx.get(address + "/", timeout=2, trust_env=False).status_code == 200
            except httpx.TransportError:
                return False

        wait(ready, "the controlled Git server to answer", 10)
        repo.url = address + "/" + original.rsplit("/", 1)[1]
        yield gate
    finally:
        (gate / "release").touch()
        repo.url = original
        with suppress(CheckFailed):
            docker_checked("Could not remove the controlled Git fixture", "rm", "-f", server)


def _loader_wait(bench, gate):
    bench.step = "Observe the queued Compose loader before it reads the old branch"
    try:
        wait(lambda: (gate / "entered").exists(), "the background Git read", 13)
    except CheckFailed:
        # Some profiles finish setup without an asynchronous load on this create path.
        if not bench.php:
            raise


def _old_compose_returned(bench, app, marker):
    bench.step = "Check whether the completed loader saved the obsolete Compose content"
    def loaded():
        raw = bench.api("GET", f"applications/{app}").get("docker_compose_raw")
        return raw if isinstance(raw, str) and raw else None

    try:
        raw = wait(loaded, "a saved Compose file after releasing the loader", 10)
    except CheckFailed:
        return False
    return marker in raw


def test_PRCQ_36(bench, git_http, tmp_path):
    """Keep the new Git branch when an earlier Compose loader finishes."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _stack_marker("old-branch")})
    git("-C", repo.checkout, "checkout", "-b", "replacement")
    (repo.checkout / COMPOSE).write_text(_stack_marker("new-branch"), encoding="utf-8")
    git("-C", repo.checkout, "commit", "-am", "Change replacement branch")
    git("-C", repo.checkout, "update-server-info")
    with _hold_first_git_request(bench, repo, git_http, tmp_path) as gate:
        app = register(bench, repo)
        _loader_wait(bench, gate)
        bench.step = "Save a different branch while the loader still has the old branch"
        bench.api("PATCH", f"applications/{app}", 200, {"git_branch": "replacement"})
        (gate / "release").touch()
        stale = _old_compose_returned(bench, app, "old-branch")
        row = bench.api("GET", f"applications/{app}")
        check(row["git_branch"] == "replacement", "The loader restored the earlier Git branch")
        _deploy(bench, app, timeout=42)
        _live_marker(bench, app, "new-branch")
        check(not stale, "The saved Compose content came from the previous branch after the update")


def test_PRCQ_37(bench, git_http, tmp_path):
    """Keep Compose content cleared after switching build pack while the old loader runs."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: _stack_marker("retired-compose"),
        "Dockerfile": f"FROM {IMAGE}\nRUN echo dockerfile >/marker\nCMD [\"sleep\", \"3600\"]\n",
    })
    with _hold_first_git_request(bench, repo, git_http, tmp_path) as gate:
        app = register(bench, repo)
        _loader_wait(bench, gate)
        bench.step = "Switch to Dockerfile while the old Compose loader is paused"
        bench.api("PATCH", f"applications/{app}", 200, {
            "build_pack": "dockerfile", "ports_exposes": "8080", "health_check_enabled": False})
        (gate / "release").touch()
        stale = _old_compose_returned(bench, app, "retired-compose")
        row = bench.api("GET", f"applications/{app}")
        check(row["build_pack"] == "dockerfile", "The loader restored the earlier build pack")
        _deploy(bench, app, timeout=42)
        container = _live_application(bench, app)
        check(run_in(container, "cat", "/marker") == "dockerfile", "The new build pack did not supply the container")
        check(not stale, "The background loader restored Compose content after the build pack changed")


def _delayed_stack(marker, extra=""):
    return "services:\n" + web(f"""    build: .
    environment:
      PRCQ_REVISION: {marker}
{extra}""", image=False)


def _delay_dockerfile(delay=12):
    return (f'FROM {IMAGE}\nRUN echo PRCQ_BUILD_GATE {name()} && sleep {delay}\n'
            'CMD ["sleep", "3600"]\n')


def _wait_for_build(bench, deployment):
    bench.step = "Observe the delayed build before sending the competing request"

    def reached():
        row = bench.api("GET", f"deployments/{deployment}")
        check(row["status"] in ("queued", "pending", "in_progress"),
              "The deployment ended before the build gate was observed")
        logs = json.dumps(row.get("logs") or "")
        return "Pulling & building required images." in logs or "PRCQ_BUILD_GATE" in logs

    wait(reached, "the running fixture build", 35)


def _check_finished(bench, deployment):
    row = _terminal(bench, deployment, 30)
    check(row["status"] == "finished", f"The deployment did not finish{_failure_hint(row)}")


def test_PRCQ_38(bench, git_http, tmp_path):
    """Keep retired raw Compose content cleared after an older deployment finishes."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: _delayed_stack("retired-raw"),
        "Dockerfile": _delay_dockerfile(),
    })
    app = register(bench, repo, is_raw_compose_deployment_enabled=True, instant_deploy=True)
    route = f"applications/{app}"

    def first():
        return next((row["deployment_uuid"] for row in _history(bench, route)), None)

    deployment = wait(first, "the first raw deployment", 10)
    _wait_for_build(bench, deployment)
    bench.step = "Switch to Dockerfile while the old raw Compose build runs"
    bench.api("PATCH", route, 200, {
        "build_pack": "dockerfile", "ports_exposes": "8080", "health_check_enabled": False})
    check(not bench.api("GET", route).get("docker_compose_raw"),
          "The build-pack update did not clear the old raw Compose file")
    _check_finished(bench, deployment)
    saved = bench.api("GET", route)
    check(saved["build_pack"] == "dockerfile", "The old deployment restored the previous build pack")
    restored = "retired-raw" in (saved.get("docker_compose_raw") or "")
    _deploy(bench, app, timeout=40)
    check(not _parts(app, "web"), "The next deployment still ran the old Compose web service")
    _live_application(bench, app)
    check(not restored, "The old deployment restored the retired raw Compose file")


def test_PRCQ_39(bench, git_http, tmp_path):
    """Keep an application move made during a build and deploy it in the new project."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: _delayed_stack("moved-app", "      PRCQ_PROJECT: '${COOLIFY_PROJECT_NAME}'\n"),
        "Dockerfile": _delay_dockerfile(),
    })
    app = register(bench, repo)
    route = f"applications/{app}"
    project = bench.project()
    project_name = bench.api("GET", f"projects/{project}")["name"]
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    deployment = queue(bench, app)
    _wait_for_build(bench, deployment)
    bench.step = "Move the application while the earlier deployment builds"
    moved = bench.api("POST", route + "/move", 200, {"environment_uuid": environment})
    check(moved.get("environment_uuid") == environment, "The move did not return the destination environment")
    _check_finished(bench, deployment)
    target = bench.api("GET", f"projects/{project}/{environment}")
    check(any(row["uuid"] == app for row in target.get("applications", [])),
          "The application was absent from the destination after the earlier deployment finished")
    _deploy(bench, app, timeout=40)
    check(read_env(part(bench, app), "PRCQ_PROJECT") == project_name,
          "The next deployment did not use the destination project")


def test_PRCQ_40(bench, git_http, tmp_path):
    """Keep a repository change made while a build from the old repository runs."""
    original = _publish(bench, git_http, tmp_path, {
        COMPOSE: _delayed_stack("old-source"),
        "Dockerfile": _delay_dockerfile(),
    })
    updated = Repository(git_http, tmp_path / "replacement")
    updated.publish({COMPOSE: _stack_marker("new-source")})
    app = register(bench, original)
    route = f"applications/{app}"
    deployment = queue(bench, app)
    _wait_for_build(bench, deployment)
    bench.step = "Select the new repository while the old repository build runs"
    bench.api("PATCH", route, 200, {"git_repository": updated.url})
    _check_finished(bench, deployment)
    check(bench.api("GET", route)["git_repository"] == updated.url,
          "The old deployment overwrote the newly selected repository")
    _deploy(bench, app, timeout=40)
    _live_marker(bench, app, "new-source")


def test_PRCQ_41(bench):
    """Apply a service edit and deploy request sent immediately after its first start."""
    initial = _stack_marker("earlier").replace("    environment:", """    depends_on:
      init-job:
        condition: service_completed_successfully
    environment:""", 1) + f"""  init-job:
    image: {IMAGE}
    command: ["sleep", "8"]
    restart: "no"
"""
    route, _ = service(bench, initial)
    app = route.split("/")[1]
    bench.step = "Start a service and immediately save and deploy the updated Compose file"
    bench.api("POST", route + "/start", 200, {})
    bench.api("PATCH", route, 200, {
        "docker_compose_raw": encoded(_stack_marker("newest") + web(service="addition")),
        "instant_deploy": True,
    })
    saved = bench.api("GET", route)
    check(any(row["name"] == "addition" for row in saved["applications"]),
          "The accepted service edit did not save its additional part")
    bench.step = "Compare the running service with the saved Compose file"

    def updated():
        return (any(read_env(row, "PRCQ_REVISION") == "newest" for row in _parts(app, "web"))
                and bool(_parts(app, "addition")))

    wait(updated, "the updated service and the added part to run", 38)


def test_PRCQ_42(bench, git_http, tmp_path):
    """Keep the first application stopped when the API accepts a stop during its build."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: _delayed_stack("first-build"),
        "Dockerfile": _delay_dockerfile(),
    })
    app = register(bench, repo)
    deployment = queue(bench, app)
    _wait_for_build(bench, deployment)
    route = f"applications/{app}"
    bench.step = "Stop the application during its first build"
    bench.api("POST", route + "/stop", 200, {})
    row = _terminal(bench, deployment, 35)
    check(row["status"] in ("finished", "cancelled", "canceled"),
          f"The stopped deployment ended unexpectedly{_failure_hint(row)}")
    bench.step = "Check that the accepted stop leaves no running application"

    def stopped():
        status = bench.api("GET", route)["status"]
        return not status.startswith("running") and not _parts(app, "web")

    wait(stopped, "the application to remain stopped after the deployment ends", 12)


def _write_dockerfile(bench, route):
    bench.api("PATCH", route, 200, {
        "build_pack": "dockerfile", "ports_exposes": "8080", "health_check_enabled": False})


def _dockerfile_runner(marker):
    return (f"FROM {IMAGE}\nRUN echo {marker} > /build-pack-marker\n"
            'CMD ["sleep", "3600"]\n')


def test_PRCQ_44(bench, git_http, tmp_path):
    """Keep Dockerfile domains and managed files usable after a five-second Compose read."""
    target = "/prcq-managed.txt"
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web(f"    volumes: [./retired-bind.txt:{target}:ro]\n"),
        "Dockerfile": _dockerfile_runner("dockerfile-after-loader"),
    })
    with _hold_first_git_request(bench, repo, git_http, tmp_path, delay=5) as gate:
        app = register(bench, repo)
        route = f"applications/{app}"
        _loader_wait(bench, gate)
        _write_dockerfile(bench, route)
        stale = _old_compose_returned(bench, app, "retired-bind.txt")
        domain = f"https://{name()}.invalid"
        bench.api("PATCH", route, 200, {"domains": domain})
        storage = _mount(bench, app, target, content="dockerfile-storage")
        _deploy(bench, app, timeout=38)
        container = _live_application(bench, app)
        bench.step = "Compare Dockerfile output, saved domain and managed file after the loader"
        saved = bench.api("GET", route)
        files = bench.api("GET", route + "/storages")["file_storages"]
        row = next((entry for entry in files if entry["uuid"] == storage), {})
        marker = run_in(container, "cat", "/build-pack-marker")
        mount = next((entry for entry in container["Mounts"] if entry["Destination"] == target), {})
        has_file = bool(mount) and _matches(container, target, "dockerfile-storage")
        check(marker == "dockerfile-after-loader" and saved["build_pack"] == "dockerfile",
              f"The deployment did not use Dockerfile. Retired Compose returned: {stale}")
        check(saved.get("fqdn") == domain,
              f"The configured Dockerfile domain was lost. Retired Compose returned: {stale}")
        check(row.get("content") == "dockerfile-storage" and has_file and mount.get("RW"),
              f"The managed file lost its contents or write access. Retired Compose returned: {stale}")
        check(not stale, "The application API returned retired Compose YAML. Dockerfile, domain and storage checks passed")


def test_PRCQ_45(bench, git_http, tmp_path):
    """Deploy Dockerfile after a retired raw Compose build writes its old YAML back."""
    old = "services:\n" + web("    build: .\n", service="retired-web", image=False)
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: old,
        "Dockerfile": _delay_dockerfile(5),
        "Dockerfile.next": _dockerfile_runner("dockerfile-after-raw"),
    })
    app = register(bench, repo, is_raw_compose_deployment_enabled=True, instant_deploy=True)
    route = f"applications/{app}"

    def first():
        return next((row["deployment_uuid"] for row in _history(bench, route)), None)

    deployment = wait(first, "the initial raw deployment", 10)
    _wait_for_build(bench, deployment)
    bench.step = "Save Dockerfile settings during the old five-second build"
    bench.api("PATCH", route, 200, {
        "build_pack": "dockerfile", "dockerfile_location": "/Dockerfile.next",
        "ports_exposes": "8080", "health_check_enabled": False})
    _check_finished(bench, deployment)
    before = bench.api("GET", route)
    stale = "retired-web" in (before.get("docker_compose_raw") or "")
    check(_parts(app, "retired-web"), "The first deployment did not start the fixture's old service")
    bench.step = "Deploy again without any settings change"
    _deploy(bench, app, timeout=38)
    check(not _parts(app, "retired-web"),
          f"The next deployment left the retired service running. Retired Compose returned: {stale}")
    marker = run_in(_live_application(bench, app), "cat", "/build-pack-marker")
    check(marker == "dockerfile-after-raw",
          f"The next deployment did not run the newly selected Dockerfile. Retired Compose returned: {stale}")
    check(not stale, "The application API returned retired Compose YAML. The next deployment ran only Dockerfile")
