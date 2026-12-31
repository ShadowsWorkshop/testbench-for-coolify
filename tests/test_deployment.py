from playwright.sync_api import expect

from .bench import BASE, check, docker, name, open_screen, wait
from .deployment import (DOCKERFILE, ERROR, containers, create, deploy, encoded, queue, remove,
                         response_at, set_marker, verify, wait_until_active)


def logs(bench, page, url, row):
    bench.step = "Open deployment details"
    open_screen(page, url + "/deployment/" + row["deployment_uuid"])
    region = page.locator("#logs") if bench.php else page.get_by_role("region", name="Deployment logs")
    bench.step = "Find deployment log viewer"
    expect(region).to_be_attached()
    bench.step = "Find a log line in the deployment viewer"
    expect(region.locator("[data-log-line]").first).to_be_attached()
    # The deployment history filter also contains a hidden "Failed" option.
    toolbar = page.locator(".logs-viewer-toolbar" if bench.php else "#screen .logs-viewer-toolbar")
    bench.step = "Find deployment status toolbar"
    expect(toolbar).to_be_visible()
    bench.step = f"Match visible deployment status to {row['status']}"
    expect(toolbar.get_by_text(row["status"].capitalize(), exact=True)).to_be_visible()
    return region


def test_DEP_01(bench, page):
    if bench.php:
        # The other PHP checks do not depend on the deployment server.
        bench.prepare_server()
    project, app, url, marker = create(bench)
    row = deploy(bench, app)
    endpoint = verify(bench, app, marker)
    logs(bench, page, url, row)
    remove(bench, project, app, endpoint)


def test_UI_07(bench, page):
    broken = DOCKERFILE + f"\nRUN echo {ERROR} >&2 && exit 1\n"
    project, app, url, marker = create(bench, dockerfile=broken)
    older = deploy(bench, app, expected="failed")
    bench.api("PATCH", f"applications/{app}", 200, {"dockerfile": encoded(DOCKERFILE)})
    newer = deploy(bench, app)
    endpoint = verify(bench, app, marker)
    region = logs(bench, page, url, newer)
    history = page.locator(".deployment-table-row")

    def selected(row):
        uuid = row["deployment_uuid"]
        return history.filter(has=page.locator(f'a[data-select-deployment="{uuid}"]'))

    def verify_selection(row):
        expect(page).to_have_url(BASE + url + "/deployment/" + row["deployment_uuid"])
        expect(page.locator(".deployment-table-row.data-table-row-active")).to_have_count(1)
        expect(selected(row).and_(page.locator(".data-table-row-active"))).to_be_visible()
        toolbar = page.locator("#screen .logs-viewer-toolbar")
        expect(toolbar.get_by_text(row["status"].capitalize(), exact=True)).to_be_visible()
        expect(region.locator("[data-log-line]").first).to_be_attached()
        if row is older:
            expect(region).to_contain_text(ERROR)
        else:
            expect(region).not_to_contain_text(ERROR)

    verify_selection(newer)
    for row in (older, newer, older):
        bench.step = f"Select {row['status']} deployment and match URL, active row and logs"
        selected(row).locator('a[data-select-deployment]:visible:not([aria-hidden="true"])').first.click()
        verify_selection(row)
    bench.step = "Reload the older deployment and check its failure log"
    page.reload()
    verify_selection(older)
    remove(bench, project, app, endpoint)


def test_DEP_02(bench, page):
    project, app, url, marker = create(bench)
    first = deploy(bench, app)
    verify(bench, app, marker)
    bench.step = "Edit production runtime variable"
    page.goto(url + "/environment-variables?env_scope=production")
    page.get_by_role("button", name="TEST_MARKER", exact=True).first.click()
    dialog = page.get_by_role("dialog", name="Edit environment variable")
    value = dialog.get_by_label("Value", exact=True)
    expect(value).to_have_value(marker)
    updated = name()
    value.fill(updated)
    dialog.get_by_role("button", name="Update variable").click()
    expect(dialog).to_be_hidden()
    second = deploy(bench, app)
    check(first["deployment_uuid"] != second["deployment_uuid"], "Reused deployment ID")
    verify(bench, app, updated)
    deploy(bench, app, restart=True)
    remove(bench, project, app, verify(bench, app, updated))


def test_DEP_03(bench, page):
    broken = DOCKERFILE + f"\nRUN echo {ERROR} >&2 && exit 1\n"
    project, app, url, marker = create(bench, dockerfile=broken)
    failed = deploy(bench, app, expected="failed")
    bench.step = "Check deliberate build failure in API and dashboard"
    check(ERROR in (failed.get("logs") or ""), "Expected build error absent from API logs")
    region = logs(bench, page, url, failed)
    bench.step = "Find deliberate build failure in dashboard logs"
    expect(region).to_contain_text(ERROR)
    bench.step = "Repair Dockerfile"
    bench.api("PATCH", f"applications/{app}", 200, {"dockerfile": encoded(DOCKERFILE)})
    deploy(bench, app)
    remove(bench, project, app, verify(bench, app, marker))


def test_DEP_04(bench):
    project, app, _, original = create(bench, dockerfile=DOCKERFILE)
    deploy(bench, app)
    endpoint = verify(bench, app, original)
    live = containers(app)
    route = "applications/" + app
    bench.step = "Start a slow replacement build for a healthy application"
    # Leave time to observe the helper. Cancellation is triggered by state, not a timer.
    slow = DOCKERFILE + "\nRUN sleep 45\n"
    bench.api("PATCH", route, 200, {"dockerfile": encoded(slow)})
    set_marker(bench, app, name())
    revision = queue(bench, app)
    deployment = "deployments/" + revision
    wait_until_active(bench, revision)

    def helper(*flags):
        return docker("ps", *flags, "--filter", f"name=^/{revision}$", "--format", "{{.ID}}")

    bench.step = "Confirm the deployment helper is running before cancelling"
    wait(helper, "a running helper for the active deployment", 90)
    check(bench.api("GET", deployment)["status"] == "in_progress", "Deployment left the active state")
    result = bench.api("POST", deployment + "/cancel", 200, {})
    check(result["deployment_uuid"] == revision and result["status"] == "cancelled-by-user",
          "Active cancellation returned the wrong deployment or status")
    bench.step = "Check helper cleanup and the original live endpoint"
    wait(lambda: not helper("--all"), "removal of the cancelled deployment helper", 60)
    check(containers(app) == live, "Active cancellation replaced the live container")
    response = response_at(endpoint)
    check(response is not None and response.status_code == 200 and response.text == original,
          "The original endpoint stopped serving the live release")

    bench.step = "Deploy a fresh revision after interrupting an active build"
    updated = name()
    bench.api("PATCH", route, 200, {"dockerfile": encoded(DOCKERFILE)})
    set_marker(bench, app, updated)
    recovered = deploy(bench, app)
    check(recovered["deployment_uuid"] != revision, "Reused cancelled revision")
    endpoint = verify(bench, app, updated)
    bench.step = "Check that the interrupted release stayed cancelled"
    check(bench.api("GET", deployment)["status"] == "cancelled-by-user", "Cancelled release resumed")
    check(not helper("--all"), "Cancelled helper reappeared")
    remove(bench, project, app, endpoint)
