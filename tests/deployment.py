import base64
import ipaddress
from pathlib import Path

import httpx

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


def set_marker(bench, app, value):
    bench.api("PATCH", f"applications/{app}/envs", 201,
              {"key": "TEST_MARKER", "value": value, "is_runtime": True, "is_buildtime": False})


def queue(bench, app, restart=False):
    bench.step = "Restart application" if restart else "Queue deployment"
    if restart:
        result = bench.api("POST", f"applications/{app}/restart", 200, {})
    else:
        queued = bench.api("POST", "deploy", 200, {"uuid": app})["deployments"]
        check(len(queued) == 1 and queued[0]["resource_uuid"] == app, "Wrong deployment target")
        result = queued[0]
    uuid = result["deployment_uuid"]
    check(uuid, "No deployment UUID")
    return uuid


def wait_until_active(bench, uuid):
    bench.step = "Wait for the fixture deployment to start"

    def active():
        status = bench.api("GET", "deployments/" + uuid)["status"]
        check(status in ("queued", "in_progress"), f"Deployment already ended with {status}")
        return status == "in_progress"

    wait(active, "deployment in progress", 120)


def wait_for_deployment(bench, uuid, expected="finished"):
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


def deploy(bench, app, expected="finished", restart=False):
    return wait_for_deployment(bench, queue(bench, app, restart), expected)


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
