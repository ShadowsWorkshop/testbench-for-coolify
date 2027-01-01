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
