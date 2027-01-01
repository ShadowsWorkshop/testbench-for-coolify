"""Edits of the Compose file of an existing service, through the API."""
from ..bench import check, name, wait
from ..deployment import encoded
from ..running import IMAGE, host, inspect, proxy, running, service
from .test_running_parts import _domain as _hostname, _reply, _restart, _web as _marked

REDIS = "redis:7.4.7-alpine"
POSTGRES = "postgres:17.6-alpine"


def _web(part):
    return f"  {part}:\n    image: {IMAGE}\n    environment:\n      TEST_MARKER: fixture\n"


def _db(part, image=REDIS):
    return f"  {part}:\n    image: {image}\n"


def _compose(*parts):
    return "services:\n" + "".join(parts)


def _stopped(bench, compose):
    host(bench)
    project = bench.project()
    bench.step = "Create a stopped service"
    return "services/" + bench.api("POST", "services", 201, dict(
        project_uuid=project, environment_name="production", server_uuid=bench.server, name=name(),
        instant_deploy=False, docker_compose_raw=encoded(compose)))["uuid"]


def _edit(bench, route, compose):
    bench.step = "Save the changed Compose file"
    bench.api("PATCH", route, 200, {"docker_compose_raw": encoded(compose)})


def _rows(bench, route, kind="applications"):
    return bench.api("GET", f"{route}/{kind}")


def _part(bench, route, part, kind="applications"):
    bench.step = "Find the service part"
    row = next((row for row in _rows(bench, route, kind) if row["name"] == part), None)
    check(row, "The service part is missing")
    return f"{route}/{kind}/{row['uuid']}"


def _domain(bench, route, part, url, status=200):
    bench.step = "Save the domain of a service part"
    bench.api("PATCH", route, status, {"urls": [{"name": part, "url": url}]})


def _url():
    return f"http://{name()}.example.com"


def test_PRSE_01(bench):
    """Move the domain of a removed service part to another part."""
    url = _url()
    route = _stopped(bench, _compose(_web("web"), _web("api")))
    _domain(bench, route, "api", url)
    _edit(bench, route, _compose(_web("web")))
    bench.step = "Give the remaining part the domain of the removed part"
    bench.api("PATCH", route, 200, {"urls": [{"name": "web", "url": url}]})


def test_PRSE_02(bench):
    """Refuse a domain for a part that is no longer in the Compose file."""
    route = _stopped(bench, _compose(_web("web"), _web("api")))
    _edit(bench, route, _compose(_web("web")))
    _domain(bench, route, "api", _url(), 422)


def test_PRSE_03(bench):
    """Keep the gzip and path settings of a service part when it is renamed."""
    route = _stopped(bench, _compose(_web("web")))
    _domain(bench, route, "web", _url())
    old = _part(bench, route, "web")
    bench.step = "Turn off gzip and path stripping"
    bench.api("PATCH", old, 200, {"is_gzip_enabled": False, "is_stripprefix_enabled": False})
    _edit(bench, route, _compose(_web("site")))
    new = _part(bench, route, "site")
    row = bench.api("GET", new)
    check(row.get("fqdn"), "The renamed part lost its domain")
    check(not row.get("is_gzip_enabled") and not row.get("is_stripprefix_enabled"),
          "The renamed part lost its gzip or path setting")


def test_PRSE_04(bench):
    """Close the public port of a database part that is removed from a running service."""
    web, cache = _web("web"), _db("cache")
    route, rows = service(bench, _compose(web, cache), "web", "cache")
    part = _part(bench, route, "cache", "databases")
    bench.step = "Make the database public"
    bench.api("PATCH", part, 200, {"is_public": True, "public_port": 18311})
    proxy = part.rsplit("/", 1)[1] + "-proxy"
    running(bench, proxy)
    _edit(bench, route, _compose(web))
    bench.step = "Wait for the running service status"
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running status", 150)
    bench.step = "Restart the service"
    bench.api("POST", route + "/restart", 200, {})
    running(bench, rows[0]["Name"].lstrip("/"), previous=rows[0]["Id"])
    bench.step = "Wait for removal of the database container"
    wait(lambda: not inspect(rows[1]["Name"].lstrip("/")), "removal of the database container", 90)
    bench.step = "Wait for removal of the public proxy"
    wait(lambda: not inspect(proxy), "removal of the public database proxy", 90)


