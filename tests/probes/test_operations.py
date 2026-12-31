import httpx

from ..bench import check, name
from ..deployment import create, wait_for_deployment
from ..running import host, running


def _tag(bench, route, tag):
    bench.step = "Attach the tag"
    bench.api("POST", route + "/tags", 201, {"tag_name": tag})


def _application(bench, tag):
    _, app, _, _ = create(bench)
    _tag(bench, "applications/" + app, tag)
    return app


def _deploy_tags(bench, tags):
    bench.step = "Deploy by tag"
    try:
        response = bench.http.post("deploy", json={"tag": tags})
    except httpx.TransportError:
        check(False, "The deploy request got no reply")
    check(response.status_code == 200, f"Deploy by tag expected HTTP 200, got {response.status_code}")
    return {row["resource_uuid"]: row for row in response.json().get("details") or []}


def test_PROP_01(bench):
    """Start a tagged database when its tag is deployed."""
    server = host(bench)
    project = bench.project()
    bench.step = "Create a stopped database"
    database = bench.api("POST", "databases/redis", 201, dict(
        project_uuid=project, environment_name="production", server_uuid=server, name=name(),
        image="redis:7.4.7-alpine", instant_deploy=False))["uuid"]
    tag = name()
    _tag(bench, "databases/" + database, tag)
    _deploy_tags(bench, tag)
    running(bench, database)


def test_PROP_02(bench):
    """Deploy by a tag name written with the capital letters used to create it."""
    host(bench)
    tag = "Release-" + name()
    app = _application(bench, tag)
    details = _deploy_tags(bench, tag)
    check(app in details, "The tagged application was not deployed")
    wait_for_deployment(bench, details[app]["deployment_uuid"])


def test_PROP_03(bench):
    """Deploy every tag of a comma separated list with a space after the comma."""
    host(bench)
    first, second = name(), name()
    apps = [_application(bench, first), _application(bench, second)]
    details = _deploy_tags(bench, f"{first}, {second}")
    for app in apps:
        if app in details:
            wait_for_deployment(bench, details[app]["deployment_uuid"])
    check(all(app in details for app in apps), "A tag after a comma and a space was skipped")
