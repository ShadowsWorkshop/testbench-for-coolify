"""Deployment pages and the global search, compared with the API after live changes."""
import re
from urllib.parse import urlsplit

from ..bench import check, name, open_screen, wait
from ..deployment import create, encoded, queue
from ..running import host
from .test_page_forms import settle, shown

COMPOSE = """services:
  web:
    image: nginx:1.29.4-alpine
"""


def _open(bench, page, path):
    bench.step = "Open the dashboard page"
    open_screen(page, path)
    settle(page)


def _building(bench):
    """Queue a build that runs long enough to be cancelled. Return its page path and deployment."""
    host(bench)
    _, app, path, _ = create(bench, dockerfile="FROM nginx:1.29.4-alpine\nRUN sleep 90\nEXPOSE 80\n")
    deployment = queue(bench, app)
    bench.step = "Wait until the build is in progress"
    wait(lambda: bench.api("GET", "deployments/" + deployment)["status"] == "in_progress", "the build to start", 90)
    return path, deployment


def _cancel(bench, deployment):
    bench.step = "Cancel the deployment through the API"
    bench.api("POST", f"deployments/{deployment}/cancel", 200, {})
    wait(lambda: bench.api("GET", "deployments/" + deployment)["status"] == "cancelled-by-user",
         "the cancelled deployment in the API", 60)


def _found(bench, page, text, title):
    _open(bench, page, "/")
    bench.step = "Search for the service by its address"
    page.keyboard.press("/")
    shown(page.get_by_placeholder(re.compile("^Search resources")), "the global search field").fill(text)
    shown(page.locator(".search-result-item").filter(has_text=title, visible=True),
          "the service in the search results for its saved address")


def test_PRPD_01(bench, page):
    """Find a service in the global search by its new address right after the address changes."""
    server = host(bench)
    project = bench.project()
    title = name()
    bench.step = "Create a stopped service"
    service = bench.api("POST", "services", 201, dict(
        project_uuid=project, environment_name="production", server_uuid=server, name=title,
        docker_compose_raw=encoded(COMPOSE)))["uuid"]
    for label in (name(), name()):
        bench.step = "Change the address of the service through the API"
        bench.api("PATCH", "services/" + service, 200,
                  {"urls": [{"name": "web", "url": f"http://{label}.example.invalid"}]})
        # The first round is the control: it also loads the search index before the second change.
        _found(bench, page, label, title)


def test_PRPD_02(bench, page):
    """Offer the Cancelled filter when a listed deployment is cancelled while the list is open."""
    path, deployment = _building(bench)
    _open(bench, page, path + "/deployment")
    shown(page.get_by_text("In progress", exact=True), "the running deployment in the list")
    _cancel(bench, deployment)
    bench.step = "Wait for the open list to show the cancelled deployment"
    shown(page.get_by_text("Cancelled", exact=True), "the Cancelled status in the open list")
    bench.step = "Open the list filter"
    shown(page.get_by_role("button", name="Filter", exact=True), "the list filter button").click()
    wait(lambda: page.get_by_role("option", name="Cancelled", exact=True).count() > 0,
         "the Cancelled option in the list filter", 20)


def test_PRPD_03(bench, page):
    """Stop asking for new log lines when the open deployment is cancelled."""
    path, deployment = _building(bench)
    polls = []

    def seen(request):
        if request.resource_type not in ("fetch", "xhr"):
            return
        # PHP calls the polling method of the component. Go reads the deployment page again.
        if '"polling"' in (request.post_data or "") or (
                request.method == "GET" and urlsplit(request.url).path.endswith("/deployment/" + deployment)):
            polls.append(1)

    page.on("request", seen)
    _open(bench, page, f"{path}/deployment/{deployment}")
    bench.step = "Wait for the open log to read new lines"
    wait(lambda: page.wait_for_timeout(500) or polls, "a log refresh of the running deployment", 30)
    _cancel(bench, deployment)
    bench.step = "Watch the requests of the cancelled deployment page"
    page.wait_for_timeout(5000)
    polls.clear()
    page.wait_for_timeout(8000)
    check(not polls, "The page still asks for log lines of a cancelled deployment")
