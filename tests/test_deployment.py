import base64
import ipaddress
from pathlib import Path

import httpx
from playwright.sync_api import expect

from .bench import check, docker, name, wait

DOCKERFILE = Path("fixtures/Dockerfile").read_text()
ERROR = "TESTBENCH_EXPECTED_BUILD_ERROR"


def encoded(text):
    return base64.b64encode(text.encode()).decode()


def create(bench, broken=False):
    project = bench.project()
    bench.step = "Register fixture and runtime variable"
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    data = dict(project_uuid=project, environment_uuid=env, server_uuid=bench.server,
                name=name(), autogenerate_domain=False)
    if broken:
        kind = "dockerfile"
        data["dockerfile"] = encoded(DOCKERFILE + f"\nRUN echo {ERROR} >&2 && exit 1\n")
    else:
        kind = "dockerimage"
        data.update(docker_registry_image_name="localhost:5000/testbench",
                    docker_registry_image_tag="1", ports_exposes="8080")
    app = bench.api("POST", "applications/" + kind, 201, data)["uuid"]
    marker = name()
    bench.api("POST", f"applications/{app}/envs", 201,
              dict(key="TEST_MARKER", value=marker, is_runtime=True, is_buildtime=False))
    url = f"/project/{project}/environment/{env}/application/{app}"
    return project, app, url, marker


def deploy(bench, app, expected="finished", restart=False):
    bench.step = "Restart application" if restart else "Queue deployment"
    if restart:
        result = bench.api("POST", f"applications/{app}/restart", 200, {})
    else:
        queued = bench.api("POST", "deploy", 200, {"uuid": app})["deployments"]
        check(len(queued) == 1 and queued[0]["resource_uuid"] == app, "Wrong deployment target")
        result = queued[0]
    uuid = result["deployment_uuid"]
    check(uuid, "No deployment UUID")

    def finished():
        row = bench.api("GET", "deployments/" + uuid)
        status = row["status"]
        check(row["deployment_uuid"] == uuid, "Mismatched deployment UUID")
        if status in ("queued", "in_progress"):
            bench.step = f"Wait for {expected}, last state {status}"
            return None
        check(status == expected, f"Expected deployment {expected}, got {status}")
        return row

    return wait(finished, "terminal deployment state", 300)


def logs(page, url, row):
    page.goto(url + "/deployment/" + row["deployment_uuid"])
    region = page.get_by_role("region", name="Deployment logs")
    expect(region.locator("[data-log-line]").first).to_be_attached()
    # The deployment history filter also contains a hidden "Failed" option.
    toolbar = page.locator("#screen .logs-viewer-toolbar")
    expect(toolbar.get_by_text(row["status"].capitalize(), exact=True)).to_be_visible()
    return region


def containers(app, all_states=False):
    args = ["ps", "--filter", f"name=^/{app}-", "--format", "{{.ID}}"]
    if all_states:
        args.append("--all")
    return docker(*args).splitlines()


def response_at(url):
    try:
        return httpx.get(url, timeout=2, trust_env=False)
    except httpx.TransportError:
        return None


def verify(bench, app, marker):
    bench.step = "Check HTTP 200 and current deployment marker"

    def probe():
        ids = containers(app)
        if len(ids) != 1:
            return None
        address = docker("inspect", "-f", "{{.NetworkSettings.Networks.coolify.IPAddress}}", ids[0])
        url = f"http://{ipaddress.IPv4Address(address)}:8080/"
        response = response_at(url)
        if response is not None and response.status_code == 200 and response.text == marker:
            return url
        return None

    return wait(probe, "one running container serving this marker")


def remove(bench, project, app, endpoint):
    bench.step = "Delete fixture and confirm container and endpoint removal"
    bench.api("DELETE", f"applications/{app}")
    wait(lambda: not containers(app, all_states=True), "container removal", 90)
    check(response_at(endpoint) is None, "Endpoint still responds after removal")
    bench.api("DELETE", f"projects/{project}")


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
