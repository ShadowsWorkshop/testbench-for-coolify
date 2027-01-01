"""Open dashboard routes that read saved data outside the main resource pages."""
from playwright.sync_api import expect

from ..bench import check, name
from ..running import host
from .test_page_sqlite import _open, _problem
from .test_storage_backups import _valid_storage


def _place(bench):
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    return project, environment


def _json(bench, page, path, **query):
    bench.step = f"Read {path.split('?')[0]}"
    response = page.request.get(path, params=query, timeout=8000, max_redirects=0,
                                headers={"Accept": "application/json"})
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
    expect(row).to_have_count(0, timeout=5000)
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
