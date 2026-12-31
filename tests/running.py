"""Start resources on the disposable Docker host and read what Docker really runs."""
import gzip
import json
import os
import re
import sqlite3
import subprocess
import time
import zlib
from contextlib import closing
from datetime import datetime, timezone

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


def _proxy_command(*args):
    try:
        return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None


def _proxy_activities():
    sql = (
        "SELECT description, properties, created_at FROM activity_log "
        "WHERE description LIKE '%coolify-proxy%' OR description LIKE '%Creating required Docker Compose file.%' "
        "ORDER BY id DESC LIMIT 2"
    )
    try:
        if os.environ["DATABASE"] == "sqlite":
            dump = _proxy_command("docker", "exec", "coolify", "coolify", "db:dump")
            if dump is None:
                return None
            with closing(sqlite3.connect(":memory:")) as db:
                db.deserialize(gzip.decompress(dump))
                return db.execute(sql).fetchall()
        query = f"SELECT coalesce(json_agg(activity), '[]') FROM ({sql}) AS activity"
        output = _proxy_command("docker", "exec", "coolify-db", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                                "-U", "coolify", "-d", "coolify", "-c", query)
        if output is None:
            return None
        return [(row["description"], row["properties"], row["created_at"]) for row in json.loads(output)]
    except (AttributeError, KeyError, ValueError, TypeError, OSError, EOFError, sqlite3.Error, zlib.error):
        return None


def _proxy_reason(description):
    """Name a known cause without publishing the activity output."""
    text = description.lower()
    for label, parts in (("registry limit", ("toomanyrequests", "rate limit")),
                         ("port in use", ("port is already allocated", "address already in use")),
                         ("registry timeout", ("timeout", "deadline exceeded", "connection reset", "eof")),
                         ("image not found", ("manifest unknown", "not found")),
                         ("name conflict", ("is already in use",)),
                         ("network", ("network",))):
        if any(part in text for part in parts):
            return label
    return "the activity stopped after the pull" if "pulling" in text else "unknown"


_PROXY_BIND = re.compile(
    r"(?:bind(?: for| host port(?: for)?)?|listen(?: (tcp|udp)[46]?)?)\s+"
    r"(?:\[[^\]\s]+\]:|:::?(?=\d)|[^:\s]+:)(\d{1,5})(?:/(tcp|udp))?(?!\d)", re.I,
)


def _proxy_binding(description):
    try:
        entries = json.loads(description)
    except ValueError:
        entries = None
    output = description
    if isinstance(entries, list):
        output = "\n".join(str(entry.get("output", "")) for entry in entries if isinstance(entry, dict))
    for line in output.splitlines():
        if _proxy_reason(line) != "port in use":
            continue
        match = _PROXY_BIND.search(line)
        if match and 0 < int(match[2]) <= 65535:
            peer_protocol = re.match(r":[^\s]+/(tcp|udp)\b", line[match.end():], re.I)
            kind = match[3] or match[1] or (peer_protocol[1] if peer_protocol else "unknown")
            return str(int(match[2])), kind.lower()
    return "unknown", "unknown"


def _proxy_port_owner(port, protocol):
    if port == "unknown":
        return "unknown"
    containers = _proxy_command("docker", "ps", "--format", "{{.Names}}|{{.Ports}}")
    sockets = _proxy_command("sudo", "-n", "ss", "-H", "-lntup")
    owners = set()
    if containers is not None:
        for line in containers.decode(errors="replace").splitlines():
            container, _, bindings = line.partition("|")
            if any(host == port and protocol in ("unknown", kind)
                   for host, kind in re.findall(r":(\d+)->\d+/(tcp|udp)\b", bindings)):
                owners.add("coolify-proxy" if container == "coolify-proxy"
                           else "docker-proxy of another test container")
    if sockets is not None:
        for line in sockets.decode(errors="replace").splitlines():
            fields = line.split(maxsplit=6)
            if (len(fields) < 7 or fields[0] not in ("tcp", "udp")
                    or protocol not in ("unknown", fields[0]) or fields[4].rsplit(":", 1)[-1] != port):
                continue
            if 'users:((' in fields[6] and '"docker-proxy"' not in fields[6]:
                owners.add("runner service")
    return owners.pop() if len(owners) == 1 else "unknown"


