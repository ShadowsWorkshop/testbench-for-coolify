"""Compare saved settings with the next deployment on the disposable runner."""
import os

import httpx

from ..bench import check, docker, name, wait
from ..deployment import create, queue, set_marker
from ..running import database, host, inspect, proxy

SECOND = 10 ** 9
MIB = 1024 ** 2
REDIS = "redis:7.4.7-alpine"


def _read(bench, route, fields):
    bench.step = "Read the saved settings through the API"
    row = bench.api("GET", route)
    settings = row.get("settings") or {}
    for key, expected in fields.items():
        actual = row.get("fqdn", row.get(key)) if key == "domains" else row.get(key, settings.get(key))
        check(str(actual) == str(expected), f"API readback differs for {key}")


def _save(bench, route, **fields):
    bench.step = "Save runtime settings"
    bench.api("PATCH", route, 200, fields)
    _read(bench, route, fields)


def _deploy(bench, route, old=None, expected="finished"):
    app = route.split("/")[1]
    job = queue(bench, app)
    bench.step = "Wait for the deployment result"

    def finished():
        status = bench.api("GET", "deployments/" + job)["status"]
        if status in ("queued", "in_progress"):
            return False
        check(status == expected, f"Expected deployment state {expected}, got {status}")
        return True

    wait(finished, "the deployment result", 38)
    if expected == "failed":
        return None
    bench.step = "Inspect the new running container"

    def container():
        ids = docker("ps", "--filter", f"label=coolify.applicationUuid={app}",
                     "--format", "{{.ID}}").splitlines()
        if len(ids) == 1:
            row = inspect(ids[0])
            if row and row["Id"] != old and row["State"]["Running"]:
                return row
        return None

    return wait(container, "one new running container", 8)


def _app(bench, **fields):
    host(bench)
    _, app, _, marker = create(bench)
    route = "applications/" + app
    defaults = dict(health_check_enabled=False)
    if fields.get("health_check_enabled"):
        defaults.update(health_check_interval=1, health_check_retries=5, health_check_start_period=0)
    _save(bench, route, **(defaults | fields))
    return route, marker, _deploy(bench, route)


def _http(bench, hostname, marker):
    bench.step = "Read the application through the proxy"

    def reply():
        try:
            res = httpx.get("http://127.0.0.1/", headers={"Host": hostname},
                            timeout=2, trust_env=False)
            return res.status_code == 200 and res.text == marker
        except httpx.TransportError:
            return False

    wait(reply, "the deployment marker through the proxy", 12)


def _health(row):
    return row["Config"].get("Healthcheck") or {}


def _healthy(row):
    check(row["State"].get("Health", {}).get("Status") == "healthy",
          "Docker did not mark the new container healthy")


def _redis_restart(bench, route, previous):
    bench.step = "Restart Redis after the API update"
    bench.api("POST", route + "/restart", 200, {})
    bench.step = "Inspect the restarted Redis container"

    def replacement():
        row = inspect(route.split("/")[1])
        return row if row and row["State"]["Running"] and row["Id"] != previous["Id"] else None

    return wait(replacement, "a replacement Redis container", 35)


def test_PRRT_01(bench):
    """Allow the saved HTTP 404 status in the health check after deployment."""
    route, _, old = _app(bench)
    _save(bench, route, health_check_enabled=True, health_check_path="/missing-prrt",
          health_check_return_code=404, health_check_interval=1, health_check_retries=4,
          health_check_start_period=0)
    _healthy(_deploy(bench, route, old["Id"]))


def test_PRRT_02(bench):
    """Use newly saved health check response text in the Docker health check."""
    route, marker, old = _app(bench)
    _save(bench, route, health_check_enabled=True, health_check_path="/",
          health_check_response_text=marker, health_check_interval=1, health_check_retries=4,
          health_check_start_period=0)
    row = _deploy(bench, route, old["Id"])
    _healthy(row)
    bench.step = "Read the response text match in the Docker health check"
    check(marker in " ".join(_health(row).get("Test") or []),
          "The Docker health command does not contain the saved response text")


def test_PRRT_03(bench):
    """Keep serving the old proxy response when the new health check body does not match."""
    proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    route, marker, old = _app(bench, domains="http://" + hostname, health_check_enabled=True)
    _http(bench, hostname, marker)
    app = route.split("/")[1]
    new_marker = name()
    set_marker(bench, app, new_marker)
    bench.step = "Read the changed deployment marker through the API"
    envs = bench.api("GET", route + "/envs")
    check(any(row.get("key") == "TEST_MARKER" and row.get("value") == new_marker for row in envs),
          "API readback differs for the deployment marker")
    _save(bench, route, health_check_response_text=marker, health_check_retries=2)
    _deploy(bench, route, expected="failed")
    bench.step = "Inspect the retained container"
    row = inspect(old["Id"])
    check(row and row["State"]["Running"], "The old container stopped after the failed update")
    _http(bench, hostname, marker)


