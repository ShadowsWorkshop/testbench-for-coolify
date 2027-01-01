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


def _observe(hostname, path, sites, status, site, *, auth=None, gzip=None):
    last = ("no response", "none", "none")

    def expected():
        nonlocal last
        reply = _http(hostname, path, auth=auth, encoding="gzip" if gzip is not None else "identity")
        if reply is None:
            last = ("no response", "none", "none")
            return False
        served = next((name for name, marker in sites.items() if reply.text == marker), "none")
        compression = reply.headers.get("content-encoding", "")
        last = (f"HTTP {reply.status_code}", served, "gzip" if compression == "gzip" else "none")
        return reply.status_code == status and served == site and (gzip is None or (compression == "gzip") == gzip)

    try:
        wait(expected, "the expected website response", 18)
        matched = True
    except CheckFailed:
        matched = False
    suffix = f", compression {last[2]}" if gzip is not None else ""
    return matched, f"{last[0]}, site {last[1]}{suffix}"


def _expect(hostname, path, sites, status, site, **options):
    matched, actual = _observe(hostname, path, sites, status, site, **options)
    check(matched, f"Expected HTTP {status}, site {site}. Last answer: {actual}")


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
    _expect(hostname, "/docs-old/index.html", {"root": sibling, "docs": docs}, 200, "root")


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
    """Keep an omitted port override until the API supplies a replacement port."""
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
    sites = {"default": "default", "alternate": "alternate"}
    _expect(first, "/index.html", sites, 200, "default")
    _expect(second, "/site/index.html", sites, 200, "alternate")
    bench.api("PATCH", route, 200, {"domains": f"http://{first},http://{second}/site"})
    _release(bench, route)
    bench.step = "Check the unchanged domain and the second domain without an explicit port"
    _expect(first, "/index.html", sites, 200, "default")
    _expect(second, "/site/index.html", sites, 200, "alternate")
    bench.api("PATCH", route, 200, {"domains": f"http://{first},http://{second}:8080/site"})
    _release(bench, route)
    _expect(second, "/site/index.html", sites, 200, "default")


def test_PRCQ_70(bench):
    """Keep the root site public when Caddy applies basic auth to a neighboring path."""
    _start_caddy(bench)
    hostname = _hostname()
    _, root, _ = _site(bench, f"http://{hostname}")
    protected_route, private, _ = _site(bench, f"http://{hostname}/members", is_stripprefix_enabled=True)
    sites = {"root": root, "members": private}
    _expect(hostname, "/index.html", sites, 200, "root")
    _expect(hostname, "/members/index.html", sites, 200, "members")
    auth = ("fixture", name() + name())
    bench.api("PATCH", protected_route, 200, {
        "is_http_basic_auth_enabled": True,
        "http_basic_auth_username": auth[0], "http_basic_auth_password": auth[1]})
    _release(bench, protected_route)
    bench.step = "Check the protected path with and without the fixture password"

    denied, denied_reply = _observe(hostname, "/members/index.html", sites, 401, "none")
    signed_in, signed_in_reply = _observe(hostname, "/members/index.html", sites, 200, "members", auth=auth)
    bench.step = "Open the root website without credentials"
    public, during = _observe(hostname, "/index.html", sites, 200, "root")
    bench.api("PATCH", protected_route, 200, {"is_http_basic_auth_enabled": False})
    _release(bench, protected_route)
    restored, after = _observe(hostname, "/index.html", sites, 200, "root")
    check(denied and signed_in and public and restored,
          f"Protected path without credentials: {denied_reply}. With credentials: {signed_in_reply}. "
          f"Root with neighbor auth on: {during}. Root after neighbor auth off: {after}.")


def test_PRCQ_71(bench):
    """Keep a sibling path on the root website when Caddy mounts an app at a path."""
    _start_caddy(bench)
    hostname = _hostname()
    _, root, container = _site(bench, f"http://{hostname}")
    _write(container, "docs-old", root)
    _expect(hostname, "/docs-old/index.html", {"root": root}, 200, "root")
    _, docs, container = _site(bench, f"http://{hostname}/docs", is_stripprefix_enabled=False)
    _write(container, "docs", docs)
    _write(container, "docs-old", docs)
    sites = {"root": root, "docs": docs}
    _expect(hostname, "/docs/index.html", sites, 200, "docs")
    _expect(hostname, "/docs-old/index.html", sites, 200, "root")


def test_PRCQ_72(bench):
    """Keep root responses uncompressed when Caddy enables gzip only for a neighboring site."""
    _start_caddy(bench)
    hostname = _hostname()
    _, root, container = _site(bench, f"http://{hostname}", is_gzip_enabled=False)
    _write(container, "large", root * 256)
    _expect(hostname, "/large/index.html", {"root": root * 256}, 200, "root", gzip=False)
    nested, docs, container = _site(bench, f"http://{hostname}/docs",
                                    is_gzip_enabled=False, is_stripprefix_enabled=True)
    _write(container, "large", docs * 256)
    sites = {"root": root * 256, "docs": docs * 256}
    _expect(hostname, "/docs/large/index.html", sites, 200, "docs", gzip=False)
    bench.api("PATCH", nested, 200, {"is_gzip_enabled": True})
    container = _release(bench, nested)
    _write(container, "large", docs * 256)
    _expect(hostname, "/docs/large/index.html", sites, 200, "docs", gzip=True)
    _expect(hostname, "/large/index.html", sites, 200, "root", gzip=False)


def test_PRCQ_73(bench):
    """Keep the root website from redirecting when only a Caddy neighbor selects www."""
    _start_caddy(bench)
    bare = _hostname()
    www = "www." + bare
    _, root, _ = _site(bench, f"http://{bare},http://{www}", redirect="both")
    domains = f"http://{bare}/docs,http://{www}/docs"
    nested, docs, _ = _site(bench, domains, redirect="both", is_stripprefix_enabled=True)
    sites = {"root": root, "docs": docs}
    _expect(bare, "/index.html", sites, 200, "root")
    _expect(bare, "/docs/index.html", sites, 200, "docs")
    bench.api("PATCH", nested, 200, {"domains": domains, "redirect": "www"})
    _release(bench, nested)

    def redirects_to_www():
        reply = _http(bare, "/docs/index.html")
        return (reply is not None and reply.is_redirect
                and urlsplit(reply.headers.get("location", "")).hostname == www)

    wait(redirects_to_www, "a redirect to the fixture's www host below the nested path", 18)
    _expect(bare, "/index.html", sites, 200, "root")
