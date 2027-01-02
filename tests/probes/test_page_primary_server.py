"""Change the primary on the Scaling page and check both Docker hosts.

The control starts on the second host with localhost attached. The other
application starts on localhost and gets exactly that layout via Make primary.
The API can list, add, remove and deploy destinations, but cannot promote one.
"""

import signal
import subprocess
import time
from contextlib import contextmanager

import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import encoded, queue
from . import test_additional_servers as multi
from . import test_second_server as second
from .test_additional_servers import additional  # noqa: F401 (fixture)
from .test_build_server import builder  # noqa: F401 (fixture)
from .test_builds import save
from .test_page_actions import _page_path
from .test_page_forms import visit
from .test_status import ACTIVE, _app, _uuid


PAGES = {"first": "first", "second": "second"}
READY = dict(health_check_enabled=True, health_check_type="cmd", health_check_command="test -f /tmp/ready",
             health_check_interval=1, health_check_timeout=2, health_check_retries=30, health_check_start_period=0)


@pytest.fixture(scope="module")
def hosts(instance, builder, additional):
    # One private registry is reachable by both daemons. The two immutable
    # tags have different nginx home pages, so a response identifies a release.
    return builder, additional, second._destination(instance, instance.server), multi._images(instance)


@pytest.fixture(autouse=True)
def _minute(hosts, page):
    def expired(*_):
        raise CheckFailed("Actual: the action did not finish within 110 seconds")

    original = signal.signal(signal.SIGALRM, expired)
    try:
        signal.alarm(110)
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, original)


def _layout(bench, app, primary, other):
    rows = bench.api("GET", app + "/destinations")
    return len(rows) == 2 and {(row["uuid"], row["is_primary"]) for row in rows} == {
        (primary, True), (other, False)}


def _pair(bench, hosts, *, build=False):
    remote, destination, local, image = hosts
    apps = []
    for server, primary, other in ((remote, destination, local), (bench.server, local, destination)):
        where = second._where(bench, server)
        if build:
            app = _app(bench, where, dockerfile=second._page_source("first"), use_build_server=False,
                       docker_registry_image_name="localhost:18500/" + name(), docker_registry_image_tag="1")
        else:
            data = where | dict(ports_exposes="80", autogenerate_domain=False, health_check_enabled=False,
                                docker_registry_image_name=image, docker_registry_image_tag="first")
            app = "applications/" + bench.api("POST", "applications/dockerimage", 201, data)["uuid"]
        multi._attach(bench, app, other)
        check(_layout(bench, app, primary, other), "Control failed. Unexpected initial server assignments")
        apps.append(app)
    path = _page_path(where["project_uuid"], where["environment_uuid"], "application", _uuid(apps[1]))
    return apps, path + "/scaling"


def _open(bench, page, path):
    visit(bench, page, path)
    bench.step = "Find the actions of the additional server on the Scaling page"
    actions = page.locator('#additional-servers-section button[title="Server actions"]')
    try:
        wait(lambda: actions.count() == 1 and actions.is_visible(), "the actions of the additional server", 12)
    except CheckFailed:
        # Only fixed names of the page, no content.
        titles = page.locator("[data-settings-section-title]").evaluate_all(
            "rows => rows.map(row => row.getAttribute('data-settings-section-title'))")
        heads = page.locator("h1, h2, h3").all_inner_texts()[:8]
        check(False, f"Control failed. Page {page.url.rstrip('/').split('/')[-1][:24]}, sections {titles}, "
              f"headings {[text.strip()[:30] for text in heads]}, buttons named Actions "
              f"{page.get_by_role('button', name='Actions').count()}, matches {actions.count()}")


def _promote(bench, page, app, hosts):
    # Destination.php:223-245 and web/deployments/servers.go:390-422 swap
    # destinations and refresh status without moving containers or queue rows.
    _, destination, local, _ = hosts
    bench.step = "Make the additional server primary and verify both destinations"
    # An announcement can open while the deployment is reaching its health check.
    dialog = page.locator('dialog[open][aria-labelledby="release-title"]')
    if dialog.is_visible():
        dialog.get_by_role("button", name="Got it", exact=True).click()
        dialog.wait_for(state="hidden")
    page.locator('#additional-servers-section button[title="Server actions"]').click()
    page.get_by_role("menuitem", name="Make primary", exact=True).click()
    wait(lambda: _layout(bench, app, destination, local), "the new primary and the old primary attached", 10)


