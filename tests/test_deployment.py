from playwright.sync_api import expect

from .bench import check, name
from .deployment import DOCKERFILE, ERROR, create, deploy, encoded, remove, verify


def logs(page, url, row):
    page.goto(url + "/deployment/" + row["deployment_uuid"])
    region = page.get_by_role("region", name="Deployment logs")
    expect(region.locator("[data-log-line]").first).to_be_attached()
    # The deployment history filter also contains a hidden "Failed" option.
    toolbar = page.locator("#screen .logs-viewer-toolbar")
    expect(toolbar.get_by_text(row["status"].capitalize(), exact=True)).to_be_visible()
    return region


def test_DEP_01(bench, page):
    project, app, url, marker = create(bench)
    row = deploy(bench, app)
    bench.step = "Check dashboard deployment and logs"
    logs(page, url, row)
    remove(bench, project, app, verify(bench, app, marker))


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
    project, app, url, marker = create(bench, broken=True)
    failed = deploy(bench, app, expected="failed")
    bench.step = "Check deliberate build failure in API and dashboard"
    check(ERROR in (failed.get("logs") or ""), "Expected build error absent from API logs")
    expect(logs(page, url, failed)).to_contain_text(ERROR)
    bench.step = "Repair Dockerfile"
    bench.api("PATCH", f"applications/{app}", 200, {"dockerfile": encoded(DOCKERFILE)})
    deploy(bench, app)
    remove(bench, project, app, verify(bench, app, marker))
