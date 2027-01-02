"""Verify that the next Git Compose deployment uses the new file and keeps existing data."""
import json

from ..bench import CheckFailed, check, name, wait
from .test_compose_git import (
    COMPOSE, _deploy, _docker_reference, _failure_hint, _parts, _publish, _terminal,
    docker_checked, git_http, read_env, register, run_in, web,
)
from .test_previews import _history


def _named_volume(key, volume):
    return ("services:\n" + web(f"    volumes: [{key}:/data]\n")
            + f"volumes:\n  {key}:\n    name: {volume}\n")


def _declared_name(repo, key):
    output = docker_checked("Direct Docker Compose could not resolve the volume fixture",
                            "compose", "--project-directory", str(repo.checkout),
                            "-f", str(repo.checkout / COMPOSE), "config", "--format", "json")
    return json.loads(output)["volumes"][key]["name"]


def _mounted_volume(container):
    return next((mount.get("Name") for mount in container["Mounts"]
                 if mount["Destination"] == "/data" and mount["Type"] == "volume"), None)


def _web_container(app):
    def running():
        rows = _parts(app, "web")
        return rows[0] if len(rows) == 1 else None

    return wait(running, "one running web container", 8)


def test_PRCQ_77(bench, git_http, tmp_path):
    """Keep written data when the Compose volume key changes but its Docker name stays fixed."""
    volume = name()
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _named_volume("original", volume)})
    bench.step = "Check the explicit volume name with Docker Compose"
    check(_declared_name(repo, "original") == volume, "Docker Compose used a different first volume name")
    app = register(bench, repo)
    _deploy(bench, app, timeout=34)
    container = _web_container(app)
    original = _mounted_volume(container)
    check(original, "The first application has no named mount at the fixture path")
    run_in(container, "sh", "-ec", "printf 'persisted' >/data/probe")
    check(run_in(container, "cat", "/data/probe") == "persisted", "The first volume did not store the fixture")
    repo.publish({COMPOSE: _named_volume("replacement", volume)})
    check(_declared_name(repo, "replacement") == volume, "Docker Compose did not preserve the explicit volume name")
    _deploy(bench, app, timeout=34)
    container = _web_container(app)
    bench.step = "Read the mount and stored data after the key change"
    same = _mounted_volume(container) == original
    data = run_in(container, "sh", "-c", "if test -f /data/probe; then cat /data/probe; fi")
    check(same and data == "persisted",
          f"Same Docker volume after renaming its key: {same}. Fixture data still mounted: {data == 'persisted'}")


def test_PRCQ_78(bench, git_http, tmp_path):
    """Use the included project's interpolation file after splitting the Compose project."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("    environment: {PRCQ_INCLUDE_VALUE: first}\n"),
    })
    app = register(bench, repo)
    _deploy(bench, app, timeout=34)
    check(read_env(_web_container(app), "PRCQ_INCLUDE_VALUE") == "first", "The first Compose file did not run")
    repo.publish({
        COMPOSE: "include:\n  - path: ./parts/website.yaml\n    env_file: ./parts/defaults.env\n",
        "parts/website.yaml": "services:\n" + web(
            "    environment:\n      PRCQ_INCLUDE_VALUE: ${PRCQ_INCLUDE_CHOICE:-fallback}\n"),
        "parts/defaults.env": "PRCQ_INCLUDE_CHOICE=second\n",
    })
    _docker_reference(bench, repo, 'test "$PRCQ_INCLUDE_VALUE" = second')
    _deploy(bench, app, timeout=34)
    bench.step = "Read the environment from the included Compose project"
    value = read_env(_web_container(app), "PRCQ_INCLUDE_VALUE")
    observed = value if value in ("first", "second", "fallback") else "missing or unexpected"
    check(value == "second", f"Expected the included project's value. Observed: {observed}")


def _optional_environment(phase, required):
    return ("services:\n" + web(
        f"    environment: {{PRCQ_DEPLOYMENT_PHASE: {phase}}}\n"
        f"    env_file:\n      - path: ./tracked.env\n        required: {required}\n"))


def test_PRCQ_79(bench, git_http, tmp_path):
    """Stop using a deleted optional env file when a raw Git Compose application redeploys."""
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: _optional_environment("first", "true"),
        "tracked.env": "PRCQ_TRACKED_INPUT=original\n",
    })
    app = register(bench, repo, instant_deploy=True, is_raw_compose_deployment_enabled=True,
                   is_preserve_repository_enabled=True)

    def first_deployment():
        return next((row["deployment_uuid"] for row in _history(bench, f"applications/{app}")), None)

    deployment = wait(first_deployment, "the initial deployment record", 8)
    row = _terminal(bench, deployment, timeout=33)
    if row["status"] != "finished":
        raise CheckFailed(f"Initial raw deployment ended as {row['status']}{_failure_hint(row, raw=True)}")
    container = _web_container(app)
    check(read_env(container, "PRCQ_TRACKED_INPUT") == "original", "The first deployment did not load the tracked env file")
    (repo.checkout / "tracked.env").unlink()
    repo.publish({COMPOSE: _optional_environment("second", "false")})
    _docker_reference(bench, repo, 'test "$PRCQ_DEPLOYMENT_PHASE" = second && ! printenv PRCQ_TRACKED_INPUT >/dev/null')
    _deploy(bench, app, timeout=33, raw=True)
    container = _web_container(app)
    bench.step = "Check the revised file and the deleted input in the running container"
    check(read_env(container, "PRCQ_DEPLOYMENT_PHASE") == "second", "The second Compose revision did not run")
    check(read_env(container, "PRCQ_TRACKED_INPUT") is None, "The new container still reads the deleted env file")
