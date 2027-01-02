"""Remove the line of a Compose file that excluded a service part from the status."""

from ..bench import check, name
from ..deployment import encoded
from ..running import host, inspect, service
from .test_image_reports import fixture_registry
from .test_running_parts import _part, _restart, _status, _stop, _web


def _compose(marker, line=""):
    return "services:\n" + _web("web", marker) + _web("worker", marker, line)


def _flag(bench, route):
    return bench.api("GET", _part(bench, route, "worker"))["exclude_from_status"]


def _removed(bench, line):
    """Compare a service that had the line once with a service that never had it."""
    host(bench)
    fixture_registry(bench)
    marker, rows = name(), {}
    for kind, extra in (("control", ""), ("edited", line)):
        rows[kind] = service(bench, _compose(marker, extra), "web", "worker")
    flags = [_flag(bench, rows[kind][0]) for kind in rows]
    check(flags == [False, True], f"Control failed. Excluded from the status without and with the line {flags}")

    for route, parts in rows.values():
        bench.step = "Save the Compose file without the line"
        bench.api("PATCH", route, 200, {"docker_compose_raw": encoded(_compose(marker))})
        # The status is saved after the first start has finished.
        _restart(bench, route, *parts)
    policies = [inspect("worker-" + route.split("/")[1])["HostConfig"]["RestartPolicy"]["Name"]
                for route, _ in rows.values()]
    check(policies == ["unless-stopped"] * 2, f"Control failed. Restart policies {policies}")
    after = _flag(bench, rows["edited"][0])

    for kind, (route, _) in rows.items():
        _status(bench, route, "running")
        _stop(bench, _part(bench, route, "worker"), "worker-" + route.split("/")[1])
    _status(bench, rows["control"][0], "degraded")
    bench.step = "Compare the status of both services with a stopped worker"
    status = bench.api("GET", rows["edited"][0])["status"]
    check(not after and status.split(":")[0] == "degraded",
          f"Actual: the line is removed, excluded from the status {after}. With a stopped worker the service shows "
          f"{status.split(':')[0]}, the service that never had the line shows degraded")


def test_PRPH_33(bench):
    """Count a service part again after restart no is removed from the Compose file."""
    # parsers.php:4022-4024, shared.php:4034 and compose/service.go:256 only set exclude_from_status.
    _removed(bench, '    restart: "no"\n')


def test_PRPH_34(bench):
    """Count a service part again after exclude_from_hc is removed from the Compose file."""
    _removed(bench, "    exclude_from_hc: true\n")
