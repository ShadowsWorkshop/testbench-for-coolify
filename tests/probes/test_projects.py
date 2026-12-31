import base64

from ..bench import check, name, token


def _payload(bench, **fields):
    project = bench.project()
    bench.step = "Find the localhost server"
    server = next(s["uuid"] for s in bench.api("GET", "servers") if s["name"] == "localhost")
    return dict(project_uuid=project, environment_name="production", server_uuid=server, name=name()) | fields


def _app(bench):
    data = _payload(bench, docker_registry_image_name="localhost:5000/testbench",
                    docker_registry_image_tag="1", ports_exposes="8080", autogenerate_domain=False)
    bench.step = "Create a stopped Docker image application"
    return "applications/" + bench.api("POST", "applications/dockerimage", 201, data)["uuid"]


def _environment(bench, environment_name):
    route = f"projects/{bench.project()}"
    bench.step = "Create an environment"
    bench.api("POST", route + "/environments", 201, {"name": environment_name})
    return route


def test_PPRJ_01(bench):
    """List a KeyDB database in the details of its environment."""
    data = _payload(bench, instant_deploy=False)
    bench.step = "Create a stopped KeyDB database"
    uuid = bench.api("POST", "databases/keydb", 201, data)["uuid"]
    bench.step = "Read the environment of the database"
    environment = bench.api("GET", f"projects/{data['project_uuid']}/production")
    check(any(row.get("uuid") == uuid for rows in environment.values() if isinstance(rows, list) for row in rows),
          "The KeyDB database is missing from the environment details")


def test_PPRJ_02(bench):
    """Report a conflict for a new environment whose name differs only in letter case."""
    route = f"projects/{bench.project()}/environments"
    bench.step = "Create Production next to the default production environment"
    bench.api("POST", route, 409, {"name": "Production"})


def test_PPRJ_03(bench):
    """Report a conflict for an environment rename that differs only in letter case."""
    original = name()
    route = _environment(bench, original)
    bench.step = "Rename the environment to Production"
    bench.api("PATCH", f"{route}/environments/{original}", 409, {"name": "Production"})


def test_PPRJ_04(bench):
    """Find an environment by the name that was used to create it."""
    created = "Staging-" + name()
    route = _environment(bench, created)
    bench.step = "Read the environment by the name as it was typed"
    bench.api("GET", f"{route}/{created}")


def test_PPRJ_05(bench):
    """Keep a watch path of zero."""
    data = _payload(bench, git_repository="https://git.example.invalid/bench/repo.git", git_branch="main",
                    build_pack="nixpacks", ports_exposes="3000", autogenerate_domain=False)
    bench.step = "Create a stopped application from a public repository"
    route = "applications/" + bench.api("POST", "applications/public", 201, data)["uuid"]
    bench.step = "Save a watch path"
    bench.api("PATCH", route, 200, {"watch_paths": "src/**"})
    bench.step = "Change the watch path to 0"
    bench.api("PATCH", route, 200, {"watch_paths": "0"})
    check(bench.api("GET", route).get("watch_paths") == "0", "Watch path 0 was not saved")


def test_PPRJ_06(bench):
    """Keep a network alias of zero next to another alias."""
    route = _app(bench)
    bench.step = "Save the network aliases api and 0"
    bench.api("PATCH", route, 200, {"custom_network_aliases": "api,0"})
    check(bench.api("GET", route).get("custom_network_aliases") == "api,0", "Network alias 0 was not saved")


def test_PPRJ_07(bench):
    """Open a Docker image preview with the image tag zero."""
    route = _app(bench)
    bench.step = "Get a token that can open previews"
    bearer = token("deploy")
    bench.step = "Create a preview with tag 0 and no deployment"
    result = bench.api("POST", route + "/previews", 201,
                       {"pull_request_id": 7, "docker_tag": "0", "instant_deploy": False}, bearer=bearer)
    check(result["preview"].get("docker_registry_image_tag") == "0", "Preview tag 0 was not saved")


def test_PPRJ_08(bench):
    """Answer a fractional health check interval without a server error."""
    route = _app(bench)
    bench.step = "Save a health check interval of 1.5 seconds"
    response = bench.http.request("PATCH", route, json={"health_check_interval": 1.5})
    check(response.status_code in (200, 422), f"Expected HTTP 200 or 422, got {response.status_code}")


def test_PPRJ_09(bench):
    """Filter applications by a tag name in the letter case that was used to add it."""
    route = _app(bench)
    tag = "Release-" + name()
    bench.step = "Add a tag with a capital letter"
    bench.api("POST", route + "/tags", 201, {"tag_name": tag})
    bench.step = "List the applications with this tag"
    response = bench.http.get("applications", params={"tag": tag})
    check(response.status_code == 200, f"Expected HTTP 200, got {response.status_code}")
    check(any("applications/" + row["uuid"] == route for row in response.json()),
          "The tagged application is missing from the filtered list")


def test_PPRJ_10(bench):
    """Clear custom labels with null."""
    route = _app(bench)
    bench.step = "Save a custom label"
    bench.api("PATCH", route, 200, {"custom_labels": base64.b64encode(b"bench.label=1").decode()})
    bench.step = "Clear the custom labels"
    bench.api("PATCH", route, 200, {"custom_labels": None})


def test_PPRJ_11(bench):
    """Keep the name zero for a new destination."""
    if bench.php:
        bench.prepare_server()
    bench.step = "Find the localhost server"
    server = next(s["uuid"] for s in bench.api("GET", "servers") if s["name"] == "localhost")
    bench.step = "Create a destination named 0"
    row = bench.api("POST", f"servers/{server}/destinations", 201, {"name": "0", "network": name()})
    try:
        check(row.get("name") == "0", "Destination name 0 was not saved")
    finally:
        # A second destination on localhost would break later cases that create resources there.
        bench.step = "Delete the new destination"
        bench.api("DELETE", "destinations/" + row["uuid"])