def _first_release(bench, apps):
    parents = [queue(bench, _uuid(app)) for app in apps]
    for app, parent in zip(apps, parents):
        multi._compare(bench, app, parent, PAGES, ("first",), control=True)


def _pending(bench, app, engine, previous=None):
    bench.step = "Wait for nginx to start and wait for its readiness file"
    return wait(lambda: next((cid for cid in second._app_ids(engine, app) if cid != previous), None),
                "the container waiting for readiness", 16)


def _page(engine, cid, path="/"):
    try:
        body = engine("exec", cid, "wget", "-T", "2", "-qO-", "http://127.0.0.1" + path)
    except subprocess.CalledProcessError:
        return "no reply"
    return PAGES.get(body, "unexpected")


def _release_result(bench, app, parent, *, ready=False):
    # A parent can finish before it queues the additional deployment. Once
    # finished, allow time for that row to appear, even if neither page changed.
    end = None
    released = set()

    def status(row):
        if not row:
            return "absent"
        state = row["status"]
        return state if state in ("finished", "failed", "cancelled-by-user", "skipped") else "other"

    def result():
        nonlocal end
        rows = bench.api("GET", "deployments/applications/" + _uuid(app))["deployments"]
        main = next((r for r in rows if r["deployment_uuid"] == parent), None)
        child = next((r for r in rows if r.get("parent_deployment_uuid") == parent), None)
        if ready and child and child["status"] in ACTIVE:
            # The old container still serves requests during the health check.
            # Ask each container directly while both generations run.
            for engine in multi.HOSTS:
                for cid in second._app_ids(engine, app):
                    if cid not in released and _page(engine, cid) == "second":
                        engine("exec", cid, "touch", "/tmp/ready")
                        released.add(cid)
        if not main or main["status"] in ACTIVE or (child and child["status"] in ACTIVE):
            return None
        if main["status"] == "finished" and not child:
            end = end or time.monotonic() + 6
            if time.monotonic() < end:
                return None
        return status(main), status(child)

    bench.step = "Check the deployment and its additional deployment"
    states = wait(result, "the release to finish on both servers", 26)
    end = time.monotonic() + 3
    while True:
        pages = tuple(multi._read(engine, app, PAGES) for engine in multi.HOSTS)
        if "unavailable" not in pages or time.monotonic() >= end:
            return states, pages
        time.sleep(0.3)


def _compare(bench, apps, parents, *, ready=False):
    control, app = apps
    expected = (multi.FINISHED, ("second", "second"))
    baseline = _release_result(bench, control, parents[0], ready=ready)
    check(baseline == expected,
          f"Control failed. With the second host primary from the start, deployments and pages {baseline}")
    states, pages = _release_result(bench, app, parents[1], ready=ready)
    logs = bench.api("GET", "deployments/" + parents[1]).get("logs") or ""
    skipped = "build step skipped" in str(logs).lower()
    check((states, pages) == expected,
          f"Actual: requested deployment {states[0]}, child {states[1]}. Former primary serves {pages[0]}, "
          f"new primary serves {pages[1]}. Build skip logged {skipped}. Both control servers serve second")