def test_PRRT_04(bench):
    """Apply changed application health check interval and timeout in Docker."""
    route, _, old = _app(bench, health_check_enabled=True, health_check_timeout=2)
    _save(bench, route, health_check_interval=2, health_check_timeout=3)
    health = _health(_deploy(bench, route, old["Id"]))
    check(health.get("Interval") == 2 * SECOND and health.get("Timeout") == 3 * SECOND,
          "Docker health check interval or timeout differs from the saved settings")


def test_PRRT_05(bench):
    """Remove the Docker HTTP health check after disabling it on a running application."""
    route, _, old = _app(bench, health_check_enabled=True)
    _healthy(old)
    _save(bench, route, health_check_enabled=False)
    row = _deploy(bench, route, old["Id"])
    check(not _health(row).get("Test") or _health(row)["Test"] == ["NONE"],
          "Docker still has an active health command")


def test_PRRT_06(bench):
    """Apply unlimited memory swap after a running application had a finite swap limit."""
    route, _, old = _app(bench, limits_memory="128m", limits_memory_swap="256m")
    check(old["HostConfig"]["MemorySwap"] == 256 * MIB, "The initial swap limit is missing")
    _save(bench, route, limits_memory_swap="-1")
    config = _deploy(bench, route, old["Id"])["HostConfig"]
    check(config["Memory"] == 128 * MIB and config["MemorySwap"] == -1,
          "Docker did not apply unlimited swap with the existing memory limit")


def test_PRRT_07(bench):
    """Apply changed CPU shares to a running application on redeploy."""
    route, _, old = _app(bench, limits_cpu_shares=512)
    check(old["HostConfig"]["CpuShares"] == 512, "The initial CPU shares are missing")
    _save(bench, route, limits_cpu_shares=768)
    config = _deploy(bench, route, old["Id"])["HostConfig"]
    check(config["CpuShares"] == 768, "Docker did not apply the changed CPU shares")


def test_PRRT_08(bench):
    """Publish the saved UDP port without creating a TCP mapping."""
    route, _, old = _app(bench)
    _save(bench, route, ports_mappings="127.0.0.1:18771:18771/udp")
    bindings = _deploy(bench, route, old["Id"])["HostConfig"]["PortBindings"] or {}
    check(bindings.get("18771/udp") == [{"HostIp": "127.0.0.1", "HostPort": "18771"}],
          "Docker did not bind the saved loopback UDP port")
    check("18771/tcp" not in bindings, "Docker published an additional TCP port")


def test_PRRT_09(bench):
    """Publish every port in the saved range with the matching target port."""
    route, _, old = _app(bench)
    _save(bench, route, ports_mappings="127.0.0.1:18772-18773:8079-8080")
    bindings = _deploy(bench, route, old["Id"])["HostConfig"]["PortBindings"] or {}
    for target, port in ((8079, "18772"), (8080, "18773")):
        check(bindings.get(f"{target}/tcp") == [{"HostIp": "127.0.0.1", "HostPort": port}],
              f"Docker did not bind the expected range member for target port {target}")


def test_PRRT_10(bench):
    """Apply changed Redis health check interval and timeout on restart."""
    route, old = database(bench, "redis", REDIS)
    _save(bench, route, health_check_interval=4, health_check_timeout=3)
    health = _health(_redis_restart(bench, route, old))
    check(health.get("Interval") == 4 * SECOND and health.get("Timeout") == 3 * SECOND,
          "Redis health check interval or timeout differs from the saved settings")


def test_PRRT_11(bench):
    """Apply changed Redis memory reservation on restart."""
    route, old = database(bench, "redis", REDIS, limits_memory="128m", limits_memory_reservation="32m")
    _read(bench, route, dict(limits_memory="128m", limits_memory_reservation="32m"))
    check(old["HostConfig"]["MemoryReservation"] == 32 * MIB, "The initial reservation is missing")
    _save(bench, route, limits_memory_reservation="64m")
    config = _redis_restart(bench, route, old)["HostConfig"]
    check(config["MemoryReservation"] == 64 * MIB, "Docker did not apply the new Redis memory reservation")


def test_PRRT_12(bench):
    """Pin an existing Redis database to the saved available CPU after restart."""
    route, old = database(bench, "redis", REDIS)
    cpu = str(min(os.sched_getaffinity(0)))
    _save(bench, route, limits_cpuset=cpu)
    config = _redis_restart(bench, route, old)["HostConfig"]
    check(config["CpusetCpus"] == cpu, "Docker did not apply the saved Redis CPU set")
