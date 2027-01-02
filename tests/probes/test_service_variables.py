"""Compare generated Compose domain values in running containers."""

from time import monotonic
from urllib.parse import urlsplit

from ..bench import CheckFailed, check, name, wait
from ..deployment import encoded, queue
from ..running import host, inspect
from .test_compose_apps import COMPOSE, Repository, docker_checked, git_http, read_env, register, web  # noqa: F401


def _start_service(bench, compose):
    server = host(bench)
    project = bench.project()
    bench.step = "Create and start the service from the same Compose file"
    uid = bench.api("POST", "services", 201, {
        "project_uuid": project, "environment_name": "production", "server_uuid": server,
        "name": name(), "docker_compose_raw": encoded(compose),
    })["uuid"]
    bench.api("POST", f"services/{uid}/start", 200, {})
    return uid


def _runtime(bench, app, deployment, service, deadline):
    bench.step = "Wait for both Compose containers to run"
    deployment_finished = False

    def probe():
        nonlocal deployment_finished
        if not deployment_finished:
            state = bench.api("GET", f"deployments/{deployment}")["status"]
            if state in {"queued", "in_progress"}:
                return None
            check(state == "finished", "Actual: the Git Compose deployment ended without success")
            deployment_finished = True
        git_ids = docker_checked("Actual: could not list the Git Compose container", "ps", "-q",
                                 "--filter", f"name={app}",
                                 "--filter", "label=com.docker.compose.service=web").splitlines()
        if len(git_ids) != 1:
            return None
        git_part = inspect(git_ids[0])
        service_part = inspect(f"web-{service}")
        if all(part and part["State"]["Running"] for part in (git_part, service_part)):
            return git_part, service_part
        return None

    try:
        return wait(probe, "both running Compose containers", max(1, int(deadline - monotonic())))
    except CheckFailed as error:
        message = str(error)
        raise CheckFailed(message if message.startswith("Actual:") else f"Actual: {message}") from None


def _public_host(container, kind):
    try:
        url = urlsplit(read_env(container, "PUBLIC_URL") or "")
        valid = url.scheme in {"http", "https"} and bool(url.hostname) and url.path == "/console"
    except ValueError:
        valid = False
    check(valid, f"Actual: the {kind} container did not receive a generated URL with the console path")
    return url.hostname


def test_PRPH_18(bench, git_http, tmp_path):
    """Keep the URL path out of a paired SERVICE_FQDN value."""
    deadline = monotonic() + 60
    compose = "services:\n" + web("""    environment:
      SERVICE_URL_WEB: /console
      PUBLIC_URL: ${SERVICE_URL_WEB}
      PUBLIC_HOST: ${SERVICE_FQDN_WEB}
""")
    bench.step = "Publish the Compose file to the runner's local Git fixture"
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({COMPOSE: compose})
    app = register(bench, repo)
    deployment = queue(bench, app)
    service = _start_service(bench, compose)
    git_part, service_part = _runtime(bench, app, deployment, service, deadline)

    bench.step = "Check the URL path and hostname in the Git Compose control"
    git_host = _public_host(git_part, "Git Compose")
    check(read_env(git_part, "PUBLIC_HOST") == git_host,
          "Actual: the Git Compose control did not receive the bare hostname")

    bench.step = "Compare the service's generated hostname with its URL"
    host_name = _public_host(service_part, "service")
    actual = read_env(service_part, "PUBLIC_HOST")
    check(actual == host_name, "Actual: the generated service hostname includes the console path"
          if actual == host_name + "/console" else "Actual: the service did not receive the bare hostname")
