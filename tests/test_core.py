import re

import httpx
from playwright.sync_api import expect

from .bench import BASE, check, name, token


def test_CORE_01(bench, page):
    bench.step = "Check dashboard and current team after reload"
    expect(page).to_have_url(BASE + "/")
    page.goto("/projects")
    page.reload()
    expect(page.get_by_title("Switch team").filter(visible=True)).to_contain_text(bench.team)
    bench.step = "Sign out and revisit protected projects"
    page.get_by_role("button", name=re.compile("^Account menu for ")).filter(visible=True).click()
    page.get_by_role("button", name="Log out").click()
    page.wait_for_url("**/login")
    page.goto("/projects")
    expect(page).to_have_url(re.compile(r"/login(?:\?.*)?$"))


def new_project(page):
    page.goto("/projects")
    page.get_by_role("button", name="New project", exact=True).click()
    dialog = page.get_by_role("dialog", name="New Project", exact=True)
    return dialog.get_by_label("Name", exact=True), dialog.get_by_role("button", name="Create project")


def created(page):
    page.wait_for_url(re.compile(r"/project/[^/]+/environment/[^/]+"))
    return page.url.split("/project/")[1].split("/")[0]


def test_CORE_02(bench, page):
    bench.step = "Create project through dashboard"
    original, renamed = name(), name()
    field, submit = new_project(page)
    field.fill(original)
    submit.click()
    project = created(page)
    rows = [p["uuid"] for p in bench.api("GET", "projects") if p["name"] == original]
    check(rows == [project], f"Expected one matching API project, found {len(rows)}")
    bench.step = "Rename via API and find project in dashboard"
    bench.api("PATCH", f"projects/{project}", 201, {"name": renamed})
    page.goto("/projects")
    main = page.get_by_role("main")
    main.get_by_placeholder("Search projects", exact=True).fill(renamed)
    expect(main.get_by_role("link", name="Open " + renamed, exact=True)).to_be_visible()
    bench.step = "Delete project and check API list"
    page.goto(f"/project/{project}/edit")
    page.get_by_role("button", name="Delete Project", exact=True).click()
    dialog = page.get_by_role("dialog", name="Confirm Project Deletion?", exact=True)
    confirm = dialog.get_by_role("button", name="Permanently Delete")
    confirm.wait_for()
    field = dialog.get_by_label("Project Name", exact=True)
    if field.count():
        field.fill(renamed)
    confirm.click()
    page.wait_for_url("**/projects")
    check(all(p["uuid"] != project for p in bench.api("GET", "projects")), "Deleted project remains")


def test_CORE_03(bench):
    route = "projects/" + bench.project()
    envs = route + "/environments"
    bench.step = "Check production environment and add staging"
    initial = bench.api("GET", envs)
    check([e["name"] for e in initial] == ["production"], "Expected one production environment")
    uuid = bench.api("POST", envs, 201, {"name": "Staging"})["uuid"]
    for key in ("staging", uuid):
        check(bench.api("GET", route + "/" + key)["uuid"] == uuid, "Environment lookup mismatch")
    bench.step = "Rename and remove staging"
    bench.api("PATCH", envs + "/" + uuid, 200, {"name": "preview"})
    check(bench.api("GET", route + "/preview")["uuid"] == uuid, "UUID changed on rename")
    bench.api("DELETE", envs + "/" + uuid)
    check(bench.api("GET", envs) == initial, "Environment list did not return to original state")
    bench.api("DELETE", route)


def test_GO_07(bench):
    project = "projects/" + bench.project()
    envs = project + "/environments"
    bench.step = "Give an older environment the UUID of a newer one as its name"
    older = bench.api("POST", envs, 201, {"name": "alias"})["uuid"]
    newer = bench.api("POST", envs, 201, {"name": "staging"})["uuid"]
    bench.api("PATCH", f"{envs}/{older}", 200, {"name": newer})
    check(bench.api("GET", f"{project}/{older}")["name"] == newer, "Name collision was not stored")

    bench.step = "Resolve and rename the UUID match ahead of the name match"
    check(bench.api("GET", f"{project}/{newer}")["uuid"] == newer, "Name shadowed the UUID")
    bench.api("PATCH", f"{envs}/{newer}", 200, {"name": "preview"})
    check(bench.api("GET", project + "/preview")["uuid"] == newer, "Renamed the wrong environment")
    check(bench.api("GET", f"{project}/{older}")["name"] == newer, "Alias changed unexpectedly")

    bench.step = "Check name lookup after deleting the UUID match"
    bench.api("DELETE", f"{envs}/{newer}")
    check(bench.api("GET", f"{project}/{newer}")["uuid"] == older, "Name lookup did not recover")
    bench.api("DELETE", project)


def test_CORE_04(bench, page):
    bench.step = "Check required project name"
    initial = len(bench.api("GET", "projects"))
    field, submit = new_project(page)
    submit.click()
    check(field.evaluate("el => el.validity.valueMissing"), "Empty project name accepted")
    check(len(bench.api("GET", "projects")) == initial, "Blank form created a project")
    field.fill(name())
    submit.click()
    project = created(page)
    bench.step = "Check API validation after correcting form"
    errors = bench.api("POST", "projects", 422, {"description": "Missing name"})
    check("name" in errors["errors"], "Expected a name validation error")
    check(len(bench.api("GET", "projects")) == initial + 1, "Unexpected project count")
    bench.api("DELETE", "projects/" + project)


def test_CORE_05(bench):
    bench.step = "Check anonymous version request"
    response = httpx.get(BASE + "/api/v1/version", trust_env=False)
    check(response.status_code == 401, f"Expected HTTP 401, got {response.status_code}")
    project = bench.project()
    path = "projects/" + project
    bench.step = "Verify read-only project access"
    reader = token("read")
    before = next(p for p in bench.api("GET", "projects", bearer=reader) if p["uuid"] == project)
    bench.api("PATCH", path, 403, {"name": name()}, bearer=reader)
    check(bench.api("GET", path)["name"] == before["name"], "Refused write changed project")
    bench.api("DELETE", path)