def _proxy_activity_trace(rows, requested):
    states, intervals = [], []
    for description, properties, created_at in reversed(rows):
        try:
            props = json.loads(properties) if isinstance(properties, str) else properties
            state = props.get("status")
            state = state if state in ("queued", "in_progress", "finished", "error") else "unknown"
            created = datetime.fromisoformat(created_at)
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            elapsed = created.timestamp() - requested
            states.append(f"{state}@{elapsed:+.1f}s")
        except (AttributeError, ValueError, TypeError, OverflowError, OSError):
            states.append("unknown@?s")
        try:
            entries = json.loads(description)
            times = [item["timestamp"] / 1e9 for item in entries if isinstance(item, dict)
                     and type(item.get("timestamp")) is int and 10**18 <= item["timestamp"] < 10**19]
        except (TypeError, ValueError):
            times = []
        if times:
            intervals.append((min(times), max(times)))
    overlap = len(intervals) == 2 and max(requested, *(a for a, _ in intervals)) < min(b for _, b in intervals)
    return f"overlap {'visible' if overlap else 'not visible'}, activities {', '.join(states) or 'unknown'}"


def proxy(bench):
    """Start the Coolify proxy through the API. If it does not start, say how far it came."""
    route = "servers/" + host(bench) + "/proxy"
    if (row := inspect("coolify-proxy")) and row["State"]["Running"]:
        return
    bench.step = "Start the Coolify proxy through the API"
    kind = (bench.api("GET", route).get("proxy_type") or "").upper()
    requested = time.time()
    if kind in ("", "NONE"):
        action = "type change"
        bench.api("PATCH", route, 200, {"proxy_type": "TRAEFIK"})
    else:
        action = "restart"
        bench.api("POST", route + "/restart", 200, {})
    try:
        running(bench, "coolify-proxy")
    except CheckFailed:
        row = _proxy_command("docker", "container", "inspect", "--format",
                             "{{.State.Status}} {{.State.ExitCode}}", "coolify-proxy")
        if row is not None:
            match = re.fullmatch(rb"(created|running|paused|restarting|removing|exited|dead) (\d+)\s*", row)
            state = (f"its container is {match[1].decode()} with exit code {match[2].decode()}"
                     if match else "its container state is unavailable")
        else:
            images = _proxy_command("docker", "image", "ls", "-q", "traefik")
            state = ("its container and image state is unavailable" if images is None else
                     "it has an image but no container" if images.strip() else "its image is missing")
        try:
            saved = str(bench.api("GET", route).get("status"))
        except (CheckFailed, httpx.HTTPError, ValueError, AttributeError):
            saved = "unavailable"
        saved = saved if saved in ("running", "restarting", "starting", "exited", "error", "None", "unavailable") else "another value"
        rows = _proxy_activities()
        description = str(rows[0][0]) if rows else ""
        reason = (_proxy_reason(description) if rows else
                  "proxy activities unavailable" if rows is None else "no activity was saved")
        if reason == "port in use":
            port, protocol = _proxy_binding(description)
            owner = _proxy_port_owner(port, protocol)
            reason += f". Bind {port}/{protocol}, owner {owner}, {_proxy_activity_trace(rows, requested)}"
        raise CheckFailed(f"The proxy did not start after a {action}: {state}. Saved status: {saved}. "
                          f"Reason: {reason}") from None


def skipped_start(uuid):
    """Say if Coolify dropped a start because the lock of the previous start was still held."""
    sql = ("SELECT count(*) FROM activity_log WHERE description LIKE '%another start of this database is still running%' "
           f"AND CAST(properties AS TEXT) LIKE '%{uuid}%'")
    rows = sqlite_query(sql) if os.environ["DATABASE"] == "sqlite" else postgres_query(sql, "coolify")
    return int(rows[0][0]) > 0
