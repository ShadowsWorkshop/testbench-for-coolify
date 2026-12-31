from ..bench import check, name
from ..deployment import create, wait_for_deployment
from ..running import host


def test_PRSR_01(bench):
    """Keep the name of an environment when a rename sends null."""
    project = f"projects/{bench.project()}/"
    route = project + "environments/"
    bench.step = "Create an environment"
    original = name()
    uuid = bench.api("POST", route.rstrip("/"), 201, {"name": original})["uuid"]
    bench.step = "Rename the environment to null"
    # Coolify ignores a null name, so both answers are correct.
    response = bench.http.request("PATCH", route + uuid, json={"name": None})
    check(response.status_code in (200, 422), f"Expected HTTP 200 or 422, got {response.status_code}")
    bench.step = "Check the environment name"
    check(bench.api("GET", project + uuid)["name"] == original, "The environment name changed")


def test_PRSR_02(bench):
    """Reject a Sentinel push interval above the 32-bit limit without a server error."""
    route = f"servers/{host(bench)}/sentinel"
    bench.step = "Save a push interval above the 32-bit limit"
    response = bench.http.request("PATCH", route, json={"sentinel_push_interval_seconds": 2147483648})
    check(response.status_code == 422, f"Expected HTTP 422, got {response.status_code}")


def test_PRSR_03(bench):
    """Refuse a tag with a comma or deploy its resource by that tag."""
    host(bench)
    _, app, _, _ = create(bench)
    tag = name() + "," + name()
    bench.step = "Attach a tag that contains a comma"
    response = bench.http.post(f"applications/{app}/tags", json={"tag_name": tag})
    check(response.status_code in (201, 422), f"Expected HTTP 201 or 422, got {response.status_code}")
    if response.status_code == 422:
        return
    bench.step = "Deploy by the accepted tag"
    response = bench.http.post("deploy", json={"tag": tag})
    check(response.status_code == 200, f"Deploy by the accepted tag got HTTP {response.status_code}")
    rows = [row for row in response.json().get("details") or [] if row["resource_uuid"] == app]
    check(rows, "The tagged application was not deployed")
    wait_for_deployment(bench, rows[0]["deployment_uuid"])
