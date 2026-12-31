import secrets
import subprocess
from urllib.parse import urlsplit

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import containers, create, encoded, queue
from ..running import IMAGE, host, inspect, running, service, withdrawn


def _caddy_image(image):
    repository = image.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0]
    return repository in ("caddy", "caddy-docker-proxy")


def _compose_check(*args):
    try:
        return subprocess.run(
            ["sudo", "-n", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5,
        ).returncode
    except (OSError, subprocess.TimeoutExpired):
        return None


def _compose_status(path):
    exists = _compose_check("test", "-f", path)
    if exists != 0:
        return "missing" if exists == 1 else "unavailable"
    images = []
    for kind, repository in (("traefik", "traefik"), ("caddy", "caddy(-docker-proxy)?")):
        pattern = rf"""^[[:space:]]*image:[[:space:]]*['"]?([^[:space:]'"]+/)?{repository}([:@[:space:]'"]|$)"""
        if _compose_check("grep", "-Eq", pattern, path) == 0:
            images.append(kind)
    result = _compose_check("docker", "compose", "-f", path, "config", "-q")
    config = "unavailable" if result is None else "accepted" if result == 0 else "rejected"
    return f"present, image {', '.join(images) or 'unknown'}, config {config}"


def _proxy_status(bench, route):
    try:
        response = bench.api("GET", route)
    except (CheckFailed, httpx.HTTPError, ValueError):
        return "unavailable"
    status = response.get("status") if isinstance(response, dict) else None
    if status in ("created", "starting", "running", "restarting", "stopping", "stopped", "exited", "error"):
        return status
    return "unset" if status is None else "unknown"


def _start_caddy(bench):
    bench.step = "Check the Caddy startup prerequisite"
    check(not getattr(bench, "caddy_start_failed", False), "Caddy did not start in an earlier case")
    route = None

    def started():
        row = inspect("coolify-proxy")
        return row and _caddy_image(row["Config"]["Image"]) and row["State"]["Running"]

    reason = "Could not read the initial proxy state"
    try:
        route = "servers/" + host(bench) + "/proxy"
        bench.step = "Read the saved proxy type"
        saved = bench.api("GET", route)
        is_caddy = (saved.get("proxy_type") or "").upper() == "CADDY"
        if is_caddy and started():
            return

        bench.step = "Start Caddy through the server proxy API"
        reason = "The Caddy start request failed"
        if is_caddy:
            bench.api("POST", route + "/restart", 200, {})
        else:
            bench.api("PATCH", route, 200, {"proxy_type": "CADDY"})

        bench.step = "Wait for the Caddy proxy container"
        reason = "The Caddy proxy container did not start"
        wait(started, "a running Caddy proxy container", 180)
    except (CheckFailed, httpx.HTTPError, OSError, subprocess.SubprocessError, ValueError):
        bench.caddy_start_failed = True
        status = _proxy_status(bench, route) if route else "unavailable"
        base = "/data/coolify/proxy"
        caddy = _compose_status(base + "/caddy/docker-compose.yml")
        proxy = _compose_status(base + "/docker-compose.yml")
        raise CheckFailed(
            f"{reason}. API status {status}. Caddy subdirectory Compose {caddy}. Proxy root Compose {proxy}."
        ) from None


def _host():
    return name() + ".127.0.0.1.sslip.io"


def _http(hostname, path="/", *, encoding="identity", auth=None):
    try:
        return httpx.get("http://127.0.0.1" + path, timeout=3, auth=auth, trust_env=False,
                         headers={"Host": hostname, "Accept-Encoding": encoding})
    except httpx.TransportError:
        return None


def _body(hostname, marker, path="/", *, encoding="identity", auth=None):
    def read():
        reply = _http(hostname, path, encoding=encoding, auth=auth)
        return reply if reply is not None and reply.status_code == 200 and reply.text == marker else None

    return wait(read, "HTTP 200 and the selected application marker", 45)


def _deploy(bench, route):
    app = route.split("/")[1]
    deployment = queue(bench, app)
    bench.step = "Wait for the deployment to finish"

    def finished():
        status = bench.api("GET", "deployments/" + deployment)["status"]
        if status in ("queued", "in_progress"):
            return False
        check(status == "finished", "The fixture deployment did not finish successfully")
        return True

    wait(finished, "a completed fixture deployment", 150)
    bench.step = "Find the running application container"
    ids = wait(lambda: ids if len(ids := containers(app)) == 1 else None, "one fixture container", 45)
    return running(bench, ids[0])


def _app(bench, domains=None, **fields):
    _start_caddy(bench)
    _, uuid, _, marker = create(bench)
    route = "applications/" + uuid
    bench.step = "Save the application domain and proxy settings"
    bench.api("PATCH", route, 200, {"domains": domains, "is_force_https_enabled": False} | fields)
    return route, marker, _deploy(bench, route)


def _write(container, path, content):
    docker("exec", container["Id"], "python", "-c",
           "import sys; from pathlib import Path; p=Path(sys.argv[1]); "
           "p.parent.mkdir(parents=True, exist_ok=True); p.write_text(sys.argv[2])",
           path, content)


def test_PRCD_01(bench):
    """Serve an application domain through the running Caddy proxy."""
    hostname = _host()
    _, marker, _ = _app(bench, f"http://{hostname}")
    bench.step = "Read the application from port 80 using its Host header"
    _body(hostname, marker)


def test_PRCD_02(bench):
    """Use the service domain port as the upstream instead of the exposed port."""
    _start_caddy(bench)
    hostname, first, second = _host(), name(), name()
    route, (web,) = service(bench, f"""services:
  web:
    image: {IMAGE}
    expose: ["8080"]
    environment:
      TEST_MARKER: {first}
""", "web")
    bench.step = "Set a service domain that points to port 8081"
    part = next((row for row in bench.api("GET", route + "/applications") if row["name"] == "web"), None)
    check(part, "The fixture service application is missing")
    bench.api("PATCH", route + "/applications/" + part["uuid"], 200, {"url": f"http://{hostname}:8081"})
    bench.step = "Restart the service to apply the port and domain"
    bench.api("POST", route + "/restart", 200, {})
    updated = running(bench, web["Name"].lstrip("/"), previous=web["Id"])
    bench.step = "Serve a second marker on the alternate container port"
    _write(updated, "/tmp/alternate/index.html", second)
    docker("exec", "-d", updated["Id"], "python", "-m", "http.server", "8081",
           "--directory", "/tmp/alternate")
    bench.step = "Read the second marker from Caddy on port 80"
    _body(hostname, second)


def test_PRCD_03(bench):
    """Forward either the full path or the stripped path as the application setting changes."""
    hostname = _host()
    route, marker, row = _app(bench, f"http://{hostname}/probe", is_stripprefix_enabled=False)
    bench.step = "Read the file that exists only under the full upstream path"
    unstripped = name()
    _write(row, "/tmp/probe/index.html", unstripped)
    _body(hostname, unstripped, "/probe/index.html")

    bench.step = "Enable path stripping and redeploy the application"
    bench.api("PATCH", route, 200, {"is_stripprefix_enabled": True})
    row = _deploy(bench, route)
    _write(row, "/tmp/probe/index.html", unstripped)
    bench.step = "Read the root file through the same public path"
    _body(hostname, marker, "/probe/index.html")


def test_PRCD_04(bench):
    """Route two applications on one host by the most specific path."""
    hostname = _host()
    _, short, _ = _app(bench, f"http://{hostname}/team", is_stripprefix_enabled=True)
    _, long, _ = _app(bench, f"http://{hostname}/team/admin", is_stripprefix_enabled=True)
    bench.step = "Read both applications after both Caddy routes are active"
    _body(hostname, long, "/team/admin/index.html")
    _body(hostname, short, "/team/index.html")


def _redirect(source, destination, *, permanent=False):
    path = "/index.html?from=probe"

    def probe():
        reply = _http(source, path)
        if reply is None or reply.status_code not in (301, 302, 307, 308):
            return None
        return reply

    reply = wait(probe, "an HTTP redirect", 45)
    check((reply.status_code in (301, 308)) == permanent, "The redirect has the wrong permanence")
    try:
        location = urlsplit(reply.headers.get("location", ""))
    except ValueError:
        raise CheckFailed("The redirect has an invalid Location header") from None
    check((location.scheme, location.netloc, location.path, location.query)
          == ("http", destination, "/index.html", "from=probe"), "The redirect changed the target host, path or query")


def test_PRCD_05(bench):
    """Make the www redirect permanent when the application enables permanent redirects."""
    bare = _host()
    www = "www." + bare
    _, marker, _ = _app(bench, f"http://{bare},http://{www}", redirect="www",
                         is_permanent_redirect_enabled=True)
    bench.step = "Verify the www destination and require a permanent redirect"
    _body(www, marker, "/index.html")
    _redirect(bare, www, permanent=True)


def test_PRCD_06(bench):
    """Remove only the leading www component when redirecting to the non-www domain."""
    bare = name() + ".www.127.0.0.1.sslip.io"
    www = "www." + bare
    _, marker, _ = _app(bench, f"http://{bare},http://{www}", redirect="non-www")
    bench.step = "Verify the non-www destination and the redirect from www"
    _body(bare, marker, "/index.html")
    _redirect(www, bare)


def test_PRCD_07(bench):
    """Remove gzip from an application after disabling its compression setting."""
    hostname = _host()
    route, marker, row = _app(bench, f"http://{hostname}", is_gzip_enabled=True)
    content = marker * 512
    bench.step = "Check gzip on a response larger than the compression threshold"
    _write(row, "/tmp/large.html", content)

    def compressed():
        reply = _http(hostname, "/large.html", encoding="gzip")
        return (reply is not None and reply.status_code == 200 and reply.text == content
                and reply.headers.get("content-encoding") == "gzip")

    wait(compressed, "the large response with gzip encoding", 45)
    bench.step = "Disable compression and redeploy without changing the domain"
    bench.api("PATCH", route, 200, {"is_gzip_enabled": False})
    row = _deploy(bench, route)
    # A new filename ensures an old proxy target cannot satisfy the check.
    _write(row, "/tmp/plain.html", content)
    bench.step = "Require an uncompressed response when gzip is still requested"
    reply = _body(hostname, content, "/plain.html", encoding="gzip")
    check(not reply.headers.get("content-encoding"), "Caddy still compresses after gzip is disabled")


def test_PRCD_08(bench):
    """Serve an application with valid basic credentials and restore access after disabling auth."""
    hostname = _host()
    password = secrets.token_urlsafe(24)
    route, marker, _ = _app(bench, f"http://{hostname}", is_http_basic_auth_enabled=True,
                            http_basic_auth_username="probe", http_basic_auth_password=password)
    bench.step = "Check the basic challenge and verify the configured credentials"

    def challenge():
        reply = _http(hostname)
        return reply is not None and reply.status_code == 401 and reply.headers.get(
            "www-authenticate", "").lower().startswith("basic")

    wait(challenge, "a Basic authentication challenge", 45)
    _body(hostname, marker, auth=("probe", password))
    bench.step = "Turn off basic authentication and redeploy"
    bench.api("PATCH", route, 200, {"is_http_basic_auth_enabled": False})
    _deploy(bench, route)
    bench.step = "Verify requests without credentials work again"
    _body(hostname, marker)


def test_PRCD_09(bench):
    """Apply custom Caddy labels and replace them when managed labels are restored."""
    custom, managed = _host(), _host()
    labels = encoded("\n".join((f"caddy_0=http://{custom}", "caddy_ingress_network=coolify",
                                "caddy_0.reverse_proxy={{upstreams 8080}}",
                                "caddy_0.header=X-Caddy-Probe mode=custom")))
    route, marker, _ = _app(bench, f"http://{managed}", is_container_label_readonly_enabled=False,
                            custom_labels=labels)
    bench.step = "Read the custom route and response header"
    reply = _body(custom, marker)
    check(reply.headers.get("x-caddy-probe") == "mode=custom", "The custom Caddy response header was changed or lost")
    withdrawn(managed)

    bench.step = "Restore managed labels for the saved application domain"
    bench.api("PATCH", route, 200, {"domains": f"http://{managed}", "is_container_label_readonly_enabled": True})
    _deploy(bench, route)
    bench.step = "Check that the managed route replaced the custom route"
    reply = _body(managed, marker)
    check("x-caddy-probe" not in reply.headers, "The managed route still has the custom header")
    withdrawn(custom)


def test_PRCD_10(bench):
    """Keep the other application domain when replacing one and withdraw both when cleared."""
    old, kept, new = _host(), _host(), _host()
    route, marker, _ = _app(bench, f"http://{old},http://{kept}")
    bench.step = "Read the application from each configured domain"
    _body(old, marker)
    _body(kept, marker)

    bench.step = "Replace the first domain while retaining the other domain"
    bench.api("PATCH", route, 200, {"domains": f"http://{new},http://{kept}"})
    _deploy(bench, route)
    bench.step = "Check both saved routes and withdrawal of the replaced domain"
    _body(new, marker)
    _body(kept, marker)
    withdrawn(old)

    bench.step = "Clear all domains and redeploy"
    bench.api("PATCH", route, 200, {"domains": None})
    _deploy(bench, route)
    bench.step = "Check withdrawal of both cleared routes"
    withdrawn(new)
    withdrawn(kept)
