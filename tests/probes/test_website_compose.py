"""Verify public routes of Compose applications and services on the runner."""
from ..bench import CheckFailed, check, wait
from ..deployment import queue
from ..running import proxy
from .test_caddy import _start_caddy
from .test_compose_git import COMPOSE, _http_part, _publish, _terminal, git_http, register
from .test_maintenance import _hostname, _http
from .test_running_parts import _part
from .test_services import service


_PATHS = (("web", 8080, "/web"), ("worker", 8081, "/worker"))


def _compose():
    return "services:\n" + "".join(_http_part(part, port, part) for part, port, _ in _PATHS)


def _domains(hostname):
    return [{"name": part, "domain": f"http://{hostname}:{port}{path}"}
            for part, port, path in _PATHS]


def _release(bench, app):
    row = _terminal(bench, queue(bench, app), timeout=120)
    check(row["status"] == "finished", f"Compose deployment ended as {row['status']}")


def _answer(hostname, path, status, site, *, noindex=None):
    last = ("no response", "none", False)

    def matches():
        nonlocal last
        reply = _http(hostname, path)
        if reply is None:
            last = ("no response", "none", False)
            return False
        answered = reply.text if reply.text in ("web", "worker") else "none"
        blocked_indexing = "noindex" in reply.headers.get("x-robots-tag", "").lower()
        last = (f"HTTP {reply.status_code}", answered, blocked_indexing)
        return reply.status_code == status and answered == site and (noindex is None or noindex == blocked_indexing)

    try:
        wait(matches, "the expected proxy response", 20)
    except CheckFailed:
        flags = f", noindex {last[2]}" if noindex is not None else ""
        raise CheckFailed(f"Expected HTTP {status}, site {site}. Last answer: {last[0]}, site {last[1]}{flags}") from None


def test_PRCQ_74(bench, git_http, tmp_path):
    """Withdraw both Compose routes when the API clears the configured domain list."""
    proxy(bench)
    hostname = _hostname()
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _compose()})
    app = register(bench, repo, docker_compose_domains=_domains(hostname))
    _release(bench, app)
    _answer(hostname, "/web", 200, "web")
    _answer(hostname, "/worker", 200, "worker")
    bench.step = "Clear the Compose application's entire domain list and redeploy"
    bench.api("PATCH", f"applications/{app}", 200, {"docker_compose_domains": []})
    _release(bench, app)
    bench.step = "Request both former Compose paths"
    _answer(hostname, "/web", 404, "none")
    _answer(hostname, "/worker", 404, "none")


def test_PRCQ_76(bench):
    """Keep the other service part indexable when Caddy adds noindex to one path."""
    _start_caddy(bench)
    hostname = _hostname()
    route, _ = service(bench, _compose())
    for (part, _, _), entry in zip(_PATHS, _domains(hostname)):
        fields = {"url": entry["domain"]}
        if part == "worker":
            fields["noindex_domains"] = [entry["domain"]]
        bench.api("PATCH", _part(bench, route, part), 200, fields)
    bench.api("POST", route + "/start", 200, {})
    bench.step = "Read the indexing header on the configured service part"
    _answer(hostname, "/worker", 200, "worker", noindex=True)
    bench.step = "Read the indexing header on the sibling service part"
    _answer(hostname, "/web", 200, "web", noindex=False)
