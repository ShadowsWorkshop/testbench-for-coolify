"""Applications that change their build pack or build settings after they were deployed."""
import httpx

from ..bench import check, docker, name, wait
from ..deployment import containers, create, deploy
from ..running import host, proxy, running
from .test_compose_apps import Repository, git, git_http, part  # noqa: F401 (git_http is a fixture)

COMPOSE = "docker-compose.yaml"
STACK = "services:\n  web:\n    image: python:3.12.11-alpine3.22\n    command: python -m http.server 8080\n"
CHECK = "HEALTHCHECK --interval=2s --retries=2 CMD true\n"


def dockerfile(page="index.html", extra=""):
    return ("FROM python:3.12.11-alpine3.22\n"
            f"COPY {page} /srv/index.html\n"
            "EXPOSE 8080\n"
            "STOPSIGNAL SIGINT\n" + extra +
            'CMD ["python", "-m", "http.server", "8080", "--directory", "/srv"]\n')


def publish(git_http, tmp_path, files):
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish(files)
    return repo


def register(bench, repo, **fields):
    server = host(bench)
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    bench.step = "Register the Git application"
    data = dict(project_uuid=project, environment_uuid=environment, server_uuid=server,
                git_repository=repo.url, git_branch="main", build_pack="dockerfile", ports_exposes="8080",
                health_check_host="127.0.0.1", is_git_shallow_clone_enabled=False, instant_deploy=False,
                is_auto_deploy_enabled=False, autogenerate_domain=False, name=name()) | fields
    return bench.api("POST", "applications/public", 201, data)["uuid"]


def save(bench, app, **fields):
    bench.step = "Save the changed application settings"
    bench.api("PATCH", "applications/" + app, 200, fields)


def release(bench, app, previous=None):
    """Deploy and return the one container of the application."""
    deploy(bench, app)
    return only(bench, app, previous)


def only(bench, app, previous=None):
    bench.step = "Find the one application container"

    def probe():
        ids = containers(app)
        return ids[0] if len(ids) == 1 and (previous is None or not previous["Id"].startswith(ids[0])) else None

    return running(bench, wait(probe, "one new application container", 90))


def page(bench, container):
    bench.step = "Read the page inside the application container"
    return docker("exec", container["Id"], "cat", "/srv/index.html").strip()


def answers(bench, hostname, text, container, phase, port):
    bench.step = f"Read the {phase} page through the domain"
    status = None

    def probe():
        nonlocal status
        try:
            reply = httpx.get("http://127.0.0.1/", headers={"Host": hostname}, timeout=3, trust_env=False)
        except httpx.TransportError:
            return None
        status = reply.status_code
        return True if status == 200 and reply.text.strip() == text else None

    try:
        wait(probe, "the expected page on the domain", 45)
    except AssertionError:
        labels = container["Config"].get("Labels") or {}
        targets = sorted({int(value) for key, value in labels.items()
                          if key.endswith(".loadbalancer.server.port") and str(value).isdecimal()})
        reason = "HTTP 200 with a different page" if status == 200 else f"last HTTP status {status}"
        check(False, f"The {phase} domain failed: {reason}; saved port {port}; proxy target ports {targets}")


def healthcheck_is(bench, app, container, retries, interval):
    bench.step = "Compare saved and running health check settings"
    saved = bench.api("GET", "applications/" + app)
    saved_retries = saved.get("health_check_retries")
    saved_interval = saved.get("health_check_interval")
    found = container["Config"].get("Healthcheck") or {}
    actual_retries = found.get("Retries")
    actual_interval = found.get("Interval")
    check(str(saved_retries) == str(retries) and str(saved_interval) == str(interval)
          and actual_retries == retries and actual_interval == interval * 1_000_000_000,
          f"Health check retries expected {retries}, saved {numeric(saved_retries)}, "
          f"container {numeric(actual_retries)}; interval expected {interval} s, saved "
          f"{numeric(saved_interval)} s, container {numeric(actual_interval)} ns")


def numeric(value):
    """Only report numbers from the API and Docker health settings."""
    return str(int(value)) if str(value).isdecimal() else "missing or invalid"