def test_PRPJ_25(bench, page, hosts):
    """Build the edited Dockerfile when the primary changes while the deployment is queued."""
    # The queue keeps the original server. At job start that server is now a
    # copy, so it pulls the previous image instead of building the saved edit.
    # ApplicationDeploymentJob.php:409-414,865-871,901-911. Go deploy/deploy.go:281-301,
    # deploy/packs.go:30-43,67-74.
    apps, path = _pair(bench, hosts, build=True)
    _first_release(bench, apps)
    for app in apps:
        save(bench, app, dockerfile=encoded(second._page_source("second")))
    _open(bench, page, path)
    with second._limits(bench, hosts[0], 1), _busy_servers(bench, hosts):
        parents = [queue(bench, _uuid(app)) for app in apps]
        for parent in parents:
            check(bench.api("GET", "deployments/" + parent)["status"] == "queued",
                  "Control failed. The deployment did not wait for the busy server")
        _promote(bench, page, apps[1], hosts)
        check(bench.api("GET", "deployments/" + parents[1])["status"] == "queued",
              "Control failed. The deployment left the queue before the primary changed")
    _compare(bench, apps, parents)


@contextmanager
def _busy_servers(bench, hosts):
    # Hold the only slot on each server with another application's normal
    # health check. Release both as soon as the primary change is saved.
    blockers = []
    try:
        for server, engine in zip((bench.server, hosts[0]), multi.HOSTS):
            blocker = _app(bench, second._where(bench, server))
            save(bench, blocker, **READY)
            blockers.append((engine, blocker, queue(bench, _uuid(blocker))))
        for engine, blocker, job in blockers:
            _pending(bench, blocker, engine)
            check(bench.api("GET", "deployments/" + job)["status"] == "in_progress",
                  "Control failed. The other application did not occupy the only deployment slot")
        yield
    finally:
        for engine, blocker, _ in blockers:
            for cid in second._app_ids(engine, blocker):
                engine("exec", cid, "touch", "/tmp/ready")


def test_PRPJ_26(bench, page, hosts):
    """Finish an update on both servers when the primary changes during the health check."""
    # ApplicationDeploymentJob.php:4585-4601,8405 and deploy/servers.go:269-295
    # skip all further servers when the running job's own destination is now additional.
    apps, path = _pair(bench, hosts)
    _first_release(bench, apps)
    for app in apps:
        save(bench, app, docker_registry_image_tag="second", **READY)
    _open(bench, page, path)
    engines = (second._inside, docker)
    originals = [second._one(engine, app) for engine, app in zip(engines, apps)]
    parents = [queue(bench, _uuid(app)) for app in apps]
    pending = []
    try:
        for engine, app, old, job in zip(engines, apps, originals, parents):
            pending.append((engine, _pending(bench, app, engine, old)))
            check(bench.api("GET", "deployments/" + job)["status"] == "in_progress",
                  "Control failed. The deployment finished before its readiness check")
        _promote(bench, page, apps[1], hosts)
        check(bench.api("GET", "deployments/" + parents[1])["status"] == "in_progress",
              "Control failed. The primary changed after the running deployment finished")
    finally:
        for engine, cid in pending:
            engine("exec", cid, "touch", "/tmp/ready")
    _compare(bench, apps, parents, ready=True)


def _preview_ids(engine, app, *, stopped=False):
    return engine("ps", "-aq" if stopped else "-q", "--filter", "label=coolify.applicationUuid=" + _uuid(app),
                  "--filter", "label=coolify.pullRequestId=7").splitlines()


def _preview_pages(app, path="/"):
    pages = []
    for engine in multi.HOSTS:
        ids = _preview_ids(engine, app)
        pages.append(_page(engine, ids[0], path) if len(ids) == 1 else f"{len(ids)} running")
    return tuple(pages)


def _publish(bench, apps, tag):
    bench.step = "Deploy the " + tag + " image for the same preview on each application"
    data = dict(pull_request_id=7, docker_tag=tag, instant_deploy=True)
    jobs = []
    for app in apps:
        reply = bench.api("POST", app + "/previews", 201 if tag == "first" else 200, data)
        check(reply.get("deployment_uuid"), "Actual: Coolify saved the preview without starting a deployment")
        jobs.append(reply["deployment_uuid"])
    second._finish(bench, *jobs)


