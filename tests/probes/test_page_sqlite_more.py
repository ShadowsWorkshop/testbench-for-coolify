"""Open dashboard routes that read saved data outside the main resource pages."""
import json
from urllib.parse import unquote

from playwright.sync_api import expect

from ..bench import check, name
from ..running import host
from .test_page_sqlite import _open, _problem
from .test_storage_backups import _valid_storage


def _place(bench):
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    return project, environment


def _json(bench, page, path, *, canvas_team=None, **query):
    bench.step = f"Read {path.split('?')[0]}"
    headers = {"Accept": "application/json"}
    if canvas_team is not None:
        headers["X-Canvas-Team"] = str(canvas_team)
    response = page.request.get(path, params=query, timeout=8000, max_redirects=0,
                                headers=headers)
    check(response.status == 200, f"Expected HTTP 200, got {response.status}")
    check("application/json" in response.headers.get("content-type", ""), "Expected a JSON response")
    return response.json()


def test_PRSM_09(bench, page):
    """Open the environment and server variable pages with a saved variable in each scope."""
    server = host(bench)
    project, environment = _place(bench)
    scope = f"projects/{project}/environments/{environment}"
    for route in (scope, f"servers/{server}"):
        bench.api("POST", route + "/envs", 201, {"key": "BENCH_PAGE", "value": "saved"})

    env = f"/shared-variables/environments/project/{project}/environment/{environment}"
    paths = [("environment variables", env), ("server variables", f"/shared-variables/server/{server}")]
    failures = []
    for label, path in paths:
        bench.step = f"Open {label}"
        failure = _problem(page, path)
        if failure:
            failures.append(f"{label}: {failure}")
        elif not page.locator("main").get_by_text("BENCH_PAGE", exact=True).count():
            failures.append(f"{label}: the saved variable is missing")
    check(not failures, ", ".join(failures))


def test_PRSM_10(bench, page):
    """Find a saved application in the destination resource list and filter it by name."""
    server = host(bench)
    project, environment = _place(bench)
    destination = bench.api("POST", f"servers/{server}/destinations", 201,
                            {"name": name(), "network": name()})["uuid"]
    label = name()
    bench.api("POST", "applications/dockerimage", 201, {
        "name": label, "project_uuid": project, "environment_uuid": environment,
        "server_uuid": server, "destination_uuid": destination, "docker_registry_image_name": "nginx",
        "docker_registry_image_tag": "1.29.4-alpine", "ports_exposes": "80", "autogenerate_domain": False,
    })
    path = f"/destination/{destination}"
    _open(bench, page, [("destination danger", path + "/danger"), ("destination resources", path + "/resources")])
    bench.step = "Filter the destination resource list"
    search = page.get_by_placeholder("Search resources", exact=True)
    row = page.get_by_text(label, exact=True)
    expect(row).to_be_visible(timeout=5000)
    search.fill("bench-no-such-resource", timeout=5000)
    expect(row).to_be_hidden(timeout=5000)
    search.fill(label.upper(), timeout=5000)
    expect(row).to_be_visible(timeout=5000)


def test_PRSM_11(bench, page):
    """Open the storage pages for a storage used by a saved database backup schedule."""
    server = host(bench)
    project, environment = _place(bench)
    storage, _ = _valid_storage(bench)
    database_name = name()
    destination = bench.api("GET", f"servers/{server}/destinations")[0]["uuid"]
    database = bench.api("POST", "databases/postgresql", 201, {
        "name": database_name, "project_uuid": project, "environment_uuid": environment,
        "server_uuid": server, "destination_uuid": destination, "image": "postgres:15.15-alpine",
    })["uuid"]
    bench.api("POST", f"databases/{database}/backups", 201, {
        "frequency": "0 3 * * *", "enabled": False, "save_s3": True, "s3_storage_uuid": storage,
    })
    path = f"/storages/{storage}"
    _open(bench, page, [("storage", path), ("storage danger", path + "/danger"),
                        ("storage resources", path + "/resources")])
    bench.step = "Find the database in the storage resource list"
    expect(page.locator("main").get_by_text(database_name, exact=True).first).to_be_visible(timeout=5000)


def test_PRSM_12(bench, page):
    """Find saved server, destination, project and environment choices in the search requests."""
    server = host(bench)
    project, environment = _place(bench)
    destination = bench.api("GET", f"servers/{server}/destinations")[0]["uuid"]
    servers = _json(bench, page, "/shell/search/servers")["items"]
    local = [row["id"] for row in servers if row["name"] == "localhost"]
    check(len(local) == 1, "Expected one usable localhost in the search choices")
    for path, uuid, query in (
        ("destinations", destination, {"server": local[0]}),
        ("projects", project, {}),
        ("environments", environment, {"project": project}),
    ):
        rows = _json(bench, page, "/shell/search/" + path, **query)["items"]
        check(any(row["uuid"] == uuid for row in rows), f"The saved choice is missing from {path}")


def test_PRSM_13(bench, page):
    """Open the local server danger and transfer pages and read its live status."""
    server = host(bench)
    path = f"/server/{server}"
    _open(bench, page, [("server danger", path + "/danger"), ("server transfer", path + "/transfer")])
    status = _json(bench, page, f"/servers/layout/{server}/status")
    check(isinstance(status, dict) and status, "The server status has no data")


