"""Check the next Git deployment after a build setting changes."""
from contextlib import suppress
import json

from ..bench import CheckFailed, check, name
from ..deployment import queue
from .test_builds import health, response, variable
from .test_compose_git import (
    COMPOSE, IMAGE, _git_head, _live_application, _live_marker, _publish,
    _stack_marker, docker_checked, git_http, part, register, run_in, web,
)
from .test_page_git_layouts import _outcome, _skipped_build


_SERVER = 'EXPOSE 8080\nCMD ["python", "-m", "http.server", "8080"]\n'


def _dockerfile_app(bench, repo, **settings):
    return register(bench, repo, build_pack="dockerfile", ports_exposes="8080",
                    health_check_enabled=False, **settings)


def _release(bench, app, label, timeout=120):
    deployment = queue(bench, app)
    return _outcome(bench, deployment, label, timeout)


def _read_artifact(bench, app, row, expected, *, compose=False):
    container = part(bench, app) if compose else _live_application(bench, app)
    bench.step = "Read the build result from the running container"
    actual = run_in(container, "cat", "/artifact")
    check(actual == expected, f"Running image did not contain the expected build result. Build skipped: {_skipped_build(row)}")


def test_PRCQ_61(bench, git_http, tmp_path, capsys):
    """Rebuild a Nixpacks image when only the start command changes."""
    repo = _publish(bench, git_http, tmp_path, {
        "package.json": json.dumps({"name": "prcq-start", "version": "1.0.0",
                                    "scripts": {"start": "node server.cjs first"}}),
        "server.cjs": """require('node:http').createServer((req, res) => {
  res.end(process.argv[2]);
}).listen(8080, '0.0.0.0');
""",
    })
    commit = _git_head(repo)
    app = register(bench, repo, build_pack="nixpacks", ports_exposes="8080",
                   start_command="node server.cjs first", **health(8080))
    first = _release(bench, app, "Deploy the original start command", 240)
    response(bench, _live_application(bench, app), 8080, "/", "first")
    bench.api("PATCH", f"applications/{app}", 200, {"start_command": "node server.cjs second"})
    next_row = _release(bench, app, "Deploy after changing only the start command", 150)
    with capsys.disabled():
        print(f"PRCQ-61 changed start command: build skipped {_skipped_build(next_row)}", flush=True)
    check(first.get("commit") == next_row.get("commit") == commit, "The start command case changed Git revision")
    response(bench, _live_application(bench, app), 8080, "/", "second")


def test_PRCQ_62(bench, git_http, tmp_path):
    """Change the build artifact when SOURCE_COMMIT is enabled at the same commit."""
    repo = _publish(bench, git_http, tmp_path, {
        "Dockerfile": (f"FROM {IMAGE}\nARG SOURCE_COMMIT\n"
                       'RUN printf "%s" "${SOURCE_COMMIT:-omitted}" >/artifact\n' + _SERVER),
    })
    app = _dockerfile_app(bench, repo, include_source_commit_in_build=False, use_build_secrets=False)
    row = _release(bench, app, "Build without SOURCE_COMMIT")
    _read_artifact(bench, app, row, "omitted")
    bench.api("PATCH", f"applications/{app}", 200, {"include_source_commit_in_build": True})
    row = _release(bench, app, "Build with SOURCE_COMMIT enabled")
    _read_artifact(bench, app, row, _git_head(repo))


def test_PRCQ_63(bench, git_http, tmp_path):
    """Use an undeclared argument after enabling Dockerfile argument injection."""
    repo = _publish(bench, git_http, tmp_path, {
        "Dockerfile": (f"FROM {IMAGE}\n"
                       'RUN printf "%s" "${PRCQ_INJECTED:-omitted}" >/artifact\n' + _SERVER),
    })
    app = _dockerfile_app(bench, repo, inject_build_args_to_dockerfile=False, use_build_secrets=False)
    route = f"applications/{app}"
    variable(bench, route, "PRCQ_INJECTED", "injected")
    row = _release(bench, app, "Build with argument injection off")
    _read_artifact(bench, app, row, "omitted")
    bench.api("PATCH", route, 200, {"inject_build_args_to_dockerfile": True})
    row = _release(bench, app, "Build with argument injection on")
    _read_artifact(bench, app, row, "injected")


def test_PRCQ_64(bench, git_http, tmp_path):
    """Rebuild a Git Compose image when a build argument changes at the same commit."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("""    build:
      context: .
      args:
        - PRCQ_BUILD_VALUE
""", image=False),
        "Dockerfile": (f"FROM {IMAGE}\nARG PRCQ_BUILD_VALUE\n"
                       'RUN printf "%s" "${PRCQ_BUILD_VALUE:-omitted}" >/artifact\n'),
    })
    app = register(bench, repo, use_build_secrets=False)
    route = f"applications/{app}"
    variable(bench, route, "PRCQ_BUILD_VALUE", "first")
    row = _release(bench, app, "Build Compose with the original argument")
    _read_artifact(bench, app, row, "first", compose=True)
    bench.api("PATCH", route + "/envs", 201, {
        "key": "PRCQ_BUILD_VALUE", "value": "second", "is_buildtime": True, "is_runtime": False})
    row = _release(bench, app, "Build Compose after changing its argument")
    _read_artifact(bench, app, row, "second", compose=True)


def test_PRCQ_65(bench, git_http, tmp_path):
    """Deploy the current branch tip normally after a one-time rollback to an older commit."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _stack_marker("first")})
    old = _git_head(repo)
    app = register(bench, repo)
    route = f"applications/{app}"
    _release(bench, app, "Deploy the first commit", 90)
    repo.publish({COMPOSE: _stack_marker("second")})
    tip = _git_head(repo)
    _release(bench, app, "Deploy the current branch tip", 90)
    _live_marker(bench, app, "second")
    rollback = bench.api("POST", route + "/rollback", 200, {"commit": old})["deployment_uuid"]
    _outcome(bench, rollback, "Deploy the older commit through rollback", 25)
    _live_marker(bench, app, "first")
    row = _release(bench, app, "Deploy normally after rollback", 90)
    check(row.get("commit") == tip, "A normal deployment kept the rollback commit")
    _live_marker(bench, app, "second")


def test_PRCQ_66(bench, git_http, tmp_path):
    """Rebuild the image when the selected stage changes in the same Dockerfile."""
    repo = _publish(bench, git_http, tmp_path, {
        "Dockerfile": (
            f"FROM {IMAGE} AS first\nRUN echo first >/artifact\n" + _SERVER
            + f"FROM {IMAGE} AS second\nRUN echo second >/artifact\n" + _SERVER),
    })
    control = name()
    bench.step = "Build and run the second stage directly with Docker"
    try:
        docker_checked("Direct Docker could not build the second stage", "build", "--target", "second",
                       "-t", control, repo.checkout)
        check(docker_checked("Direct Docker could not read the second stage", "run", "--rm", control,
                             "cat", "/artifact") == "second", "The second stage fixture returned different content")
    finally:
        with suppress(CheckFailed):
            docker_checked("Could not remove the Docker control image", "image", "rm", control)
    app = _dockerfile_app(bench, repo, dockerfile_target_build="first")
    row = _release(bench, app, "Build the first Dockerfile stage")
    _read_artifact(bench, app, row, "first")
    bench.api("PATCH", f"applications/{app}", 200, {"dockerfile_target_build": "second"})
    row = _release(bench, app, "Build the second Dockerfile stage")
    _read_artifact(bench, app, row, "second")
