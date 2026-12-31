import re
import secrets
from shutil import which
from urllib.parse import urlsplit

import httpx
import pytest
from playwright.sync_api import Error as PlaywrightError, sync_playwright

from ..bench import CheckFailed, check, docker, name, open_screen, wait
from ..deployment import containers, create, encoded, queue
from ..running import IMAGE, host, inspect, proxy, running, withdrawn
from ..workloads import service_http

DEFAULT_PAGE = "We are doing some maintenance"
CUSTOM_PAGE = '<!doctype html><meta charset="utf-8"><h1>We\'ll be back &amp; ready "soon" 🛠️</h1>'


@pytest.fixture(scope="session")
def browser(instance):
    """Use the runner's browser when the maintenance shard has no Playwright download."""
    with sync_playwright() as playwright:
        chromium = playwright.chromium
        try:
            active = chromium.launch()
        except PlaywrightError:
            executable = which("google-chrome") or which("chromium")
            if not executable:
                raise CheckFailed("The maintenance shard could not start a Chromium browser") from None
            try:
                active = chromium.launch(executable_path=executable)
            except PlaywrightError:
                raise CheckFailed("The runner's Chromium browser could not start") from None
        try:
            yield active
        finally:
            active.close()


def _hostname():
    return name() + ".127.0.0.1.sslip.io"


def _http(hostname, path="/", *, encoding="identity", auth=None):
    try:
        return httpx.get("http://127.0.0.1" + path, timeout=3, auth=auth, trust_env=False,
                         headers={"Host": hostname, "Accept-Encoding": encoding})
    except httpx.TransportError:
        return None


def _reply(hostname, path, status, text, *, auth=None, encoding="identity", exact=True):
    def matched():
        reply = _http(hostname, path, auth=auth, encoding=encoding)
        if reply is None or reply.status_code != status:
            return None
        body = reply.content.decode("utf-8", errors="replace")
        return reply if (body == text if exact else text in body) else None

    return wait(matched, f"HTTP {status} with the expected content", 45)


def _maintenance(hostname, path="/", text=DEFAULT_PAGE):
    reply = _reply(hostname, path, 503, text, exact=text != DEFAULT_PAGE)
    check("text/html" in reply.headers.get("content-type", ""), "The maintenance response is not HTML")


def _open(bench, page, url):
    bench.step = "Open the resource maintenance page"
    open_screen(page, url + "/maintenance")


def _toggle(bench, page, enabled):
    verb = "Enable" if enabled else "Disable"
    opposite = "Disable" if enabled else "Enable"
    bench.step = f"{verb} maintenance on the resource page"
    page.get_by_role("button", name=f"{verb} maintenance", exact=True).click()
    dialog = page.get_by_role("dialog")
    confirm = dialog.get_by_role("button", name=f"{verb} maintenance", exact=True)
    toggled = page.get_by_role("button", name=f"{opposite} maintenance", exact=True)
    confirm.or_(toggled).first.wait_for()
    if confirm.is_visible():
        confirm.click()
    toggled.wait_for()


def _custom(bench, page):
    bench.step = "Save a custom HTML maintenance page with quotes and emoji"
    page.get_by_label("Custom maintenance page (HTML)").fill(CUSTOM_PAGE)
    page.get_by_role("button", name=re.compile(r"^Save changes")).click()


def _deployment(bench, uuid):
    bench.step = "Wait for the requested deployment to finish"

    def finished():
        status = bench.api("GET", "deployments/" + uuid)["status"]
        if status in ("queued", "in_progress"):
            return False
        check(status == "finished", "The fixture deployment did not finish successfully")
        return True

    wait(finished, "the deployment to finish", 150)


def _deploy(bench, route, restart=False):
    uuid = route.split("/")[1]
    _deployment(bench, queue(bench, uuid, restart=restart))
    bench.step = "Find the running application container"
    ids = wait(lambda: ids if len(ids := containers(uuid)) == 1 else None, "one application container", 45)
    return running(bench, ids[0])


def _app(bench, domains, *, deploy=True, **fields):
    _, uuid, url, marker = create(bench)
    route = "applications/" + uuid
    bench.step = "Save the application domain and proxy settings"
    bench.api("PATCH", route, 200, {"domains": domains, "is_force_https_enabled": False} | fields)
    return route, url, marker, _deploy(bench, route) if deploy else None


def _running_status(bench, route):
    bench.step = "Wait for running status before the application action"
    wait(lambda: (bench.api("GET", route).get("status") or "").startswith("running"),
         "running application status", 90)


