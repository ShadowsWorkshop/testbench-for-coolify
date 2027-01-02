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


def _kind(container):
    """Describe both values without the generated name."""
    raw, name_value = read_env(container, "PUBLIC_URL") or "", read_env(container, "PUBLIC_HOST") or ""
    url = urlsplit(raw)
    if not url.hostname:
        address = "empty" if not raw else "only the path" if raw == "/console" else "no host"
    else:
        address = "with path" if url.path == "/console" else "without path" if url.path in ("", "/") else "other path"
    bare = url.hostname or ""
    if not name_value:
        host_value = "empty"
    elif bare and name_value == bare:
        host_value = "host only"
    elif name_value.endswith("/console"):
        host_value = "host and path"
    else:
        host_value = "other"
    return address, host_value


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

    bench.step = "Compare the generated URL and host name of both kinds"
    git, part = _kind(git_part), _kind(service_part)
    good = ("with path", "host only")
    check(git == part == good, f"Actual: Git Compose URL {git[0]}, SERVICE_FQDN {git[1]}. "
          f"Service URL {part[0]}, SERVICE_FQDN {part[1]}")


def test_PRPH_25(bench, git_http, tmp_path):
    """Give a new Git Compose application its generated URL in the first and the second deployment."""
    # application.go:234-265 adds the domain, then :440-447 and :308-318 empty the variables without one.
    kinds = {"path": "/console", "plain": '""'}
    result, apps = {}, {}
    for kind, value in kinds.items():
        bench.step = "Publish a Compose file that asks for a generated URL"
        repo = Repository(git_http, tmp_path / kind)
        repo.publish({COMPOSE: "services:\n" + web(f"""    environment:
      SERVICE_URL_WEB: {value}
      PUBLIC_URL: ${{SERVICE_URL_WEB}}
      PUBLIC_HOST: ${{SERVICE_FQDN_WEB}}
""")})
        # Keep the default of autogenerate_domain: a new application gets a domain.
        apps[kind] = register(bench, repo, autogenerate_domain=True)

    for turn in ("first", "second"):
        jobs = {kind: queue(bench, app) for kind, app in apps.items()}
        for kind, app in apps.items():
            bench.step = f"Read the {turn} deployment"
            wait(lambda: bench.api("GET", f"deployments/{jobs[kind]}")["status"] == "finished", "a finished deployment", 60)
            ids = docker_checked("Actual: could not list the container", "ps", "-q", "--filter", f"name={app}",
                                 "--filter", "label=com.docker.compose.service=web").splitlines()
            check(len(ids) == 1, "Control failed. Expected one running container")
            domains = "domain" if bench.api("GET", f"applications/{app}").get("docker_compose_domains") else "no domain"
            result[kind, turn] = (*_kind(inspect(ids[0])), domains)
    good = {"path": ("with path", "host only", "domain"), "plain": ("without path", "host only", "domain")}
    check(all(result[kind, turn] == good[kind] for kind, turn in result),
          "Actual: " + ". ".join(f"{kind} {turn}: URL {row[0]}, host {row[1]}, {row[2]}" for (kind, turn), row in result.items()))


def _values(bench, app, job, service, turn):
    bench.step = f"Read the {turn} in the running container"
    wait(lambda: bench.api("GET", f"deployments/{job}")["status"] == "finished", "a finished deployment", 60)
    ids = docker_checked("Actual: could not list the container", "ps", "-q", "--filter", f"name={app}",
                         "--filter", f"label=com.docker.compose.service={service}").splitlines()
    check(len(ids) == 1, "Control failed. Expected one running container")
    part = inspect(ids[0])
    password = read_env(part, "PUBLIC_PASSWORD") or ""
    saved = {row["key"]: row.get("real_value") or row.get("value") or ""
             for row in bench.api("GET", f"applications/{app}/envs") if not row.get("is_preview")}
    stored = (saved.get("SERVICE_PASSWORD_" + service.upper()) or "").strip("'")
    return (*_kind(part), "empty" if not password else "saved" if password == stored else "set")


def _generated(service):
    key = service.upper()
    return f"""    environment:
      SERVICE_URL_{key}: /console
      PUBLIC_URL: ${{SERVICE_URL_{key}}}
      PUBLIC_HOST: ${{SERVICE_FQDN_{key}}}
      PUBLIC_PASSWORD: ${{SERVICE_PASSWORD_{key}}}
"""


def test_PRPH_31(bench, git_http, tmp_path):
    """Give generated values to a Compose service that arrives with a new commit."""
    # deploy/compose.go loads the new file, reads the variables (validateEnvironmentVariableKeys),
    # then parseComposeFile makes the new ones and saveRuntimeEnvironment writes the .env file.
    repo = Repository(git_http, tmp_path / "checkout")
    first = "services:\n" + web(_generated("web"))
    repo.publish({COMPOSE: first})
    app = register(bench, repo, autogenerate_domain=True)
    bench.step = "Wait until Coolify has read the first Compose file"
    wait(lambda: bench.api("GET", f"applications/{app}").get("docker_compose_domains"), "the first domain", 30)
    good = ("with path", "host only")
    base = _values(bench, app, queue(bench, app), "web", "first release")
    check(base[:2] == good and base[2] != "empty", f"Control failed. Values of the first release {base}")

    bench.step = "Add a second service in a new commit"
    second = web(_generated("api"), service="api")
    repo.publish({COMPOSE: first.rstrip("\n") + "\n" + second})
    added = _values(bench, app, queue(bench, app), "api", "release with the new service")
    again = _values(bench, app, queue(bench, app), "api", "same release again")
    check(added[:2] == again[:2] == good and "empty" not in added + again,
          f"Actual: new service in its first deployment: URL {added[0]}, host {added[1]}, password {added[2]}. "
          f"Second deployment: URL {again[0]}, host {again[1]}, password {again[2]}")


def test_PRPH_32(bench, git_http, tmp_path):
    """Give generated values to a Git Compose application that is deployed at once."""
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({COMPOSE: "services:\n" + web(_generated("web"))})
    app = register(bench, repo, autogenerate_domain=True, instant_deploy=True)
    bench.step = "Find the deployment of the new application"
    job = wait(lambda: next((row["deployment_uuid"] for row in
                             bench.api("GET", f"deployments/applications/{app}")["deployments"]), None),
               "the first deployment", 20)
    first = _values(bench, app, job, "web", "first release")
    again = _values(bench, app, queue(bench, app), "web", "second release")
    good = ("with path", "host only")
    check(first[:2] == again[:2] == good and "empty" not in first + again,
          f"Actual: first deployment: URL {first[0]}, host {first[1]}, password {first[2]}. "
          f"Second deployment: URL {again[0]}, host {again[1]}, password {again[2]}")
