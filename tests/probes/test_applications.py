import re

from ..bench import check, name


def _payload(bench, **fields):
    project = bench.project()
    bench.step = "Find the localhost server"
    server = next(s["uuid"] for s in bench.api("GET", "servers") if s["name"] == "localhost")
    return dict(project_uuid=project, environment_name="production", server_uuid=server, name=name(),
                docker_registry_image_name="localhost:5000/testbench", docker_registry_image_tag="1",
                ports_exposes="8080", autogenerate_domain=False) | fields


def _app(bench, **fields):
    data = _payload(bench, **fields)
    bench.step = "Create a stopped Docker image application"
    return "applications/" + bench.api("POST", "applications/dockerimage", 201, data)["uuid"]


def _setting(row, key):
    # Settings can be nested or at the top level.
    source = row if key in row else row.get("settings") or {}
    check(key in source, f"Expected {key} in the application response, field missing")
    return source[key]


def _reject_list(bench, field):
    """A string field sent as a JSON list must return a validation error."""
    route = _app(bench)
    before = bench.api("GET", route)["name"]
    bench.step = f"Send {field} as a list with a new name"
    bench.api("PATCH", route, 422, {field: ["80"], "name": name()})
    bench.step = "Check that the rejected edit changed nothing"
    check(bench.api("GET", route)["name"] == before, "The rejected edit changed the application name")


def test_PAPP_01(bench):
    """Keep a numeric network alias."""
    route = _app(bench)
    bench.step = "Save the network alias 2024"
    bench.api("PATCH", route, 200, {"custom_network_aliases": "2024"})
    check(bench.api("GET", route).get("custom_network_aliases") == "2024", "Network alias 2024 was not saved")


def test_PAPP_02(bench):
    """Keep a list of numeric and text network aliases."""
    route = _app(bench)
    bench.step = "Save two network aliases"
    bench.api("PATCH", route, 200, {"custom_network_aliases": "2024,api"})
    check(bench.api("GET", route).get("custom_network_aliases") == "2024,api", "The network aliases changed")


def test_PAPP_03(bench):
    """Keep a container name prefix of zero."""
    route = _app(bench)
    bench.step = "Save the container name prefix 0"
    bench.api("PATCH", route, 200, {"custom_container_name_prefix": "0"})
    check(_setting(bench.api("GET", route), "custom_container_name_prefix") == "0",
          "Container name prefix 0 was not saved")


def test_PAPP_04(bench):
    """Handle an image name that already has a tag when another tag is sent."""
    data = _payload(bench, docker_registry_image_name="localhost:5000/testbench:1.27",
                    docker_registry_image_tag="1.28")
    bench.step = "Send one tag in the image name and another in the tag field"
    response = bench.http.request("POST", "applications/dockerimage", json=data)
    check(response.status_code in (201, 422), f"Expected HTTP 201 or 422, got {response.status_code}")
    if response.status_code == 201:
        row = bench.api("GET", "applications/" + response.json()["uuid"])
        check(re.fullmatch(r"\w[\w.-]{0,127}", row.get("docker_registry_image_tag") or "", re.A),
              "Saved an invalid Docker tag after two tags were sent")


def test_PAPP_05(bench):
    """Handle an image name with a digest when a tag is also sent."""
    data = _payload(bench, docker_registry_image_name="localhost:5000/testbench@sha256:" + "a" * 64,
                    docker_registry_image_tag="1.28")
    bench.step = "Send a digest in the image name and a tag in the tag field"
    response = bench.http.request("POST", "applications/dockerimage", json=data)
    check(response.status_code in (201, 422), f"Expected HTTP 201 or 422, got {response.status_code}")
    if response.status_code == 201:
        row = bench.api("GET", "applications/" + response.json()["uuid"])
        check(re.fullmatch(r"\w[\w.-]{0,127}", row.get("docker_registry_image_tag") or "", re.A),
              "Saved an invalid Docker tag after a digest and a tag were sent")


def test_PAPP_06(bench):
    """Reject custom labels sent as a list."""
    _reject_list(bench, "custom_labels")


def test_PAPP_07(bench):
    """Reject a custom Nginx configuration sent as a list."""
    _reject_list(bench, "custom_nginx_configuration")


def test_PAPP_08(bench):
    """Reject exposed ports sent as a list."""
    _reject_list(bench, "ports_exposes")


def test_PAPP_09(bench):
    """Reject a health check host sent as a list."""
    _reject_list(bench, "health_check_host")


def test_PAPP_10(bench):
    """Reject a variable key sent as a list."""
    route = _app(bench)
    bench.step = "Create a variable with a list as its key"
    bench.api("POST", route + "/envs", 422, {"key": ["BENCH"], "value": "fixture"})


def test_PAPP_11(bench):
    """Require credentials when basic authentication is enabled with the number one."""
    route = _app(bench)
    bench.step = "Enable basic authentication with true and no credentials"
    bench.api("PATCH", route, 422, {"is_http_basic_auth_enabled": True})
    bench.step = "Enable basic authentication with 1 and no credentials"
    bench.api("PATCH", route, 422, {"is_http_basic_auth_enabled": 1})


def test_PAPP_12(bench):
    """Accept a persistent storage named zero."""
    route = _app(bench)
    bench.step = "Create a persistent storage named 0"
    storage = bench.api("POST", route + "/storages", 201,
                        {"type": "persistent", "name": "0", "mount_path": "/bench"})
    check(storage["name"].endswith("-0"), "The storage name lost its zero")


def test_PAPP_13(bench):
    """Keep a file mount path absolute after an edit."""
    route = _app(bench) + "/storages"
    bench.step = "Create a file storage with a path that has no leading slash"
    storage = bench.api("POST", route, 201, {"type": "file", "mount_path": "etc/first.conf"})
    check(storage["mount_path"] == "/etc/first.conf", "Creation did not make the mount path absolute")
    bench.step = "Edit the path in the same format"
    response = bench.http.request("PATCH", route, json={"type": "file", "uuid": storage["uuid"],
                                                       "mount_path": "etc/second.conf"})
    check(response.status_code in (200, 422), f"Expected HTTP 200 or 422, got {response.status_code}")
    if response.status_code == 200:
        check(response.json()["mount_path"] == "/etc/second.conf", "The edit saved a relative mount path")


def test_PAPP_14(bench):
    """Detect a domain conflict when only the letter case differs."""
    host = name() + ".example.com"
    _app(bench, domains="http://" + host)
    route = _app(bench)
    bench.step = "Give another application the same domain in uppercase"
    bench.api("PATCH", route, 409, {"domains": "HTTP://" + host.upper()})
    check(not bench.api("GET", route).get("fqdn"), "The conflicting domain was saved")


def test_PAPP_15(bench):
    """Clear all domains with null."""
    route = _app(bench, domains=f"http://{name()}.example.com")
    check(bench.api("GET", route).get("fqdn"), "Creation did not save the domain")
    bench.step = "Clear the domain"
    bench.api("PATCH", route, 200, {"domains": None})
    check(bench.api("GET", route).get("fqdn") is None, "The domain was not cleared")
