import httpx

from ..bench import check, docker, name, wait
from ..deployment import encoded
from ..running import IMAGE, host, proxy, running
from .test_maintenance import _app, _deploy, _hostname, _redirect, _reply


def _write(container, folder, text):
    docker("exec", container["Id"], "python", "-c",
           "import sys; from pathlib import Path; p = Path('/tmp') / sys.argv[1]; "
           "p.mkdir(parents=True, exist_ok=True); (p / 'index.html').write_text(sys.argv[2])",
           folder, text)


def test_PRPA_01(bench):
    """Send noindex only on the flagged path when one application has two paths on a host."""
    proxy(bench)
    hostname = _hostname()
    private, public = f"http://{hostname}/private", f"http://{hostname}/public"
    route, _, marker, _ = _app(bench, f"{private},{public}", deploy=False, is_stripprefix_enabled=True)
    bench.api("PATCH", route, 200, {"noindex_domains": [private]})
    _deploy(bench, route)
    bench.step = "Check both paths and their robots header"
    flagged = _reply(hostname, "/private/index.html", 200, marker)
    plain = _reply(hostname, "/public/index.html", 200, marker)
    check(flagged.headers.get("x-robots-tag") == "noindex, nofollow", "The flagged path has no noindex header")
    check("x-robots-tag" not in plain.headers, "The path without the flag has a noindex header")


def test_PRPA_02(bench):
    """Keep the path in a non-www redirect and ask for the password when strip prefix is off."""
    proxy(bench)
    bare = name() + ".auth.127.0.0.1.sslip.io"
    www = "www." + bare
    auth = ("probe", "Probe-pass-1")
    _, _, _, row = _app(bench, f"http://{bare}/docs,http://{www}/docs", redirect="non-www",
                        is_stripprefix_enabled=False, is_http_basic_auth_enabled=True,
                        http_basic_auth_username=auth[0], http_basic_auth_password=auth[1])
    marker = name()
    bench.step = "Write a page below the domain path"
    _write(row, "docs", marker)
    path = "/docs/index.html?item=1"
    bench.step = "Check the redirect destination"
    _redirect(www, path, "http", bare, permanent=False)
    bench.step = "Check that the destination asks for the password"
    _reply(bare, path, 401, "401 Unauthorized", exact=False)
    _reply(bare, path, 200, marker, auth=auth)


def test_PRPA_03(bench):
    """Protect an application on a path with a password without protecting its neighbor at the root."""
    proxy(bench)
    hostname = _hostname()
    auth = ("probe", "Probe-pass-1")
    _, _, root, _ = _app(bench, f"http://{hostname}")
    _, _, private, _ = _app(bench, f"http://{hostname}/private", is_stripprefix_enabled=True,
                            is_http_basic_auth_enabled=True,
                            http_basic_auth_username=auth[0], http_basic_auth_password=auth[1])
    bench.step = "Check the protected path"
    _reply(hostname, "/private/index.html", 401, "401 Unauthorized", exact=False)
    _reply(hostname, "/private/index.html", 200, private, auth=auth)
    bench.step = "Check that the root application stays open"
    _reply(hostname, "/index.html", 200, root)


def test_PRPA_04(bench):
    """Route two applications with similar paths on one host to their own application."""
    proxy(bench)
    hostname = _hostname()
    _, _, first, _ = _app(bench, f"http://{hostname}/api", is_stripprefix_enabled=True)
    _, _, second, _ = _app(bench, f"http://{hostname}/api2", is_stripprefix_enabled=True)
    bench.step = "Check both similar paths"
    _reply(hostname, "/api2/index.html", 200, second)
    _reply(hostname, "/api/index.html", 200, first)


def test_PRPA_05(bench):
    """Answer a domain path with and without the trailing slash that the domain has."""
    proxy(bench)
    hostname = _hostname()
    _, _, marker, _ = _app(bench, f"http://{hostname}/api/", is_stripprefix_enabled=True)
    bench.step = "Check a page below the path"
    _reply(hostname, "/api/index.html", 200, marker)
    bench.step = "Check the path without its trailing slash"
    _reply(hostname, "/api", 200, marker)


