"""Check public routes on the disposable runner proxy."""
from urllib.parse import urlsplit

from ..bench import CheckFailed, check, name, wait
from ..deployment import create, queue
from ..running import proxy
from .test_builds import inline
from .test_caddy import _start_caddy
from .test_domain_paths import _write
from .test_maintenance import _hostname, _http, _reply
from .test_compose_git import _live_application, _terminal


def _release(bench, route, *, first=False):
    app = route.split("/")[1]
    row = _terminal(bench, queue(bench, app), timeout=120 if first else 55)
    check(row["status"] == "finished", f"Website deployment ended as {row['status']}")
    return _live_application(bench, app)


def _site(bench, domains, **settings):
    _, app, _, marker = create(bench)
    route = f"applications/{app}"
    bench.api("PATCH", route, 200, {"domains": domains, "is_force_https_enabled": False} | settings)
    return route, marker, _release(bench, route, first=True)


def test_PRCQ_67(bench):
    """Keep a root site's sibling path outside an application mounted at a path."""
    proxy(bench)
    hostname = _hostname()
    _, root, container = _site(bench, f"http://{hostname}")
    sibling = name()
    _write(container, "docs-old", sibling)
    _reply(hostname, "/docs-old/index.html", 200, sibling)
    _, docs, _ = _site(bench, f"http://{hostname}/docs", is_stripprefix_enabled=True)
    _reply(hostname, "/index.html", 200, root)
    _reply(hostname, "/docs/index.html", 200, docs)
    bench.step = "Open a sibling path that belongs to the root website"
    _reply(hostname, "/docs-old/index.html", 200, sibling)


def test_PRCQ_68(bench):
    """Apply and remove an HTTPS redirect after changing only the force HTTPS option."""
    proxy(bench)
    hostname = _hostname()
    route, marker, _ = _site(bench, f"https://{hostname}")
    _reply(hostname, "/index.html", 200, marker)
    bench.api("PATCH", route, 200, {"is_force_https_enabled": True})
    _release(bench, route)
    bench.step = "Check the HTTP redirect after enabling force HTTPS"

    def redirect():
        reply = _http(hostname, "/index.html?check=1")
        if reply is None or reply.status_code not in (301, 302, 307, 308):
            return False
        target = urlsplit(reply.headers.get("location", ""))
        return (target.scheme, target.hostname, target.path, target.query) == (
            "https", hostname, "/index.html", "check=1")

    enabled = False
    try:
        enabled = wait(redirect, "an HTTPS redirect with the original request path", 15)
    except CheckFailed:
        pass
    bench.api("PATCH", route, 200, {"is_force_https_enabled": False})
    _release(bench, route)
    bench.step = "Check that HTTP works again after disabling force HTTPS"
    _reply(hostname, "/index.html", 200, marker)
    check(enabled, "The website kept serving HTTP after force HTTPS was enabled and the application redeployed")


def test_PRCQ_69(bench):
    """Return a second website domain to the default upstream after removing its port."""
    proxy(bench)
    first, second = _hostname(), _hostname()
    dockerfile = """FROM python:3.12.11-alpine3.22
EXPOSE 8080 8081
RUN mkdir -p /first /second && printf default >/first/index.html && printf alternate >/second/index.html
CMD ["sh", "-c", "python -m http.server 8081 --directory /second & exec python -m http.server 8080 --directory /first"]
"""
    route = inline(bench, dockerfile)
    bench.api("PATCH", route, 200, {
        "ports_exposes": "8080,8081", "is_force_https_enabled": False, "is_stripprefix_enabled": True,
        "domains": f"http://{first},http://{second}:8081/site"})
    _release(bench, route, first=True)
    _reply(first, "/index.html", 200, "default")
    _reply(second, "/site/index.html", 200, "alternate")
    bench.api("PATCH", route, 200, {"domains": f"http://{first},http://{second}/site"})
    _release(bench, route)
    bench.step = "Check the unchanged domain and the second domain without an explicit port"
    _reply(first, "/index.html", 200, "default")
    _reply(second, "/site/index.html", 200, "default")


def test_PRCQ_70(bench):
    """Keep the root site public when Caddy applies basic auth to a neighboring path."""
    _start_caddy(bench)
    hostname = _hostname()
    _, root, _ = _site(bench, f"http://{hostname}")
    protected_route, private, _ = _site(bench, f"http://{hostname}/members", is_stripprefix_enabled=True)
    _reply(hostname, "/index.html", 200, root)
    _reply(hostname, "/members/index.html", 200, private)
    auth = ("fixture", name() + name())
    bench.api("PATCH", protected_route, 200, {
        "is_http_basic_auth_enabled": True,
        "http_basic_auth_username": auth[0], "http_basic_auth_password": auth[1]})
    _release(bench, protected_route)
    bench.step = "Check the protected path with and without the fixture password"

    def denied():
        reply = _http(hostname, "/members/index.html")
        return reply is not None and reply.status_code == 401

    wait(denied, "HTTP 401 on the protected path without credentials", 18)
    _reply(hostname, "/members/index.html", 200, private, auth=auth)
    bench.step = "Open the root website without credentials"
    _reply(hostname, "/index.html", 200, root)
