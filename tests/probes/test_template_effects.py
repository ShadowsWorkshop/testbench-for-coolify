"""Check user effects of bugs in shipped one-click templates.

PRRT-99 and PRTE-01/02 retain only Langflow's original PostgreSQL section
(templates/compose/langflow.yaml:31–43) in the same Coolify service. This avoids
pulling the Langflow app while keeping the image, credentials, storage and
service-wide actions under test. PHP StopService.php:104–112 removes containers.
PHP RestartService.php:18–24 and StartService.php:58–87,132–148 distinguish
Restart from Pull Latest. Go uses stopping/stopping.go:292–300,
lifecycle/lifecycle.go:124–126 and jobs/deploysvc/start.go:124–155.

PRTE-03 starts the complete Faraday template (templates/compose/faraday.yaml:
9–23,37–54). PHP bootstrap/helpers/parsers.php:3394–3419 and Go
backend/internal/compose/service.go:202–210 preserve the old mount target.

PRTE-04 retains the Swetrix API, Redis and ClickHouse sections of the same
template (templates/compose/swetrix.yaml:98–173). On a failed API readiness
check, one controlled restart enables Redis password authentication and uses an
authenticated Redis probe. PHP app/Actions/Service/StartService.php:29–57,74–87
and Go backend/internal/jobs/deploysvc/start.go:118–155 apply the Compose config.

The storage scan found one additional likely data-path error among the checked
database images: PostHog Elasticsearch uses /var/lib/elasticsearch/data
(templates/compose/posthog.yaml:2048–2059), while the image normally stores data
under /usr/share/elasticsearch/data. Temporal disables Elasticsearch at line
2072, so the template's user impact is unverified. Matches for Argilla, SigNoz
and Traccar differ only by a trailing slash. BookStack uses LinuxServer's
/config mount. SigNoz init-clickhouse and SuperPlane fleet-token are helper
jobs, not database servers. The scan used image-family defaults and explicit
data-path overrides; custom images still need image-specific verification.

The PHP tag and Go branch have no tracked instructions found for adding
Mosquitto's two MQTT proxy entry points. The template supplies the labels at
templates/compose/mosquitto.yaml:46–48 and links to upstream Mosquitto docs.
The stock proxy defines HTTP and HTTPS entry points at PHP
bootstrap/helpers/proxy.php:816–822 and Go backend/internal/proxy/config.go:294–300.
"""

import os
from pathlib import PurePosixPath
import re
import subprocess

import pytest

from ..bench import CheckFailed, check, docker, wait
from ..deployment import encoded
from ..running import inspect
from .test_interrupted_work import _runner, _say
from .test_templates import compose_text, create, location


def _create(bench, template):
    if not bench.php and os.environ.get("DATABASE") == "sqlite":
        pytest.skip("Go/SQLite one-click service creation is covered by #13207")
    _runner()
    return create(bench, location(bench), template)


def _raw(bench, route):
    value = compose_text(bench.api("GET", route).get("docker_compose_raw"))
    check(value, "The original template Compose file is missing")
    return value


def _keep_parts(bench, route, first_part):
    source = _raw(bench, route)
    header = re.search(r"(?m)^services:[ \t]*$", source)
    first = re.search(rf"(?m)^  {re.escape(first_part)}:[ \t]*$", source)
    check(header and first and header.end() < first.start(), "The expected sections changed in the template")
    # Keep every remaining section, including top-level volume declarations.
    bench.api("PATCH", route, 200, {"docker_compose_raw": encoded(source[:header.end()] + "\n" + source[first.start():])})