def _write(bench, page, method, path, data=None, *, canvas_team=None):
    if page.url == "about:blank":
        page.goto("/", timeout=10000)
    cookies = {cookie["name"]: cookie["value"] for cookie in page.context.cookies([page.url])}
    token = cookies.get("XSRF-TOKEN-HTTP") or cookies.get("XSRF-TOKEN")
    check(token, "The dashboard CSRF cookie is missing")
    bench.step = f"Send {method} to {path}"
    headers = {"X-XSRF-TOKEN": unquote(token), "Accept": "application/json", "Referer": page.url}
    if canvas_team is not None:
        headers["X-Canvas-Team"] = str(canvas_team)
    response = page.request.fetch(path, method=method, data=data, timeout=10000, max_redirects=0,
                                  headers=headers)
    check(response.status in (200, 201, 204, 302, 303), f"Dashboard write returned HTTP {response.status}")


def _save_variable(bench, page, web, api):
    key = name().replace("-", "_").upper()
    _write(bench, page, "POST", web, {"key": key, "value": "saved", "is_multiline": False, "is_literal": True})
    rows = [row for row in bench.api("GET", api) if row["key"] == key]
    check(len(rows) == 1 and rows[0].get("value") == "saved", "The dashboard did not save the variable")


def test_PRSM_14(bench, page):
    """Save a team variable through the dashboard and read it back."""
    _save_variable(bench, page, "/shared-variables/team", "team/envs")


def test_PRSM_15(bench, page):
    """Save a project variable through the dashboard and read it back."""
    project = bench.project()
    _save_variable(bench, page, f"/shared-variables/project/{project}", f"projects/{project}/envs")


def test_PRSM_16(bench, page):
    """Save an environment variable through the dashboard and read it back."""
    project, env = _place(bench)
    _save_variable(bench, page, f"/shared-variables/environments/project/{project}/environment/{env}",
                   f"projects/{project}/environments/{env}/envs")


def test_PRSM_17(bench, page):
    """Save a server variable through the dashboard and read it back."""
    server = host(bench)
    _save_variable(bench, page, f"/shared-variables/server/{server}", f"servers/{server}/envs")


def test_PRSM_18(bench, page):
    """Rename an environment through its dashboard edit action and read it back."""
    project, env = _place(bench)
    label = name()
    _write(bench, page, "POST", f"/project/{project}/environment/{env}/edit",
           {"name": label, "description": "Saved in the dashboard"})
    saved = bench.api("GET", f"projects/{project}/{env}")
    check(saved.get("name") == label and saved.get("description") == "Saved in the dashboard",
          "The environment edit did not persist")


def test_PRSM_19(bench, page):
    """Delete a saved tag through the dashboard and check the tag list."""
    label = name()
    keep = name()
    for tag in (label, keep):
        bench.api("POST", "tags", 201, {"name": tag})
    _write(bench, page, "DELETE", f"/tags/{label}")
    names = {row["name"] for row in bench.api("GET", "tags")}
    check(label not in names and keep in names, "The dashboard did not delete only the chosen tag")


def test_PRSM_20(bench, page):
    """Save a starred server menu item and check it after a fresh page load."""
    page.goto("/profile", timeout=10000)
    stars = page.locator("#starred-menu-items")
    previous = json.loads(stars.text_content(timeout=5000))
    item = "server.resources"
    original = previous.get("server", []) if isinstance(previous, dict) else []
    changed = [entry for entry in original if entry != item] if item in original else original + [item]
    try:
        _write(bench, page, "PUT", "/profile/starred-menu-items", {"menu": "server", "items": changed})
        page.reload(timeout=10000)
        saved = json.loads(stars.text_content(timeout=5000))
        check(saved["server"] == changed, "The reload did not show the saved starred items")
    finally:
        _write(bench, page, "PUT", "/profile/starred-menu-items", {"menu": "server", "items": original})


def test_PRSM_21(bench, page):
    """Patch a stopped application through the canvas API and read the saved description."""
    server = host(bench)
    project, env = _place(bench)
    destination = bench.api("GET", f"servers/{server}/destinations")[0]["uuid"]
    app = bench.api("POST", "applications/dockerimage", 201, {
        "name": name(), "project_uuid": project, "environment_uuid": env, "server_uuid": server,
        "destination_uuid": destination, "docker_registry_image_name": "nginx",
        "docker_registry_image_tag": "1.29.4-alpine", "ports_exposes": "80", "autogenerate_domain": False,
    })["uuid"]
    description = name()
    team = bench.api("GET", "teams/current")["id"]
    _write(bench, page, "PATCH", f"/canvas/api/applications/{app}", {"description": description}, canvas_team=team)
    check(bench.api("GET", f"applications/{app}")["description"] == description,
          "The canvas edit did not save the description")


def test_PRSM_22(bench, page):
    """Load the server Sentinel logs page and its status request."""
    server = host(bench)
    _open(bench, page, [("Sentinel logs", f"/server/{server}/sentinel/logs")])
    check(_json(bench, page, f"/servers/sentinel-status/{server}"), "The Sentinel status is empty")


def test_PRSM_23(bench, page):
    """Load the project variable canvas with a saved project variable."""
    project = bench.project()
    bench.api("POST", f"projects/{project}/envs", 201, {"key": "BENCH_CANVAS", "value": "saved"})
    path = f"/shared-variables/project/{project}/canvas"
    _open(bench, page, [("project variable canvas", path)])
    team = bench.api("GET", "teams/current")["id"]
    graph = _json(bench, page, f"/canvas/api/shared-variables/project/{project}/canvas", canvas_team=team)
    check("BENCH_CANVAS" in json.dumps(graph), "The project variable is missing from the canvas")
