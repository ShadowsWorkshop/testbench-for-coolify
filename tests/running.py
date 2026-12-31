"""Start resources on the disposable Docker host and read what Docker really runs."""
import json
import os
import subprocess

import httpx

from ci.security import postgres_query, sqlite_query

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


def withdrawn(hostname, path="/"):
    """Wait until no resource answers this address. Coolify's default page answers 503 for a known host, else 404."""
    def status():
        try:
            return httpx.get("http://127.0.0.1" + path, timeout=3, trust_env=False,
                             headers={"Host": hostname}).status_code
        except httpx.TransportError:
            return None

    try:
        wait(lambda: status() in (404, 503), "the proxy to drop the old route", 45)
    except CheckFailed:
        raise CheckFailed(f"The address without a route answers HTTP {status()}") from None


def _proxy_reason():
    """Name the known cause in the newest proxy activity. Never return the text of the activity."""
    sql = "SELECT description FROM activity_log WHERE description LIKE '%coolify-proxy%' OR description LIKE '%Pulling docker image%' ORDER BY id DESC LIMIT 1"
    rows = sqlite_query(sql) if os.environ["DATABASE"] == "sqlite" else postgres_query(sql, "coolify")
    if not rows:
        return "no activity was saved"
    text = str(rows[0][0]).lower()
    for label, parts in (("registry limit", ("toomanyrequests", "rate limit")),
                         ("port in use", ("port is already allocated", "address already in use")),
                         ("registry timeout", ("timeout", "deadline exceeded", "connection reset", "eof")),
                         ("image not found", ("manifest unknown", "not found")),
                         ("name conflict", ("is already in use",)),
                         ("network", ("network",))):
        if any(part in text for part in parts):
            return label
    return "the activity stopped after the pull" if "pulling" in text else "unknown"


def proxy(bench):
    """Start the Coolify proxy through the API. If it does not start, say how far it came."""
    route = "servers/" + host(bench) + "/proxy"
    if (row := inspect("coolify-proxy")) and row["State"]["Running"]:
        return
    bench.step = "Start the Coolify proxy through the API"
    if (bench.api("GET", route).get("proxy_type") or "").upper() in ("", "NONE"):
        action = "type change"
        bench.api("PATCH", route, 200, {"proxy_type": "TRAEFIK"})
    else:
        action = "restart"
        bench.api("POST", route + "/restart", 200, {})
    try:
        running(bench, "coolify-proxy")
    except CheckFailed:
        row = inspect("coolify-proxy")
        if row:
            state = f"its container is {row['State']['Status']} with exit code {row['State']['ExitCode']}"
        else:
            state = "it has an image but no container" if docker("image", "ls", "-q", "traefik") else "its image is missing"
        saved = str(bench.api("GET", route).get("status"))
        saved = saved if saved in ("running", "restarting", "starting", "exited", "error", "None") else "another value"
        raise CheckFailed(f"The proxy did not start after a {action}: {state}. Saved status: {saved}. "
                          f"Reason: {_proxy_reason()}") from None


def skipped_start(uuid):
    """Say if Coolify dropped a start because the lock of the previous start was still held."""
    sql = ("SELECT count(*) FROM activity_log WHERE description LIKE '%another start of this database is still running%' "
           f"AND CAST(properties AS TEXT) LIKE '%{uuid}%'")
    rows = sqlite_query(sql) if os.environ["DATABASE"] == "sqlite" else postgres_query(sql, "coolify")
    return int(rows[0][0]) > 0