def _exec(container, *args):
    try:
        return docker("exec", container, *args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _activity(bench, route, reply, timeout=100):
    identifier = reply.get("activity_id")
    check(identifier, "Coolify did not return a deployment activity")

    def complete():
        status = bench.api("GET", f"{route}/activities/{identifier}")["status"]
        return status if status in {"finished", "failed", "error", "cancelled"} else None

    return wait(complete, "the service activity to finish", timeout)


def _postgres_ready(container):
    row = inspect(container)
    return row and row["State"]["Running"] and _exec(
        container, "sh", "-ec", 'pg_isready -q -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"') is not None


def _sql(container, statement):
    return _exec(container, "sh", "-ec",
                 'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -XwAtq -v ON_ERROR_STOP=1 '
                 '-U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"', "sh", statement)


def _data_mount(row):
    pgdata = next((entry[7:] for entry in row["Config"]["Env"] if entry.startswith("PGDATA=")), "")
    if not pgdata:
        return None
    mounts = [mount for mount in row["Mounts"] if PurePosixPath(pgdata).is_relative_to(mount["Destination"])]
    if not mounts:
        return None
    return max(mounts, key=lambda mount: len(mount["Destination"])).get("Name")


def _langflow(bench, capsys, action):
    route = _create(bench, "langflow")
    bench.step = "Keep the original PostgreSQL part and omit the Langflow app image"
    _keep_parts(bench, route, "postgres")
    container = "postgres-" + route.split("/")[1]
    bench.step = "Start the Langflow service through Coolify"
    start = bench.api("POST", route + "/start", 200, {})
    check(_activity(bench, route, start) == "finished", "Coolify could not start the template database")
    wait(lambda: _postgres_ready(container), "the initial PostgreSQL listener", 45)
    before = inspect(container)
    bench.step = "Write and verify one row in the real template database"
    check(_sql(container, "CREATE TABLE prrt_probe (value text); INSERT INTO prrt_probe VALUES ('preserved');") is not None,
          "The test row could not be written")
    check(_sql(container, "SELECT value FROM prrt_probe") == "preserved", "The initial row is missing")

    if action == "stop/start":
        bench.step = "Stop the service and wait for Coolify to remove the container"
        wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the saved running status", 45)
        bench.api("POST", route + "/stop", 200, {"docker_cleanup": False})
        wait(lambda: inspect(container) is None and not bench.api("GET", route)["status"].startswith("running"),
             "container removal and a stopped service status", 55)
        bench.step = "Start the same service without touching its volumes"
        reply = bench.api("POST", route + "/start", 200, {})
    else:
        bench.step = "Request " + action + " through the Coolify API"
        suffix = "?latest=true" if action == "pull latest" else ""
        reply = bench.api("POST", route + "/restart" + suffix, 200, {})

    bench.step = "Wait for Coolify to finish the requested lifecycle action"
    check(_activity(bench, route, reply) == "finished", "Coolify did not complete the lifecycle action")
    wait(lambda: _postgres_ready(container), "the returned PostgreSQL listener", 50)
    after = inspect(container)
    bench.step = "Read the saved row from the returned PostgreSQL server"
    exists = _sql(container, "SELECT to_regclass('public.prrt_probe') IS NOT NULL")
    check(exists in {"t", "f"}, "The returned PostgreSQL server did not answer the SQL check")
    value = _sql(container, "SELECT value FROM prrt_probe") if exists == "t" else None
    previous_mount, current_mount = _data_mount(before), _data_mount(after)
    same_volume = previous_mount == current_mount if previous_mount and current_mount else "unknown"
    detail = (f"action={action}, replaced={before['Id'] != after['Id']}, "
              f"same data volume={same_volume}, table present={exists == 't'}, row present={value == 'preserved'}")
    _say(capsys, detail)
    check(value == "preserved", "The row is missing after the Coolify lifecycle action. " + detail)


def test_PRRT_99(bench, capsys):
    """Keep the Langflow database row after Coolify Stop and Start."""
    _langflow(bench, capsys, "stop/start")


def test_PRTE_01(bench, capsys):
    """Keep the Langflow database row after Coolify Restart."""
    _langflow(bench, capsys, "restart")


def test_PRTE_02(bench, capsys):
    """Keep the Langflow database row after Coolify Pull Latest Images."""
    _langflow(bench, capsys, "pull latest")


def test_PRTE_03(bench, capsys):
    """Start the PostgreSQL part of the full Faraday template and check its readiness."""
    route = _create(bench, "faraday")
    container = "postgresql-" + route.split("/")[1]
    bench.step = "Start the full Faraday template using Coolify"
    bench.api("POST", route + "/start", 200, {})
    bench.step = "Read the PostgreSQL startup state and fixed error text"

    def outcome():
        row = inspect(container)
        if not row:
            return None
        state = row["State"]
        if _postgres_ready(container):
            return state["Status"], state["ExitCode"], "ready"
        try:
            logs = docker("logs", "--tail", "60", container, logs=True)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return None
        if state["Status"] in {"exited", "restarting", "dead"}:
            marker = next((phrase for phrase in ("Error: in 18+", "unused mount/volume",
                                                  "there appears to be PostgreSQL data")
                           if phrase in logs), "no known mount error")
            return state["Status"], state["ExitCode"], marker
        return None

    state, exit_code, marker = wait(outcome, "the Faraday PostgreSQL listener or a terminal startup state", 150)
    detail = f"postgres state={state}, exit code={exit_code}, result={marker}"
    _say(capsys, detail)
    check(marker == "ready", "The Faraday database did not start. " + detail)



def _swetrix_health(container):
    # This is the endpoint that the shipped template uses for the API health check.
    response = _exec(container, "node", "-e",
                     "fetch('http://127.0.0.1:5005/ping', {signal: AbortSignal.timeout(2000)})"
                     ".then(r => console.log(r.status)).catch(() => process.exit(1))")
    return response if response and response.isdecimal() else None


def _swetrix_observe(container, timeout):
    try:
        return wait(lambda: _swetrix_health(container) == "200", "the Swetrix API to return HTTP 200", timeout)
    except CheckFailed:
        return False


def _swetrix_auth_log(container):
    try:
        logs = docker("logs", "--tail", "100", container, logs=True).lower()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return any(marker in logs for marker in ("without any password configured", "no password is set",
                                               "wrongpass", "noauth authentication required"))


def _enable_cache_password(bench, route):
    source = _raw(bench, route)
    start = re.search(r"(?m)^  redis:[ \t]*$", source)
    end = re.search(r"(?m)^  clickhouse:[ \t]*$", source)
    check(start and end and start.end() < end.start(), "The Swetrix cache section changed")
    redis = source[start.end():end.start()]
    check("command:" not in redis and "redis-cli ping | grep PONG" in redis,
          "The template no longer uses the unauthenticated Redis configuration")
    redis = redis.replace("redis-cli ping | grep PONG",
                          'REDISCLI_AUTH="$$REDIS_PASSWORD" redis-cli ping | grep PONG')
    command = '\n    command: ["redis-server", "--requirepass", "${SERVICE_PASSWORD_REDIS}"]'
    bench.api("PATCH", route, 200, {"docker_compose_raw": encoded(
        source[:start.end()] + command + redis + source[end.start():])})


def test_PRTE_04(bench, capsys):
    """Check whether the template Redis login prevents the Swetrix API from answering."""
    route = _create(bench, "swetrix")
    bench.step = "Keep the original Swetrix API, Redis, and ClickHouse parts"
    _keep_parts(bench, route, "swetrix-api")
    uuid = route.split("/")[1]
    api = "swetrix-api-" + uuid
    bench.step = "Start the backend from the unchanged template sections"
    start = bench.api("POST", route + "/start", 200, {})
    status = _activity(bench, route, start, timeout=155)
    bench.step = "Read the real API HTTP reply before changing Redis"
    ready = _swetrix_observe(api, timeout=60 if status == "finished" else 8)
    auth_error = _swetrix_auth_log(api)
    _say(capsys, f"Original template: activity={status}, API HTTP 200={ready}, Redis auth log={auth_error}")
    if ready:
        return

    bench.step = "Configure Redis to accept the password supplied to the API"
    _enable_cache_password(bench, route)
    restart = bench.api("POST", route + "/restart", 200, {})
    status = _activity(bench, route, restart, timeout=100)
    bench.step = "Check that the API can start with Redis authentication enabled"
    fixed = _swetrix_observe(api, timeout=45 if status == "finished" else 8)
    new_auth_error = _swetrix_auth_log(api)
    detail = f"control activity={status}, API HTTP 200={fixed}, Redis auth log={new_auth_error}"
    _say(capsys, detail)
    if not (auth_error and fixed and not new_auth_error):
        pytest.skip("The readiness comparison did not isolate a Redis authentication failure")
    check(False, "The original template API did not answer until Redis accepted its password. " + detail)
