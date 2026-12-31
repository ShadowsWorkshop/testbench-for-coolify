"""Start resources on the disposable Docker host and read what Docker really runs."""
import json
import subprocess
import time

import httpx

from .bench import CheckFailed, check, docker, name, token, wait
from .deployment import containers, create, deploy, encoded

IMAGE = "localhost:5000/testbench:1"


def host(bench):
    """Validate localhost once for each job and use a token that can deploy."""
    if bench.server is None:
        bench.step = "Create a token with the deploy ability"
        bench.http.headers["Authorization"] = "Bearer " + token("deploy")
        bench.prepare_server()
    return bench.server


def inspect(container):
    """Read one container, or None while it does not exist. Never put its values in a message."""
    try:
        return json.loads(docker("container", "inspect", container))[0]
    except subprocess.CalledProcessError:
        return None


def running(bench, container, previous=None):
    """Wait until the container runs. Pass the old Id to wait for its replacement."""
    bench.step = "Wait for the running container"

    def probe():
        row = inspect(container)
        return row if row and row["State"]["Running"] and row["Id"] != previous else None

    return wait(probe, "a running container", 180)


def application(bench, **fields):
    """Create a fixture application, save the settings and deploy it. Return its route, marker and container."""
    host(bench)
    _, app, _, marker = create(bench)
    route = "applications/" + app
    if fields:
        bench.step = "Save the application settings"
        bench.api("PATCH", route, 200, fields)
    return route, marker, redeploy(bench, route)


def redeploy(bench, route):
    """Deploy the application and return its only container."""
    app = route.split("/")[1]
    deploy(bench, app)
    bench.step = "Find the application container"
    ids = wait(lambda: found if len(found := containers(app)) == 1 else None, "one application container", 90)
    return running(bench, ids[0])


def database(bench, engine, image, **fields):
    """Create and start a database. Return its route and container."""
    server = host(bench)
    project = bench.project()
    bench.step = f"Create and start {engine}"
    data = dict(project_uuid=project, environment_name="production", server_uuid=server, image=image,
                name=name()) | fields
    route = "databases/" + bench.api("POST", "databases/" + engine, 201, data)["uuid"]
    bench.api("POST", route + "/start", 200, {})
    return route, running(bench, route.split("/")[1])


def service(bench, compose, *parts):
    """Create and start a Compose service. Return its route and the container of each named part."""
    server = host(bench)
    project = bench.project()
    bench.step = "Create and start the service"
    data = dict(project_uuid=project, environment_name="production", server_uuid=server, name=name(),
                docker_compose_raw=encoded(compose))
    route = "services/" + bench.api("POST", "services", 201, data)["uuid"]
    bench.api("POST", route + "/start", 200, {})
    return route, [running(bench, f"{part}-{route.split('/')[1]}") for part in parts]


def serves(bench, port, text):
    """Check the response of a port on the Docker host."""
    bench.step = "Read the published port"

    def probe():
        try:
            reply = httpx.get(f"http://127.0.0.1:{port}/", timeout=3, trust_env=False)
        except httpx.TransportError:
            return False
        return reply.status_code == 200 and reply.text == text

    check(wait(probe, "the marker on the published port", 60), "The published port has no response")


def withdrawn(hostname, container):
    """Wait until the proxy has no route for the host. If it keeps one, name the part that is stale."""
    def status(seconds):
        end = time.monotonic() + seconds
        while True:
            try:
                code = httpx.get("http://127.0.0.1/", timeout=3, trust_env=False,
                                 headers={"Host": hostname}).status_code
            except httpx.TransportError:
                code = None
            if code == 404 or time.monotonic() >= end:
                return code
            time.sleep(1)

    code = status(45)
    if code == 404:
        return
    check(not any(hostname in value for value in container["Config"]["Labels"].values()),
          "The new container still has the old domain in its labels")
    # The proxy reads the containers again after any container event.
    docker("run", "--rm", "--entrypoint", "true", IMAGE)
    if status(15) == 404:
        raise CheckFailed("The proxy kept the old domain until another container started")
    raise CheckFailed(f"The proxy still answers HTTP {code} for the old domain")
