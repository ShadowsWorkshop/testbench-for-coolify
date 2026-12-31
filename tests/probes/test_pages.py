"""Open the dashboard pages in a browser and look for failed requests, script errors and broken layouts."""
from urllib.parse import urlsplit

from playwright.sync_api import Error, TimeoutError as BrowserTimeout

from ..bench import BASE, check, name
from ..deployment import encoded
from ..running import host

COMPOSE = """services:
  web:
    image: nginx:1.29.4-alpine
    volumes:
      - data:/data
  cache:
    image: redis:7.4.7-alpine
volumes:
  data:
"""
APPLICATION = """. domains maintenance advanced environment-variables persistent-storage backups servers
scheduled-tasks webhooks healthcheck rollback resource-limits resource-operations metrics analytics vulnerabilities
tags danger deployment logs terminal files""".split()
DATABASE = """. environment-variables servers persistent-storage healthcheck webhooks resource-limits
resource-operations metrics vulnerabilities tags danger logs terminal files backups""".split()
SERVICE = """. domains maintenance logs analytics vulnerabilities environment-variables storages storage-backups
scheduled-tasks webhooks resource-operations tags danger terminal files""".split()
SERVER = """. canvas advanced sentinel private-key ca-certificate resources cloudflare-tunnel destinations log-drains
metrics analytics proxy proxy/certificates proxy/dynamic proxy/logs terminal docker-cleanup images registries
security security/patches security/vulnerabilities""".split()
GENERAL = """/ /projects /projects/canvas /servers /servers/canvas /servers/new /registries /destinations /storages /tags
/vulnerabilities /dashboard/canvas /analytics /metrics /canvas /canvas/tags /profile /profile/appearance /terminal
/security/private-key /security/private-key/new /security/api-tokens /security/cloud-tokens
/security/integration-tokens /security/cloud-init-scripts""".split()
TEAM = """/team /team/members /team/audit-log /team/danger /settings /settings/advanced /settings/updates
/settings/image-scanning /settings/backup /settings/email /settings/oauth /notifications/email
/notifications/telegram /notifications/discord /notifications/slack /notifications/pushover /notifications/webhook
/shared-variables /shared-variables/team /shared-variables/projects /shared-variables/environments
/shared-variables/servers""".split()


def fixture(bench):
    """Create one stopped resource of each kind once for the job and return the address of each."""
    if not hasattr(bench, "page_routes"):
        server = host(bench)
        bench.step = "Create one stopped resource of each kind"
        project = bench.api("POST", "projects", 201, {"name": name()})["uuid"]
        env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
        where = dict(project_uuid=project, environment_uuid=env, server_uuid=server)
        app = bench.api("POST", "applications/dockerimage", 201, where | dict(
            name=name(), docker_registry_image_name="nginx", docker_registry_image_tag="1.29.4-alpine",
            ports_exposes="80", autogenerate_domain=False))["uuid"]
        database = bench.api("POST", "databases/postgresql", 201, where | dict(
            name=name(), image="postgres:15.15-alpine"))["uuid"]
        service = bench.api("POST", "services", 201, where | dict(
            name=name(), docker_compose_raw=encoded(COMPOSE)))["uuid"]
        base = f"/project/{project}/environment/{env}"
        bench.page_routes = dict(project=f"/project/{project}", environment=base, server=f"/server/{server}",
                                 application=f"{base}/application/{app}", database=f"{base}/database/{database}",
                                 service=f"{base}/service/{service}")
    return bench.page_routes


def visit(page, path):
    """Open one page. Return a fixed description of what went wrong, or None."""
    problems = []

    def response(reply):
        if reply.status >= 500 and reply.url.startswith(BASE):
            problems.append(f"HTTP {reply.status}")

    def failure(_):
        problems.append("script error")

    page.on("response", response)
    page.on("pageerror", failure)
    try:
        reply = page.goto(path)
        if reply is None or reply.status >= 400:
            problems.append(f"HTTP {reply.status if reply else 'none'}")
        elif urlsplit(page.url).path == path:
            try:
                page.wait_for_load_state("networkidle", timeout=2500)
            except BrowserTimeout:
                pass  # Live updates can keep the connection busy.
            if len(page.locator("main").first.inner_text().strip()) < 3:
                problems.append("empty page")
    except BrowserTimeout:
        problems.append("no answer")
    except Error:
        problems.append("browser error")
    finally:
        page.remove_listener("response", response)
        page.remove_listener("pageerror", failure)
    return " and ".join(sorted(set(problems))) or None


