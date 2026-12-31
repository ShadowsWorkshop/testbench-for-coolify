"""Open the pages that read saved data through their own database queries. Each profile must answer the same."""
from urllib.parse import urlsplit

from playwright.sync_api import Error

from ..bench import BASE, check, name
from ..deployment import encoded, wait_for_deployment
from ..running import host

COMPOSE = """services:
  web:
    image: nginx:1.29.4-alpine
"""


def _fixture(bench):
    """Create resources with a tag, a variable, a task, a backup schedule and a deployment once for the job."""
    if not hasattr(bench, "sqlite_pages"):
        server = host(bench)
        bench.step = "Create resources with saved data"
        project = bench.api("POST", "projects", 201, {"name": name()})["uuid"]
        env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
        where = dict(project_uuid=project, environment_uuid=env, server_uuid=server)
        tag = name()
        app = bench.api("POST", "applications/dockerimage", 201, where | dict(
            name=name(), docker_registry_image_name="nginx", docker_registry_image_tag="1.29.4-alpine",
            ports_exposes="80", autogenerate_domain=False))["uuid"]
        database = bench.api("POST", "databases/postgresql", 201, where | dict(
            name=name(), image="postgres:15.15-alpine", tags=[tag]))["uuid"]
        service = bench.api("POST", "services", 201, where | dict(
            name=name(), docker_compose_raw=encoded(COMPOSE)))["uuid"]
        bench.api("POST", f"applications/{app}/envs", 201, {"key": "BENCH", "value": "fixture"})
        bench.api("POST", f"applications/{app}/scheduled-tasks", 201,
                  {"name": name(), "command": "true", "frequency": "0 3 * * *"})
        bench.api("POST", f"databases/{database}/backups", 201, {"frequency": "0 3 * * *"})
        bench.step = "Deploy the application once"
        queued = bench.api("POST", f"applications/{app}/start")
        wait_for_deployment(bench, queued["deployment_uuid"])
        base = f"/project/{project}/environment/{env}"
        bench.sqlite_pages = dict(
            tag=tag, environment=base, server=f"/server/{server}", application=f"{base}/application/{app}",
            database=f"{base}/database/{database}", service=f"{base}/service/{service}")
    return bench.sqlite_pages


def _problem(page, path):
    """Open one page in the signed-in session. Return fixed text for a failure, or None."""
    failed = []

    def response(reply):
        if reply.status >= 500 and reply.url.startswith(BASE):
            failed.append(reply.status)

    page.on("response", response)
    try:
        reply = page.goto(path)
        if reply is None or reply.status != 200:
            return f"HTTP {reply.status if reply else 'none'}"
        if urlsplit(page.url).path != path:
            return "another page opened"
        page.locator("main").first.wait_for()
        try:
            page.wait_for_load_state("networkidle", timeout=3000)  # Lists can load after the page.
        except Error:
            pass  # Live updates can keep the connection busy.
        return f"HTTP {failed[0]} from a later request" if failed else None
    except Error:
        return "the page did not load"
    finally:
        page.remove_listener("response", response)


def _open(bench, page, pages):
    """Open each page of a label and path list and report all failures together."""
    failed = []
    for label, path in pages:
        bench.step = f"Open the {label} page"
        problem = _problem(page, path)
        if problem:
            failed.append(f"{label}: {problem}")
    bench.step = "Check the result of all pages"
    check(not failed, "Pages failed. " + ", ".join(failed))


def test_PRSQ_01(bench, page):
    """List the tags and the resources of one tag."""
    tag = _fixture(bench)["tag"]
    _open(bench, page, [("tag list", "/tags"), ("tag", f"/tags/{tag}")])


def test_PRSQ_02(bench, page):
    """List the team members."""
    _fixture(bench)
    _open(bench, page, [("team", "/team"), ("team member", "/team/members")])


def test_PRSQ_03(bench, page):
    """List the audit log after changes to resources."""
    _fixture(bench)
    _open(bench, page, [("audit log", "/team/audit-log")])


def test_PRSQ_04(bench, page):
    """Show the usage and metrics lists of the team."""
    _fixture(bench)
    _open(bench, page, [("metrics", "/metrics"), ("analytics", "/analytics")])


def test_PRSQ_05(bench, page):
    """List the deployments of the team and of an application."""
    routes = _fixture(bench)
    _open(bench, page, [("team deployments", "/deployments"),
                        ("application deployments", routes["application"] + "/deployment")])


def test_PRSQ_06(bench, page):
    """List the backup schedules of the team and of a database."""
    routes = _fixture(bench)
    _open(bench, page, [("team backups", "/dashboard/backups"), ("database backups", routes["database"] + "/backups")])


def test_PRSQ_07(bench, page):
    """Offer the places to move or clone an application, a database and a service."""
    routes = _fixture(bench)
    _open(bench, page, [(kind, routes[kind] + "/resource-operations")
                        for kind in ("application", "database", "service")])


def test_PRSQ_08(bench, page):
    """Show the settings and the clone form of an environment with resources."""
    base = _fixture(bench)["environment"]
    _open(bench, page, [("environment settings", base + "/edit"), ("environment clone", base + "/clone")])


def test_PRSQ_09(bench, page):
    """Show the notification settings of every channel."""
    _fixture(bench)
    _open(bench, page, [(channel, f"/notifications/{channel}") for channel in
                        ("email", "discord", "telegram", "slack", "pushover", "webhook")])


def test_PRSQ_10(bench, page):
    """List the resources and destinations of a server."""
    server = _fixture(bench)["server"]
    _open(bench, page, [("server resources", server + "/resources"), ("server destinations", server + "/destinations")])


def test_PRSQ_11(bench, page):
    """List the resources of an environment that has a service."""
    _open(bench, page, [("environment resources", _fixture(bench)["environment"])])


def test_PRSQ_12(bench, page):
    """Show the catalog of new resources with its service templates."""
    _open(bench, page, [("new resource", _fixture(bench)["environment"] + "/new")])
