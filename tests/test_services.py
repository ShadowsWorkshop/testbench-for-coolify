import re
from urllib.parse import urlsplit

from .bench import check, docker, name
from .workloads import healthy, postgres, remove, service_action, service_http


def heartbeat(bench, service, previous=None):
    bench.step = "Check Umami database health and application heartbeat"
    started = healthy("postgresql-" + service, previous)
    service_http(service, "umami", 3000, "/api/heartbeat")
    return started


def delete_umami(bench, project, service):
    db = "postgresql-" + service
    volumes = docker("container", "inspect", "-f",
                     '{{range .Mounts}}{{if eq .Type "volume"}}{{println .Name}}{{end}}{{end}}',
                     db).splitlines()
    check(volumes, "Umami database has no persistent volume")
    remove(bench, project, "services/" + service, [db, "umami-" + service], volumes)


def test_SVC_01(bench, page):
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    bench.step = "Select Umami in the one-click service catalog"
    base = f"/project/{project}/environment/{env}"
    page.goto(base + "/new")
    page.get_by_placeholder("Search resources", exact=True).fill("umami")
    page.get_by_role("button", name=re.compile("^Configure Umami$", re.I)).click()
    page.wait_for_url(re.compile(base + r"/service/[^/?#]+"), timeout=45000)
    service = urlsplit(page.url).path.split("/service/")[1].split("/")[0]
    service_action(bench, service, "start")
    heartbeat(bench, service)
    delete_umami(bench, project, service)


def test_SVC_02(bench):
    project = bench.project()
    bench.step = "Create Umami and check the service components"
    data = dict(project_uuid=project, environment_name="production", server_uuid=bench.server,
                name=name(), type="umami")
    service = bench.api("POST", "services", 201, data)["uuid"]
    route = "services/" + service
    for kind, expected in (("applications", "umami"), ("databases", "postgresql")):
        parts = bench.api("GET", f"{route}/{kind}")
        check([p["name"] for p in parts] == [expected], f"Expected {expected} in service {kind}")
    service_action(bench, service, "start")
    started = heartbeat(bench, service)
    bench.step = "Write a marker in Umami's PostgreSQL database"
    db = "postgresql-" + service
    marker = name()
    postgres(db, "CREATE TABLE testbench_marker (value VARCHAR(64) NOT NULL)")
    postgres(db, f"INSERT INTO testbench_marker VALUES ('{marker}')")
    service_action(bench, service, "restart")
    heartbeat(bench, service, previous=started)
    bench.step = "Verify Umami data after restart"
    check(postgres(db, "SELECT value FROM testbench_marker") == marker, "Umami lost the marker")
    delete_umami(bench, project, service)