def test_PRMT_01(bench, page):
    """Serve the default and custom maintenance pages on every application domain without restarting."""
    proxy(bench)
    first, second = _hostname(), _hostname()
    _, url, marker, container = _app(bench, f"http://{first.upper()},http://{second}:8080/check",
                                    is_stripprefix_enabled=True)
    bench.step = "Verify both application routes before maintenance"
    _reply(first, "/", 200, marker)
    _reply(second, "/check/index.html", 200, marker)
    _open(bench, page, url)
    _toggle(bench, page, True)
    bench.step = "Read the default page from both application domains"
    _maintenance(first)
    _maintenance(first, "/another/path")
    _maintenance(second, "/check/index.html")
    _custom(bench, page)
    bench.step = "Read the saved HTML bytes from the active maintenance routes"
    _maintenance(first, "/", CUSTOM_PAGE)
    _maintenance(second, "/check/another/path", CUSTOM_PAGE)
    _toggle(bench, page, False)
    bench.step = "Verify that both routes recovered without restarting the container"
    _reply(first, "/", 200, marker)
    _reply(second, "/check/index.html", 200, marker)
    current = inspect(container["Id"])
    check(current and current["State"]["Running"]
          and current["State"]["StartedAt"] == container["State"]["StartedAt"],
          "Toggling maintenance stopped or restarted the application")


def test_PRMT_02(bench, page):
    """Keep application maintenance active across redeploy, restart and stop."""
    proxy(bench)
    hostname = _hostname()
    route, url, marker, original = _app(bench, f"http://{hostname}")
    _reply(hostname, "/", 200, marker)
    _open(bench, page, url)
    _toggle(bench, page, True)
    _maintenance(hostname)

    updated = _deploy(bench, route)
    bench.step = "Verify maintenance after replacement of the application container"
    check(updated["Id"] != original["Id"], "Redeploy did not replace the fixture container")
    _maintenance(hostname)
    _running_status(bench, route)
    _deploy(bench, route, restart=True)
    bench.step = "Verify maintenance after the application restart"
    _maintenance(hostname)

    _running_status(bench, route)
    bench.step = "Stop the application and wait until no application containers run"
    bench.api("POST", route + "/stop", 200, {})
    wait(lambda: not containers(route.split("/")[1]), "application containers to stop", 90)
    bench.step = "Check that the configured page remains available while the application is stopped"
    _maintenance(hostname)
    _open(bench, page, url)
    _toggle(bench, page, False)
    bench.step = "Check that the stopped application no longer returns the maintenance page"
    withdrawn(hostname)
    wait(lambda: (reply := _http(hostname)) is not None and reply.status_code in (404, 503)
         and DEFAULT_PAGE not in reply.text, "withdrawal of the maintenance page itself", 45)


def test_PRMT_03(bench, page):
    """Serve maintenance for each service route while both Compose parts continue running."""
    proxy(bench)
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    first, second, left, right = _hostname(), _hostname(), name(), name()
    compose = f"""services:
  front:
    image: {IMAGE}
    environment:
      TEST_MARKER: {left}
  worker:
    image: {IMAGE}
    environment:
      TEST_MARKER: {right}
"""
    bench.step = "Create a service with independently routed parts"
    uid = bench.api("POST", "services", 201, {"project_uuid": project, "environment_name": "production",
                                              "server_uuid": bench.server, "name": name(),
                                              "docker_compose_raw": encoded(compose)})["uuid"]
    route = "services/" + uid
    parts = {row["name"]: row["uuid"] for row in bench.api("GET", route + "/applications")}
    for part, hostname in (("front", first), ("worker", second)):
        bench.api("PATCH", f"{route}/applications/{parts[part]}", 200, {"url": f"http://{hostname}:8080"})
    bench.step = "Start both parts and check their public routes"
    bench.api("POST", route + "/start", 200, {})
    _reply(first, "/", 200, left)
    _reply(second, "/", 200, right)

    _open(bench, page, f"/project/{project}/environment/{env}/service/{uid}")
    _toggle(bench, page, True)
    bench.step = "Verify both proxy pages and both live internal endpoints"
    _maintenance(first)
    _maintenance(second)
    service_http(uid, "front", 8080, "/", left)
    service_http(uid, "worker", 8080, "/", right)
    _toggle(bench, page, False)
    bench.step = "Check both service routes after disabling maintenance"
    _reply(first, "/", 200, left)
    _reply(second, "/", 200, right)