def visit_all(bench, page, base, parts):
    failed = []
    for part in parts:
        bench.step = f"Open the page {part}"
        problem = visit(page, base if part == "." else f"{base}/{part}" if base else part)
        if problem:
            failed.append(f"{part}: {problem}")
    bench.step = "Check the result of all pages"
    check(not failed, f"{len(failed)} of {len(parts)} pages failed. " + ", ".join(failed[:12]))


def test_PRPG_01(bench, page):
    """Open every page of a stopped application without an error."""
    visit_all(bench, page, fixture(bench)["application"], APPLICATION)


def test_PRPG_02(bench, page):
    """Open every page of a stopped database without an error."""
    visit_all(bench, page, fixture(bench)["database"], DATABASE)


def test_PRPG_03(bench, page):
    """Open every page of a stopped service without an error."""
    visit_all(bench, page, fixture(bench)["service"], SERVICE)


def test_PRPG_04(bench, page):
    """Open every page of a server without an error."""
    visit_all(bench, page, fixture(bench)["server"], SERVER)


def test_PRPG_05(bench, page):
    """Open the general pages of the dashboard without an error."""
    fixture(bench)
    visit_all(bench, page, "", GENERAL)


def test_PRPG_06(bench, page):
    """Open the team, settings, notification and shared variable pages without an error."""
    fixture(bench)
    visit_all(bench, page, "", TEAM)


def test_PRPG_07(bench, page):
    """Open the pages of a project and its environment without an error."""
    routes = fixture(bench)
    visit_all(bench, page, routes["project"], [".", "canvas", "edit"])
    visit_all(bench, page, routes["environment"], [".", "clone", "new", "edit", "canvas"])


def test_PRPG_08(bench, page):
    """Keep the pages inside the screen width of a phone."""
    routes = fixture(bench)
    page.set_viewport_size({"width": 390, "height": 844})
    wide = []
    pages = [("dashboard", "/"), ("projects", "/projects"), ("servers", "/servers"), ("settings", "/settings"),
             ("notifications", "/notifications/email"), ("team members", "/team/members"),
             ("API tokens", "/security/api-tokens")]
    for kind in ("project", "environment", "application", "database", "service", "server"):
        pages.append((kind, routes[kind]))
    for kind, parts in (("application", ("domains", "environment-variables", "persistent-storage", "scheduled-tasks",
                                         "deployment", "logs", "danger")),
                        ("database", ("backups", "environment-variables", "danger")),
                        ("service", ("domains", "storages", "environment-variables", "danger")),
                        ("server", ("proxy", "docker-cleanup", "resources", "destinations"))):
        pages += [(f"{kind} {part}", f"{routes[kind]}/{part}") for part in parts]
    for label, path in pages:
        bench.step = f"Measure the page {label} at phone width"
        reply = page.goto(path)
        if reply is None or reply.status != 200:
            continue  # PRPG-01 to PRPG-07 report failed pages.
        page.locator("main").first.wait_for()
        extra = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        if extra > 4:
            wide.append(f"{label} by {extra}px")
    bench.step = "Check the width of all pages"
    check(not wide, f"{len(wide)} of {len(pages)} pages are wider than the phone screen. " + ", ".join(wide[:12]))


def test_PRPG_09(bench, page):
    """Open the main page of a new service."""
    path = fixture(bench)["service"]
    bench.step = "Open the main page of the service three times"
    codes = [page.goto(path).status for _ in range(3)]
    check(codes == [200] * 3, "The service page answers HTTP " + ", ".join(map(str, codes)))


def test_PRPG_10(bench, page):
    """Open the canvas of the projects, servers and tags."""
    fixture(bench)
    codes = {}
    for path in ("/projects/canvas", "/servers/canvas", "/dashboard/canvas", "/canvas/tags"):
        bench.step = "Open one canvas and read the status of all its requests"
        found = []
        listener = lambda reply: found.append(reply.status) if reply.url.startswith(BASE) else None
        page.on("response", listener)
        page.goto(path)
        try:
            page.wait_for_load_state("networkidle", timeout=4000)
        except BrowserTimeout:
            pass  # Live updates can keep the connection busy.
        page.remove_listener("response", listener)
        codes[path] = max(found)
    wrong = [f"{path} HTTP {code}" for path, code in codes.items() if code >= 400]
    check(not wrong, "A canvas could not load its data: " + ", ".join(wrong))