def _previews(bench, page, hosts):
    # Previews run only on the primary. ApplicationDeploymentJob.php:4590-4592
    # and deploy/servers.go:287-289 explicitly skip the additional servers.
    apps, path = _pair(bench, hosts)
    _publish(bench, apps, "first")
    control, app = apps
    bench.step = "Verify one live preview per application on its original primary"
    wait(lambda: _preview_pages(control) == ("0 running", "first")
         and _preview_pages(app) == ("first", "0 running"), "each original preview to serve first", 8)
    for route in apps:
        bench.api("GET", route + "/previews/7")
    _open(bench, page, path)
    return control, app


def _remaining(app):
    return tuple(len(_preview_ids(engine, app, stopped=True)) for engine in multi.HOSTS)


def test_PRPJ_27(bench, page, hosts):
    """Remove the original preview container when deleting a preview after Make primary."""
    # CleanupPreviewDeployment.php:48,73-78 and previews/previews.go:188-192,236
    # send the removal to the application's current primary.
    control, app = _previews(bench, page, hosts)
    _promote(bench, page, app, hosts)
    bench.step = "Delete both previews and check that Coolify no longer lists them"
    for route in (app, control):
        bench.api("DELETE", route + "/previews/7")
        bench.api("GET", route + "/previews/7", 404)
    bench.step = "Check both servers for the deleted previews, including stopped containers"
    wait(lambda: _remaining(control) == (0, 0), "control preview cleanup on both servers", 10)
    end = time.monotonic() + 6
    wait(lambda: _remaining(app) == (0, 0) or time.monotonic() >= end, "preview cleanup", 9)
    old, new = _remaining(app)
    before, after = _preview_pages(app)
    check((old, new) == (0, 0),
          f"Actual: both deleted previews return HTTP 404. Control has no containers. "
          f"Former primary has {old} ({before}), new primary has {new} ({after})")


def test_PRPJ_28(bench, page, hosts):
    """Serve only the new release when redeploying an existing preview after Make primary."""
    # ApplicationDeploymentJob.php:4089-4097,7061-7068 and deploy/rolling.go:96-116,
    # deploy/rolling_stop.go:88-90
    # stop the previous release on the deployment server only.
    control, app = _previews(bench, page, hosts)
    _promote(bench, page, app, hosts)
    _publish(bench, (control, app), "second")
    bench.step = "Compare the running preview releases on the two hosts"
    expected = ("0 running", "second")
    wait(lambda: _preview_pages(control) == expected, "only the second control release on its primary", 8)
    end = time.monotonic() + 4
    wait(lambda: _preview_pages(app) == expected or time.monotonic() >= end, "the preview switch", 7)
    old, new = _preview_pages(app)
    check((old, new) == expected,
          f"Actual: preview redeployment finished. Former primary reports {old}, new primary reports {new}. "
          "Only the new release runs for the control")


def _preview_log(bench, app):
    # Read a new access log entry, without returning the request or any log text.
    marker = name()
    pages = _preview_pages(app, "/?" + marker)
    check(pages in (("first", "0 running"), ("0 running", "first")),
          f"Actual: expected one working preview while reading logs. Replies {pages}")

    end = time.monotonic() + 4
    while True:
        reply = bench.http.get(app + "/previews/7/logs?lines=80")
        status = reply.status_code
        found = status == 200 and marker in (reply.json().get("logs") or "")
        if found or time.monotonic() >= end:
            return status, found
        time.sleep(0.5)


def test_PRPJ_29(bench, page, hosts):
    """Read a fresh access log entry for a live preview after Make primary."""
    # ApplicationsController.php:3435-3440 and api/applications/logs.go:35-51
    # look for the preview on the new primary even when it still runs elsewhere.
    control, app = _previews(bench, page, hosts)
    bench.step = "Verify that both preview logs include a new request before promotion"
    for route in (control, app):
        check(_preview_log(bench, route) == (200, True), "Control failed. Missing initial preview access log")
    _promote(bench, page, app, hosts)
    bench.step = "Request each live preview again and read its new access log entry"
    check(_preview_log(bench, control) == (200, True), "Control failed. Missing current control access log")
    status, found = _preview_log(bench, app)
    check((status, found) == (200, True),
          f"Actual: both previews serve first. Control logs show the request. After Make primary the logs "
          f"return HTTP {status}, request found {found}")