def test_PRSE_05(bench):
    """Keep the public port setting of a database part when it is renamed."""
    route = _stopped(bench, _compose(_web("web"), _db("cache")))
    old = _part(bench, route, "cache", "databases")
    bench.step = "Make the database public"
    bench.api("PATCH", old, 200, {"is_public": True, "public_port": 18312})
    _edit(bench, route, _compose(_web("web"), _db("store")))
    row = bench.api("GET", _part(bench, route, "store", "databases"))
    check(row.get("is_public") and row.get("public_port") == 18312,
          "The renamed database lost its public port setting")


def test_PRSE_06(bench):
    """Stop requiring a variable after the Compose file no longer names it."""
    plain = _web("web")
    route = _stopped(bench, _compose(plain + "      TOKEN: ${PROBE_TOKEN:?}\n"))

    def required():
        bench.step = "Read the service variable"
        return any(row["key"] == "PROBE_TOKEN" and row.get("is_required")
                   for row in bench.api("GET", route + "/envs"))

    check(required(), "The variable was not marked as required")
    _edit(bench, route, _compose(plain))
    check(not required(), "A removed variable is still required")


def test_PRSE_07(bench):
    """List a part as an application after its image changes from a database to a web application."""
    route = _stopped(bench, _compose(_web("web"), _db("store", POSTGRES)))
    _part(bench, route, "store", "databases")
    _edit(bench, route, _compose(_web("web"), _web("store")))
    bench.step = "Find the changed part in the applications"
    check(any(row["name"] == "store" for row in _rows(bench, route)),
          "The web application is still listed only as a database")


def test_PRSE_08(bench):
    """Connect and disconnect the predefined network of a running service."""
    route, (web,) = service(bench, _compose(_web("web")), "web")
    for enabled in (True, False):
        bench.step = "Wait for the running service status"
        wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running status", 150)
        bench.step = "Save the predefined network setting and restart"
        bench.api("PATCH", route, 200, {"connect_to_docker_network": enabled})
        bench.api("POST", route + "/restart", 200, {})
        web = running(bench, web["Name"].lstrip("/"), previous=web["Id"])
        bench.step = "Check the networks of the container"
        check(("coolify" in web["NetworkSettings"]["Networks"]) == enabled,
              "The container networks do not match the saved setting")


def test_PRSE_09(bench):
    """Restore the saved settings of a part that is removed and added again."""
    both = _compose(_web("web"), _web("api"))
    route = _stopped(bench, both)
    part = _part(bench, route, "api")
    bench.step = "Turn off gzip"
    bench.api("PATCH", part, 200, {"is_gzip_enabled": False})
    _edit(bench, route, _compose(_web("web")))
    _edit(bench, route, both)
    check(bench.api("GET", _part(bench, route, "api")).get("is_gzip_enabled") is False,
          "The part that was added again lost its gzip setting")


def test_PRSE_10(bench):
    """Move the domain of a removed service part with force_domain_override and serve it."""
    proxy(bench)
    hostname, first, second = _hostname(), name(), name()
    url = f"http://{hostname}:8080"
    route, (web, api) = service(bench, "services:\n" + _marked("web", first) + _marked("api", second), "web", "api")
    _domain(bench, route, "api", url)
    web, _ = _restart(bench, route, web, api)
    _reply(hostname, "/", 200, second)
    _edit(bench, route, "services:\n" + _marked("web", first))
    bench.step = "Give the domain to the remaining part with force_domain_override"
    bench.api("PATCH", route, 200, {"urls": [{"name": "web", "url": url}], "force_domain_override": True})
    bench.step = "Read the saved domain"
    saved = next(row["fqdn"] for row in _rows(bench, route) if row["name"] == "web")
    # Coolify keeps the port of a domain in another field.
    check(saved in (url, f"http://{hostname}"), "The override did not save the domain")
    _restart(bench, route, web)
    _reply(hostname, "/", 200, first)


def test_PRSE_11(bench):
    """Save a domain again without force_domain_override after it was moved with it."""
    url = _url()
    route = _stopped(bench, _compose(_web("web"), _web("api")))
    _domain(bench, route, "api", url)
    _edit(bench, route, _compose(_web("web")))
    bench.step = "Move the domain with force_domain_override"
    bench.api("PATCH", route, 200, {"urls": [{"name": "web", "url": url}], "force_domain_override": True})
    bench.step = "Save the same domain again without the override"
    bench.api("PATCH", route, 200, {"urls": [{"name": "web", "url": url}]})
