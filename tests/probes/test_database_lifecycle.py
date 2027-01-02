"""Check standalone database changes against real connections and existing data.

PRTE-10 saves a Redis ACL that disables the default user and synchronizes the
connection username. The data and connection should survive Coolify Restart.
Docker should report the database as healthy once the named user can read it.
PHP app/Actions/Database/StartRedis.php:286–302,341–351 and Go
backend/internal/dbstart/redis.go:89–107,119–132 pass a password to the probe
without the username. The connection URLs use the saved username (PHP
app/Models/StandaloneRedis.php:311–323 and Go
backend/internal/apiview/database_fields.go:157–175).
"""

import secrets
import subprocess
import time

from ..bench import CheckFailed, check, wait
from ..deployment import encoded
from ..running import inspect
from .test_interrupted_work import _runner
from .test_running_engines import _create, _url


def _redis_cli(container, uri, *arguments):
    try:
        result = subprocess.run(
            ["docker", "exec", "-i", container, "sh", "-ec",
             'IFS="" read -r uri; exec redis-cli --no-auth-warning -e -u "$uri" "$@"',
             "redis-probe", *arguments],
            input=uri + "\n", text=True, capture_output=True, check=True, timeout=5,
        )
        return result.stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _running(container, old=None):
    row = inspect(container)
    return row if row and row["Id"] != old and row["State"]["Running"] else None


def _terminal_health(container):
    row = inspect(container)
    if row:
        health = row["State"].get("Health", {}).get("Status")
        if health in {"healthy", "unhealthy"}:
            return health
    return None


def test_PRTE_10(bench):
    """Keep Redis healthy after switching to a named ACL user and restarting."""
    _runner()
    deadline = time.monotonic() + 102

    def observe(probe, expected, limit):
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            raise CheckFailed("The Redis lifecycle observation window ended")
        return wait(probe, expected, min(limit, remaining))

    password = secrets.token_hex(16)
    username = "probe_operator"
    route, container = _create(bench, "redis", redis_password=password)
    bench.step = "Save short health check times before the first start"
    bench.api("PATCH", route, 200, {"health_check_enabled": True, "health_check_interval": 2,
                                    "health_check_timeout": 2, "health_check_retries": 2,
                                    "health_check_start_period": 0})
    bench.step = "Start Redis with its original credentials"
    bench.api("POST", route + "/start", 200, {})
    old = observe(lambda: _running(container), "the initial Redis container", 33)
    original, parsed = _url(bench, route, False, "redis")
    check(parsed.hostname == container, "The original connection has the wrong host")
    bench.step = "Write a key and verify the original connection and Docker health"
    observe(lambda: _redis_cli(container, original, "SET", "prte:probe", "present") == "OK",
            "a write through the original connection", 12)
    check(_redis_cli(container, original, "GET", "prte:probe") == "present", "The initial key is missing")
    observe(lambda: _terminal_health(container) == "healthy", "healthy Redis with the default user", 10)

    bench.step = "Save a persistent ACL and synchronize the advertised username"
    config = (f"appendonly yes\nuser default off\n"
              f"user {username} on >{password} ~* +@all\n")
    bench.api("PATCH", route, 200, {"redis_conf": encoded(config)})
    bench.api("PATCH", route + "/envs", 201, {"key": "REDIS_USERNAME", "value": username, "is_literal": True})
    updated, parsed = _url(bench, route, False, "redis")
    check(parsed.username == username and parsed.hostname == container, "The saved connection did not use the named user")

    # An immediate restart after Start can be dropped (#13176). Wait out that
    # window so this case measures the configuration of a real replacement.
    bench.step = "Restart Redis with the saved ACL"
    time.sleep(10)
    bench.api("POST", route + "/restart", 200, {})
    observe(lambda: _running(container, old["Id"]), "the replacement Redis container", 27)

    bench.step = "Compare real access with the replacement's health status"
    observe(lambda: _redis_cli(container, updated, "GET", "prte:probe") == "present",
            "the existing key through the named-user connection", 12)
    check(_redis_cli(container, original, "PING") is None, "The old default-user connection still works")
    health = observe(lambda: _terminal_health(container), "a final Redis health status", 12)
    check(health == "healthy", "The named-user connection reads the saved key, but Docker reports Redis unhealthy")