def test_PRMT_04(bench, page):
    """Apply maintenance to a custom wildcard route and retain its labels after a domain edit."""
    proxy(bench)
    suffix, key, edited = _hostname(), name(), _hostname()
    first, second = f"one.{suffix}", f"two.{suffix}"
    pattern = suffix.replace(".", "[.]")
    labels = encoded("\n".join(("traefik.enable=true",
                                f"traefik.http.routers.{key}.rule=HostRegexp(`^[a-z0-9-]+[.]{pattern}$`)",
                                f"traefik.http.routers.{key}.entrypoints=http",
                                f"traefik.http.services.{key}.loadbalancer.server.port=8080")))
    route, url, marker, _ = _app(bench, f"http://{first}", custom_labels=labels,
                                is_container_label_readonly_enabled=False)
    bench.step = "Verify two concrete hosts matched by the wildcard"
    _reply(first, "/", 200, marker)
    _reply(second, "/", 200, marker)
    bench.step = "Edit the stored domain while keeping the custom labels"
    bench.api("PATCH", route, 200, {"domains": f"http://{edited}"})
    _deploy(bench, route)
    _reply(second, "/", 200, marker)
    withdrawn(edited)
    _open(bench, page, url)
    _toggle(bench, page, True)
    bench.step = "Verify maintenance follows the wildcard label"
    _maintenance(first)
    _maintenance(second)
    _toggle(bench, page, False)
    _reply(second, "/", 200, marker)


def test_PRMT_05(bench, page):
    """Keep the more specific Traefik application route active during maintenance of the parent path."""
    proxy(bench)
    hostname = _hostname()
    _, parent_url, parent, _ = _app(bench, f"http://{hostname}/team", is_stripprefix_enabled=True)
    _, _, child, _ = _app(bench, f"http://{hostname}/team/admin", is_stripprefix_enabled=True)
    bench.step = "Check path priority before enabling maintenance"
    _reply(hostname, "/team/admin/index.html", 200, child)
    _reply(hostname, "/team/index.html", 200, parent)
    _open(bench, page, parent_url)
    _toggle(bench, page, True)
    bench.step = "Check that the parent page did not take over the child route"
    _maintenance(hostname, "/team/index.html")
    _reply(hostname, "/team/admin/index.html", 200, child)
    _toggle(bench, page, False)
    _reply(hostname, "/team/index.html", 200, parent)


def _redirect(source, path, scheme, destination, *, permanent):
    seen = []

    def redirected():
        reply = _http(source, path)
        if reply is None or reply.status_code not in (301, 302, 307, 308):
            return None
        seen.append(reply)
        # The proxy can answer with the settings of the old release for a short time.
        return reply if (reply.status_code in (301, 308)) == permanent else None

    try:
        reply = wait(redirected, "an HTTP redirect from the configured route", 45)
    except CheckFailed:
        check(not seen, "The redirect status has the wrong permanence")
        raise
    try:
        target = urlsplit(reply.headers.get("location", ""))
    except ValueError:
        raise CheckFailed("The redirect Location is invalid") from None
    expected = urlsplit(path)
    check((target.scheme, target.netloc, target.path, target.query)
          == (scheme, destination, expected.path, expected.query),
          "The redirect did not preserve the expected host, path and query")


def test_PRMT_06(bench):
    """Preserve path and query when switching permanent redirects between non-www and www."""
    proxy(bench)
    bare = name() + ".www.127.0.0.1.sslip.io"
    www = "www." + bare
    route, _, marker, _ = _app(bench, f"http://{bare}/probe,http://{www}/probe", redirect="non-www",
                                is_permanent_redirect_enabled=True, is_stripprefix_enabled=True)
    path = "/probe/index.html?item=a%2Bb&repeat=1&repeat=2"
    bench.step = "Check the permanent non-www redirect and its destination"
    _reply(bare, path, 200, marker)
    _redirect(www, path, "http", bare, permanent=True)
    bench.step = "Reverse the redirect direction and redeploy"
    bench.api("PATCH", route, 200, {"redirect": "www"})
    _deploy(bench, route)
    bench.step = "Check the permanent www redirect with the same path and query"
    _reply(www, path, 200, marker)
    _redirect(bare, path, "http", www, permanent=True)


def test_PRMT_07(bench):
    """Redirect HTTP to HTTPS with the public host and path after enabling permanent redirects."""
    proxy(bench)
    hostname = _hostname()
    route, _, _, _ = _app(bench, f"https://{hostname}:8080/probe", is_force_https_enabled=True)
    path = "/probe/index.html?item=a%2Bb"
    bench.step = "Check the temporary HTTPS redirect and verify the backend port is absent"
    _redirect(hostname, path, "https", hostname, permanent=False)
    bench.step = "Enable permanent redirects without changing any domain settings"
    bench.api("PATCH", route, 200, {"is_permanent_redirect_enabled": True})
    _deploy(bench, route)
    bench.step = "Check that the same redirect is now permanent"
    _redirect(hostname, path, "https", hostname, permanent=True)


