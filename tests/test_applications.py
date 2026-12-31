import re
from urllib.parse import urlsplit

from playwright.sync_api import expect

from .bench import check, name
from .deployment import (containers, create, deploy, queue, remove, set_marker, verify,
                         wait_for_deployment, wait_until_active)


def test_APP_01(bench, page):
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    base = f"/project/{project}/environment/{env}"
    bench.step = "Open the Docker Image form"
    page.goto(base + "/new")
    page.get_by_role("button", name="Configure Docker Image", exact=True).click()
    image = page.get_by_label("Image name", exact=True)
    tag = page.get_by_label("Tag", exact=True)
    digest = page.get_by_label("SHA256 digest", exact=True)
    submit = page.get_by_role("button", name="Create application", exact=True)
    bench.step = "Reject a tag and digest without creating an application"
    repository = "localhost:5000/testbench"
    image.fill(repository)
    tag.fill("1")
    digest.fill("a" * 64)
    submit.click()
    expect(page.get_by_text("Provide either a tag or SHA256 digest, not both.", exact=True).first).to_be_visible()
    listing = f"applications?project_uuid={project}"
    check(not bench.api("GET", listing), "Invalid form created an application")

    bench.step = "Paste a full reference with a registry port and check the parsed image"
    digest.fill("")
    tag.fill("")
    image.fill(repository + ":1")
    submit.click()
    page.wait_for_url(re.compile(re.escape(base) + r"/application/[^/?#]+"))
    app = urlsplit(page.url).path.split("/application/")[1].split("/")[0]
    check([r["uuid"] for r in bench.api("GET", listing)] == [app], "Expected exactly one application")
    row = bench.api("GET", "applications/" + app)
    check(row["build_pack"] == "dockerimage" and row["docker_registry_image_name"] == repository
          and row["docker_registry_image_tag"] == "1", "Saved image name or tag differs from pasted reference")
    bench.api("DELETE", "applications/" + app)
    bench.api("DELETE", "projects/" + project)


def test_APP_06(bench):
    project, app, _, original = create(bench)
    deploy(bench, app)
    verify(bench, app, original)
    live = containers(app)
    set_marker(bench, app, name())
    other, blocker, _, marker = create(bench)

    bench.step = "Limit the server to one simultaneous deployment"
    server = "servers/" + bench.server
    slots = bench.api("GET", server)["settings"]["concurrent_builds"]
    bench.api("PATCH", server, 201, {"concurrent_builds": 1})
    try:
        check(bench.api("GET", server)["settings"]["concurrent_builds"] == 1,
              "Server did not apply the one-slot limit")
        running = queue(bench, blocker)
        wait_until_active(bench, running)
        waiting = queue(bench, app)
        bench.step = "Cancel only the queued revision"
        route = "deployments/" + waiting
        check(bench.api("GET", route)["status"] == "queued", "Second deployment did not wait")
        result = bench.api("POST", route + "/cancel", 200, {})
        check(result["deployment_uuid"] == waiting and result["status"] == "cancelled-by-user",
              "Unexpected cancellation response")
        wait_for_deployment(bench, running)
        blocker_url = verify(bench, blocker, marker)
        bench.step = "Check that the original container survived cancellation"
        check(bench.api("GET", route)["status"] == "cancelled-by-user", "Cancellation did not persist")
        check(containers(app) == live, "Cancelled deployment replaced the live container")
        verify(bench, app, original)

        bench.step = "Deploy a fresh revision after cancellation"
        updated = name()
        set_marker(bench, app, updated)
        next_row = deploy(bench, app)
        check(next_row["deployment_uuid"] != waiting, "Reused the cancelled deployment ID")
        endpoint = verify(bench, app, updated)
        check(bench.api("GET", route)["status"] == "cancelled-by-user", "Cancelled revision resumed")
    finally:
        bench.api("PATCH", server, 201, {"concurrent_builds": slots})
    remove(bench, project, app, endpoint)
    remove(bench, other, blocker, blocker_url)


def shared_app(bench):
    project, app, _, _ = create(bench)
    bench.step = "Reference a project variable from the production application"
    value = name()
    route = f"projects/{project}/envs"
    variable = bench.api("POST", route, 201, {"key": "BENCH_VALUE", "value": value})
    set_marker(bench, app, "{{project.BENCH_VALUE}}")
    return project, app, f"{route}/{variable['id']}", value


def test_APP_08(bench):
    project, app, variable, original = shared_app(bench)
    other, control, _, independent = shared_app(bench)

    def deploy_pair(value, control_value):
        first = queue(bench, app)
        second = queue(bench, control)
        wait_for_deployment(bench, first)
        wait_for_deployment(bench, second)
        return verify(bench, app, value), verify(bench, control, control_value)

    deploy_pair(original, independent)

    bench.step = "Change the shared value in only the first project"
    updated = name()
    bench.api("PATCH", variable, 200, {"value": updated})
    # A new prefix proves the control read the variable again after the change.
    set_marker(bench, control, "again-{{project.BENCH_VALUE}}")
    endpoint, control_url = deploy_pair(updated, "again-" + independent)
    remove(bench, project, app, endpoint)
    remove(bench, other, control, control_url)