def test_PRBS_01(bench, git_http, tmp_path):
    """A domain keeps serving after the build pack changes from Dockerfile to Static."""
    before, after = name(), name()
    hostname = name() + ".test"
    repo = publish(git_http, tmp_path, {"Dockerfile": dockerfile(), "index.html": before})
    proxy(bench)
    app = register(bench, repo, domains="http://" + hostname, health_check_port=8080,
                   health_check_retries=20, health_check_interval=3)
    old = release(bench, app)
    answers(bench, hostname, before, old, "Dockerfile", 8080)
    bench.step = "Publish the static page"
    repo.publish({"index.html": after})
    save(bench, app, build_pack="static", ports_exposes="80", health_check_port=80)
    static = release(bench, app, old)
    answers(bench, hostname, after, static, "Static", 80)


def test_PRBS_02(bench, git_http, tmp_path):
    """Rollback starts the old image after the Dockerfile location changed."""
    first, second = name(), name()
    repo = publish(git_http, tmp_path, {"Dockerfile": dockerfile(), "index.html": first})
    old_commit = git("-C", repo.checkout, "rev-parse", "HEAD")
    app = register(bench, repo)
    one = release(bench, app)
    bench.step = "Publish a second Dockerfile"
    repo.publish({"Dockerfile.next": dockerfile("next.html"), "next.html": second})
    save(bench, app, dockerfile_location="/Dockerfile.next")
    two = release(bench, app, one)
    check(page(bench, two) == second, "The second deployment did not use the new Dockerfile")
    bench.step = "Roll back to the first commit"
    result = bench.api("POST", f"applications/{app}/rollback", 200, {"commit": old_commit})

    def finished():
        state = bench.api("GET", "deployments/" + result["deployment_uuid"])["status"]
        return None if state in ("queued", "in_progress") else state

    check(wait(finished, "the rollback to end", 150) == "finished",
          "The rollback to an existing image did not finish")
    rolled = only(bench, app, two)
    check(page(bench, rolled) == first, "The rollback did not start the first release")
    check(rolled["Image"] == one["Image"], "The rollback built a new image and did not use the old one")


def test_PRBS_03(bench, git_http, tmp_path):
    """A domain is free again after its application changes to Docker Compose."""
    domain = f"http://{name()}.test"
    repo = publish(git_http, tmp_path, {"Dockerfile": dockerfile(), "index.html": name(), COMPOSE: STACK})
    proxy(bench)
    moved = register(bench, repo, domains=domain)
    save(bench, moved, build_pack="dockercompose")
    deploy(bench, moved)
    part(bench, moved)
    other = register(bench, repo)
    bench.step = "Read the Compose application's top-level domain"
    retained = bench.api("GET", "applications/" + moved).get("fqdn") == domain
    bench.step = "Give the domain to another application"
    status = bench.http.patch("applications/" + other, json={"domains": domain}).status_code
    check(status == 200, f"Assigning the old domain returned HTTP {status}; "
          f"GET {'still shows' if retained else 'does not show'} the old top-level domain")


def test_PRBS_05(bench, git_http, tmp_path):
    """Saved health check values stay when a new commit removes HEALTHCHECK."""
    repo = publish(git_http, tmp_path, {"Dockerfile": dockerfile(extra=CHECK), "index.html": name()})
    app = register(bench, repo, health_check_enabled=False)
    old = release(bench, app)
    save(bench, app, health_check_enabled=True, health_check_retries=7, health_check_interval=3)
    bench.step = "Publish a Dockerfile without HEALTHCHECK"
    repo.publish({"Dockerfile": dockerfile()})
    healthcheck_is(bench, app, release(bench, app, old), 7, 3)


def test_PRBS_07(bench):
    """Null resets the settings that the API documents as nullable."""
    host(bench)
    _, app, _, _ = create(bench)
    route = "applications/" + app
    save(bench, app, health_check_host="127.0.0.1", redirect="www")
    bench.step = "Reset the settings with null"
    refused = [f"{field} HTTP {status}" for field in ("health_check_host", "redirect")
               if (status := bench.http.patch(route, json={field: None}).status_code) != 200]
    check(not refused, "The API refused to reset with null: " + ", ".join(refused))