def test_PRPA_06(bench):
    """Compress a text response on a domain that has a path."""
    proxy(bench)
    hostname = _hostname()
    _, _, marker, row = _app(bench, f"http://{hostname}/zip", is_gzip_enabled=True, is_stripprefix_enabled=True)
    content = marker * 512
    bench.step = "Write a large text page"
    _write(row, "large", content)
    bench.step = "Check compression below the domain path"
    reply = _reply(hostname, "/zip/large/index.html", 200, content, encoding="gzip")
    check(reply.headers.get("content-encoding") == "gzip", "The text response below the path is not compressed")


def test_PRPA_07(bench):
    """Route a domain path that has capital letters and a dot."""
    proxy(bench)
    hostname = _hostname()
    _, _, marker, _ = _app(bench, f"http://{hostname}/Docs/v1.0", is_stripprefix_enabled=True)
    bench.step = "Check the path with the same spelling"
    _reply(hostname, "/Docs/v1.0/index.html", 200, marker)


def test_PRPA_08(bench):
    """Route two Compose service domains on one host by their path and port."""
    proxy(bench)
    server = host(bench)
    hostname = _hostname()
    root, nested = name(), name()
    command = "printf %s " + nested + " > /tmp/index.html && exec python -m http.server 9000 --directory /tmp"
    compose = f"""services:
  web:
    image: {IMAGE}
    environment:
      TEST_MARKER: {root}
  api:
    image: {IMAGE}
    command: ["sh", "-c", "{command}"]
"""
    project = bench.project()
    bench.step = "Create the service and set both domains"
    service = bench.api("POST", "services", 201, dict(
        project_uuid=project, environment_name="production", server_uuid=server, name=name(),
        docker_compose_raw=encoded(compose)))["uuid"]
    parts = {row["name"]: row["uuid"] for row in bench.api("GET", f"services/{service}/applications")}
    for part, url in (("web", f"http://{hostname}:8080"), ("api", f"http://{hostname}:9000/api")):
        bench.api("PATCH", f"services/{service}/applications/{parts[part]}", 200, {"url": url})
    bench.step = "Start the service"
    bench.api("POST", f"services/{service}/start", 200, {})
    for part in ("web", "api"):
        running(bench, f"{part}-{service}")
    bench.step = "Check the path of each service part"
    _reply(hostname, "/api/index.html", 200, nested)
    _reply(hostname, "/index.html", 200, root)


def test_PRPA_09(bench):
    """Send the full path to the application when strip prefix is off."""
    proxy(bench)
    hostname = _hostname()
    _, _, _, row = _app(bench, f"http://{hostname}/raw", is_stripprefix_enabled=False)
    marker = name()
    bench.step = "Write a page below the domain path"
    _write(row, "raw", marker)
    bench.step = "Check that the application receives the path"
    _reply(hostname, "/raw/index.html", 200, marker)


def test_PRPA_10(bench):
    """Serve an HTTPS domain path on HTTP and HTTPS when the HTTPS redirect is off."""
    proxy(bench)
    hostname = _hostname()
    _, _, marker, _ = _app(bench, f"https://{hostname}/secure", is_stripprefix_enabled=True)
    bench.step = "Check the path over HTTP"
    _reply(hostname, "/secure/index.html", 200, marker)
    bench.step = "Check the path over HTTPS"

    def answered():
        try:
            reply = httpx.get("https://127.0.0.1/secure/index.html", headers={"Host": hostname},
                              timeout=3, verify=False, trust_env=False)
        except httpx.TransportError:
            return False
        return reply.status_code == 200 and reply.text == marker

    check(wait(answered, "the page over HTTPS", 45), "The path does not answer over HTTPS")