def test_PRMT_08(bench):
    """Accept an application basic-auth password containing quotes, a dollar sign and a colon."""
    proxy(bench)
    hostname = _hostname()
    password = secrets.token_hex(8) + """ ' "$:=\\x"""
    _, _, marker, _ = _app(bench, f"http://{hostname}", is_http_basic_auth_enabled=True,
                            http_basic_auth_username="probe", http_basic_auth_password=password)
    bench.step = "Use the saved credentials through Traefik"
    # Coolify removes outer spaces from a password, so the test uses only inner ones.
    _reply(hostname, "/", 200, marker, auth=("probe", password))


def test_PRMT_09(bench):
    """Compress text but leave binary responses uncompressed when gzip is enabled."""
    proxy(bench)
    hostname = _hostname()
    _, _, marker, row = _app(bench, f"http://{hostname}", is_gzip_enabled=True)
    content = marker * 512
    bench.step = "Write identical large text and binary fixtures"
    docker("exec", row["Id"], "python", "-c",
           "import sys; from pathlib import Path; "
           "Path('/tmp/probe.html').write_text(sys.argv[1]); Path('/tmp/probe.bin').write_text(sys.argv[1])",
           content)
    bench.step = "Check Traefik's compression choice for each content type"
    text = _reply(hostname, "/probe.html", 200, content, encoding="gzip")
    binary = _reply(hostname, "/probe.bin", 200, content, encoding="gzip")
    check(text.headers.get("content-encoding") == "gzip", "The text fixture was not gzipped")
    check(binary.headers.get("content-type", "").startswith("application/octet-stream"),
          "The binary fixture used the wrong media type")
    check(not binary.headers.get("content-encoding"), "Traefik gzipped the binary fixture")


def test_PRMT_10(bench):
    """Use the preview URL template while preserving the original path and upstream port."""
    proxy(bench)
    hostname = _hostname()
    preview = "review-42." + hostname
    route, _, marker, _ = _app(bench, f"http://{hostname}:8080/review", deploy=False,
                                preview_url_template="review-{{pr_id}}.{{domain}}",
                                is_preview_deployments_enabled=True, is_stripprefix_enabled=True)
    bench.step = "Create a preview of the local fixture image through the API"
    result = bench.api("POST", route + "/previews", 201, {"pull_request_id": 42, "docker_tag": "1"})
    check(result.get("deployment_uuid"), "The preview did not queue a deployment")
    _deployment(bench, result["deployment_uuid"])
    bench.step = "Check the generated domain and the live preview route"
    saved = bench.api("GET", route + "/previews/42")
    check(saved.get("domains") == f"http://{preview}/review", "The preview template generated the wrong domain")
    _reply(preview, "/review/index.html", 200, marker)
    withdrawn(hostname, "/review/index.html")


def test_PRMT_11(bench):
    """Report the application that owns a conflicting domain despite case and upstream port differences."""
    proxy(bench)
    taken, other = _hostname(), _hostname()
    owner, _, marker, _ = _app(bench, f"http://{taken}:8080")
    contender, _, _, _ = _app(bench, f"http://{other}", deploy=False)
    bench.step = "Submit a case and port variant of the domain already in use"
    data = bench.api("PATCH", contender, 409, {"domains": f"http://{taken.upper()}:8081"})
    check(data.get("message") and any(row.get("resource_uuid") == owner.split("/")[1]
                                     for row in data.get("conflicts", [])),
          "The conflict response did not identify the existing application")
    bench.step = "Verify the rejected edit did not change either application's route"
    check(bench.api("GET", contender).get("fqdn") == f"http://{other}", "The rejected domain was saved")
    _reply(taken, "/", 200, marker)


def test_PRMT_12(bench, page):
    """Serve and withdraw a custom Caddy maintenance page on a path-based application."""
    route = "servers/" + host(bench) + "/proxy"
    bench.step = "Switch the server proxy to Caddy"
    bench.api("PATCH", route, 200, {"proxy_type": "CADDY"})

    def caddy():
        row = inspect("coolify-proxy")
        return row and row["State"]["Running"] and "caddy" in row["Config"]["Image"]

    wait(caddy, "the Caddy proxy to replace the previous proxy", 180)
    hostname = _hostname()
    _, url, marker, _ = _app(bench, f"http://{hostname}/check", is_stripprefix_enabled=True)
    bench.step = "Verify Caddy serves the application on its path"
    _reply(hostname, "/check/index.html", 200, marker)
    _open(bench, page, url)
    _toggle(bench, page, True)
    _custom(bench, page)
    bench.step = "Read the custom maintenance page from the Caddy path route"
    _maintenance(hostname, "/check/index.html", CUSTOM_PAGE)
    _toggle(bench, page, False)
    bench.step = "Check the original Caddy route after disabling maintenance"
    _reply(hostname, "/check/index.html", 200, marker)
