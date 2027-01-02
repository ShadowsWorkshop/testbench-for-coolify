"""Check a Redis health probe after switching to a TLS-only listener."""

from time import monotonic

from ..bench import CheckFailed, check, wait
from ..running import inspect
from .test_running_engines import PASSWORD, _command, _create, _encoded, _ui_settings, _url


def _until(deadline, probe, expected):
    try:
        return wait(probe, expected, max(1, int(deadline - monotonic())))
    except CheckFailed as error:
        raise CheckFailed(f"Actual: {error}") from None


def _health(container, previous=None):
    row = inspect(container)
    if not row or row["Id"] == previous or not row["State"]["Running"]:
        return None
    health = row["State"].get("Health", {}).get("Status")
    if health in {"healthy", "unhealthy"}:
        return row["Id"], health
    return None


def _tls_ping(bench, route, container, deadline):
    value, _ = _url(bench, route, False, "rediss")
    client = ("exec", container, "redis-cli", "--no-auth-warning", "-e", "--raw",
              "--cacert", "/etc/redis/certs/coolify-ca.crt", "-u", value)
    _until(deadline, lambda: _command(*client, "PING") == "PONG",
           "a verified TLS reply using the advertised Redis URL")
    return client


def test_PRPH_19(bench):
    """Keep a working Redis database healthy when its plaintext port is disabled."""
    deadline = monotonic() + 60
    route, container = _create(bench, "redis", redis_password=PASSWORD)
    bench.step = "Enable TLS and keep the default plaintext listener for the control"
    _ui_settings("redis", container, enable_ssl="TRUE", health_check_enabled="TRUE",
                 health_check_interval=1, health_check_timeout=2,
                 health_check_retries=3, health_check_start_period=3)
    bench.api("POST", route + "/start", 200, {})
    _tls_ping(bench, route, container, deadline)
    previous, health = _until(deadline, lambda: _health(container), "the control health result")
    check(health == "healthy", "Actual: the Redis control answered over TLS but Docker marked it unhealthy")

    bench.step = "Stop Redis and save a configuration that disables plaintext connections"
    _until(deadline, lambda: bench.api("GET", route)["status"].startswith("running"), "the saved running status")
    bench.api("POST", route + "/stop?docker_cleanup=false", 200, {})
    _until(deadline, lambda: inspect(container) is None and bench.api("GET", route)["status"].startswith("exited"),
           "Redis to stop before the configuration change")
    bench.api("PATCH", route, 200, {"redis_conf": _encoded("port 0\n")})

    bench.step = "Start Redis with only its TLS listener"
    for attempt in range(2):
        status = bench.http.post(route + "/start", json={}).status_code
        check(status in {200, 409}, f"Actual: the Redis start returned HTTP {status}")
        try:
            _until(min(deadline, monotonic() + 8) if attempt == 0 else deadline,
                   lambda: inspect(container), "the replacement Redis container")
            break
        except CheckFailed:
            if attempt == 1 or monotonic() >= deadline:
                raise

    bench.step = "Check the advertised TLS connection and Docker health after restart"
    client = _tls_ping(bench, route, container, deadline)
    port_setting = _command(*client, "CONFIG", "GET", "port")
    check(port_setting == "port\n0", "Actual: Redis did not report that its plaintext port was disabled")
    _, health = _until(deadline, lambda: _health(container, previous), "the TLS-only Redis health result")
    check(health == "healthy", "Actual: Redis answers on the advertised TLS URL but Docker marks it unhealthy")
