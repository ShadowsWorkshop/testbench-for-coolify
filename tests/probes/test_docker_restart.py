"""Restart the local Docker daemon once per case on the disposable runner.

Source predictions for PHP v4.8.0-rc.2 and Go origin/laravel-go.
The checks read the status and flags used by the dashboard through the API.

76. Start a stopped service after a system update. Its external network
    should survive. PHP app/Models/Service.php:1904-1919 includes external
    networks. bootstrap/helpers/proxy.php:401-405 and app/Console/Commands/Init.php:308-325
    select the stopped stack's networks and remove ones with only the proxy.
    Go backend/internal/proxy/start.go:181-186,210-229,238-240 and
    backend/internal/operator/boot.go:270-283,289-303 do the same.
    Start only creates the stack network (app/Actions/Service/StartService.php:64-67,
    backend/internal/jobs/deploysvc/start.go:132-134).
77. Keep a worker stopped after Coolify applied the crash limit. With
    restart always the container can return and crash again. The stop
    is only requested on the first change of the saved limit flag.
    PHP app/Actions/Docker/GetContainersStatus.php:606-619, app/Traits/HasRestartLimit.php:21-24,47-56
    and app/Actions/Service/StopServiceApplication.php:24-31. Go backend/internal/containerstatus/
    stopped.go:89-104, resource.go:291-301 and backend/internal/stopping/service_part.go:54-60.
    The warning needs exited status (resources/views/components/application/restart-limit-warning.blade.php:3-9
    and backend/handlers/web/services/parts.go:186-187).
78. Interrupt a PostgreSQL SQL replacement, retry and back up all databases.
    Only the live restore script drops its temporary database. Startup ends
    the activity and queues file cleanup. An extra database can enter the
    next full backup. PHP app/Support/DatabaseImport/DatabaseImportCommandBuilder.php:370,378-389,
    app/Support/ResourceStartActivity.php:215-234,250-263, app/Listeners/CleanupDatabaseImport.php:142-161
    and app/Jobs/DatabaseBackupJob.php:773-775.
    Go backend/internal/databaseimport/scripts/postgresql_replace.sh:10-30,
    backend/internal/databaseops/databaseops.go:228-254, backend/internal/databaseimport/finished.go:79-101
    and backend/internal/jobs/backups/database_commands.go:148-151.
79. Keep SimStudio schedules running. Both releases use the cron part in
    templates/compose/simstudio.yaml:145-155. On-failure can leave cron down
    and exclude_from_hc hides that loss from the stack status. PHP
    bootstrap/helpers/parsers.php:3339,4022-4028 and app/Models/Service.php:484-491.
    Go backend/internal/compose/parser.go:365-370, service.go:255-257 and
    backend/internal/resourcestatus/status.go:45-56.
"""

from functools import wraps
import base64
import gzip
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time

import httpx
import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..running import inspect, proxy
from . import test_import_restore as imports
from . import test_running_backups as db
from . import test_running_parts as parts
from . import test_service_edits as services
from .test_compose_apps import docker_checked


class _Expired(RuntimeError):
    """Keep the deadline separate from readiness checks that catch CheckFailed."""


def _bounded(case):
    def expire(*_):
        raise _Expired

    @wraps(case)
    def run(bench):
        previous = signal.signal(signal.SIGALRM, expire)
        try:
            signal.alarm(146)
            check(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted",
                  "A disposable GitHub-hosted runner is required")
            endpoint = os.environ.get("DOCKER_HOST") or docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
            check(endpoint == "unix:///var/run/docker.sock", "The runner's local Docker daemon is required")
            check(docker("info", "--format", "{{.LiveRestoreEnabled}}") == "false",
                  "Docker live restore would leave the containers running")
            case(bench)
        except _Expired:
            raise CheckFailed("The current step was still pending after 146 seconds in this case") from None
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    return run


def _left():
    return signal.getitimer(signal.ITIMER_REAL)[0]


def _running(row):
    return bool(row and row["State"]["Running"] and not row["State"]["Restarting"])


def _online(bench):
    try:
        reply = bench.http.get("teams/current", timeout=2)
        return reply.status_code == 200 and reply.json().get("name") == bench.team
    except (httpx.TransportError, ValueError):
        return False


def _systemctl(action):
    try:
        return subprocess.run(["sudo", "-n", "systemctl", action, "docker"],
                              capture_output=True, timeout=38).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _restore_bench(bench, dependencies):
    # ci/compose.yml gives the harness no restart policy. Start only its
    # containers, never a proxy, application, database or worker under test.
    bench.step = "Wait for Docker and the test harness dependencies"
    if not _docker_ready():
        _systemctl("start")
        wait(_docker_ready, "the local Docker daemon", 12)
    for container in dependencies:
        if not _running(inspect(container)):
            docker_checked("A test harness dependency did not start", "start", container)
    if dependencies:
        wait(lambda: all(inspect(c)["State"]["Health"]["Status"] == "healthy" for c in dependencies),
             "the test harness database and Redis", 18)
    bench.step = "Wait for the authenticated Coolify API after Docker restarts"
    if not _running(inspect("coolify")):
        docker_checked("The test harness could not start Coolify", "start", "coolify")
    wait(lambda: _online(bench), "the authenticated Coolify API", 40)


def _docker_ready():
    try:
        return bool(docker("version", "--format", "{{.Server.Version}}"))
    except (OSError, subprocess.SubprocessError):
        return False


def _reboot(bench):
    dependencies = ["coolify-db", "coolify-redis"] if os.environ["DATABASE"] == "postgres" else []
    before = inspect("coolify")
    check(_running(before) and all(_running(inspect(c)) for c in dependencies) and _online(bench),
          "The test harness was not ready before the Docker restart")
    check(_left() > 52, "The setup left too little time to restart Docker safely")
    bench.step = "Restart Docker on the temporary runner"
    started = time.monotonic()
    try:
        restarted = _systemctl("restart")
    finally:
        try:
            _restore_bench(bench, dependencies)
        except (CheckFailed, OSError, subprocess.SubprocessError):
            # Retry a slow daemon or a harness container that exited during startup.
            _restore_bench(bench, dependencies)
    check(restarted and inspect("coolify")["State"]["StartedAt"] != before["State"]["StartedAt"],
          "The runner did not complete a Docker restart")
    return started


def _status(bench, route):
    state = (bench.api("GET", route).get("status") or "").split(":")[0]
    return state if state in ("running", "starting", "exited", "degraded", "restarting", "stopped") else "other"


def _start(bench, route):
    bench.step = "Start the service and read the activity result"
    activity = bench.api("POST", route + "/start", 200, {})["activity_id"]

    def done():
        state = bench.api("GET", f"{route}/activities/{activity}")["status"]
        return state if state in ("finished", "failed", "error", "cancelled", "closed", "killed") else None

    return wait(done, "the service start to end", 55)


def _joined(container, network):
    row = inspect(container)
    return _running(row) and network in row["NetworkSettings"]["Networks"]


@_bounded
def test_PRSJ_76(bench):
    """Keep the external network of a stopped service so it can start after a system update."""
    network, hostname = name(), parts._domain()
    bench.step = "Create a user-managed network and start the web service on it"
    original = docker_checked("Could not create the external network", "network", "create", "--attachable", network)
    route = services._stopped(bench, f"""services:
  web:
    image: nginx:1.29.4-alpine
    networks: [shared]
networks:
  shared:
    name: {network}
    external: true
""")
    web = "web-" + route.split("/")[1]
    check(_start(bench, route) == "finished" and _joined(web, network),
          "The service could not join the external network before the restart")
    parts._status(bench, route, "running")
    # A proxy start discovers the networks of running services. Starting
    # only a service connects an existing proxy to the stack network alone.
    if _running(inspect("coolify-proxy")) and not _joined("coolify-proxy", network):
        bench.api("POST", f"servers/{bench.server}/proxy/restart", 200, {})
    else:
        proxy(bench)
    wait(lambda: _joined("coolify-proxy", network), "the proxy on the shared network", 28)
    services._domain(bench, route, "web", "http://" + hostname + ":80")
    parts._restart(bench, route, inspect(web))
    parts._reply(hostname, "/", 200)
    parts._status(bench, route, "running")

    def exists():
        return original in docker("network", "ls", "--no-trunc", "--format", "{{.ID}}").splitlines()

    bench.step = "Stop the service without Docker cleanup and verify the external network still exists"
    bench.api("POST", route + "/stop", 200, {"docker_cleanup": False})
    wait(lambda: inspect(web) is None and _status(bench, route) == "exited", "a stopped web service", 20)
    check(exists() and _joined("coolify-proxy", network), "The network or proxy connection was lost before reboot")
    _reboot(bench)
    bench.step = "Check that the stopped service can use its original external network"
    until = time.monotonic() + 14
    while exists() and time.monotonic() < until:
        time.sleep(1)
    kept = exists()
    stopped = _status(bench, route)
    outcome = _start(bench, route)
    joined = _joined(web, network)
    if not kept and not joined and network not in docker("network", "ls", "--format", "{{.Name}}").splitlines():
        bench.step = "Recreate only the missing external network and retry the same service"
        docker_checked("The deleted external network could not be recreated", "network", "create", "--attachable", network)
        retry = _start(bench, route)
        raise CheckFailed(f"Service {stopped} after reboot. External network deleted, Start {outcome}. "
                          f"After recreating the network, Start {retry}, web connected {int(_joined(web, network))}")
    check(kept and stopped == "exited" and outcome == "finished" and joined,
          f"Service {stopped} after reboot, original network kept {int(kept)}, Start {outcome}, web connected {int(joined)}")
    parts._reply(hostname, "/", 200)


@_bounded
def test_PRSJ_77(bench):
    """Keep the crash limit in force for a service worker after Docker restarts."""
    route = services._stopped(bench, """services:
  worker:
    image: busybox:1.37.0
    init: true
    restart: always
    command: ["sh", "-ec", "while [ ! -f /tmp/fail ]; do sleep 1; done; rm /tmp/fail; exit 7"]
""")
    part = services._part(bench, route, "worker")
    worker = "worker-" + route.split("/")[1]
    bench.api("PATCH", part, 200, {"max_restart_count": 1})
    check(_start(bench, route) == "finished", "The worker failed to start")
    parts._status(bench, part, "running")
    bench.step = "Make the worker fail once and verify Coolify stops it at its restart limit"
    initial = inspect(worker)
    check(_running(initial) and initial["HostConfig"]["RestartPolicy"]["Name"] == "always",
          "The original worker is not running with its saved policy")

    def crash():
        docker_checked("The worker could not receive the test job", "exec", worker, "touch", "/tmp/fail")

    time.sleep(10)
    crash()

    def at_limit():
        row = inspect(worker)
        if row and row["State"]["Status"] == "exited" and row["RestartCount"] >= 1:
            saved = bench.api("GET", part)
            return saved.get("restart_limit_reached") and saved["status"].startswith("exited")

    wait(at_limit, "Coolify to stop the worker and set the restart limit warning", 72)
    started = _reboot(bench)
    bench.step = "Check the stopped worker and the saved limit after the system update"
    time.sleep(5)
    row = inspect(worker)
    if not _running(row):
        check(_status(bench, part) == "exited", "The worker is down but Coolify no longer shows exited")
        return
    # The policy can wake the worker. A second crash proves whether Coolify
    # still enforces the limit after the first stop was already recorded.
    count = row["RestartCount"]
    before = row["State"]["StartedAt"]
    crash()
    wait(lambda: (current := inspect(worker)) is None or current["State"]["StartedAt"] != before
         or current["State"]["Status"] == "exited", "the second worker failure", 8)
    end = time.monotonic() + min(67, _left() - 5)
    while time.monotonic() < end:
        row = inspect(worker)
        if row is None or row["State"]["Status"] == "exited":
            time.sleep(2)
            if not _running(inspect(worker)):
                return
        if _status(bench, part) == "running" and row and row["RestartCount"] > count:
            time.sleep(min(4, max(0, _left() - 3)))
            break
        time.sleep(2)
    row = inspect(worker)
    marked = bool(bench.api("GET", part).get("restart_limit_reached"))
    seconds = int(time.monotonic() - started)
    check(not _running(row), f"At {seconds}s the worker runs again after another crash. "
          f"Coolify shows {_status(bench, part)}, limit flag {int(marked)}, "
          f"Docker restarts {row['RestartCount'] if row else 0}, no manual start")


@_bounded
def test_PRSJ_78(bench):
    """Remove the temporary PostgreSQL database after an interrupted replacement and a successful retry."""
    route, container = db._db(bench, postgres_db="shop")

    def query(statement):
        return db._query(container, "postgresql", statement)

    def temporary():
        return int(query("SELECT count(*) FROM pg_database WHERE datname ~ '^coolify_restore_(new|old)_'"))

    bench.step = "Save a shop order and check for a clean database list"
    db._write_row(container, "postgresql")
    check(temporary() == 0 and query(db.READ) == db.BEFORE, "The initial database list or order is wrong")
    sql = "CREATE TABLE probe_data (marker text); INSERT INTO probe_data VALUES ('restored');\n"
    # Give the runner time to interrupt the restore inside the transaction.
    path = Path(imports._file(sql + "SELECT pg_sleep(120);\n"))
    try:
        job = imports._start(bench, route, str(path), replace_existing=True)
        bench.step = "Wait for the active SQL restore in its new database"
        wait(lambda: query("SELECT count(*) FROM pg_stat_activity WHERE datname ~ '^coolify_restore_new_' "
                           "AND wait_event = 'PgSleep'") == "1", "SQL running in the replacement database", 22)
        check(temporary() == 1 and query(db.READ) == db.BEFORE, "The replacement started in the wrong database")
        _reboot(bench)
        bench.step = "Check the interrupted activity and read the original order"
        db._sql_ready(container, "postgresql")
        status = imports._end(bench, route, job)
        check(status in ("failed", "error", "cancelled", "closed", "killed"),
              "The interrupted SQL replacement did not report failure")
        check(query(db.READ) == db.BEFORE, "The failed replacement lost the original order")
        after = temporary()
        # The activity can be final before the queued cleanup of its input.
        until = time.monotonic() + 10
        while time.monotonic() < until and db._exec(container, "find", "/tmp", "-name", "restore_*"):
            time.sleep(1)
        path.write_text(sql)
        db._restore(bench, route, str(path), replace_existing=True)
    finally:
        path.unlink(missing_ok=True)
    bench.step = "Verify the retry and look for the temporary database in a new full backup"
    check(query(db.READ) == "restored", "Retry finished without restoring the order")
    schedule = db._schedule(bench, route, dump_all=True)
    [row] = db._successful(bench, schedule)
    archive = db._host_output("cat", db._backup_file(row))
    dump = gzip.decompress(archive) if archive.startswith(b"\x1f\x8b") else archive
    check(re.search(rb'(?m)^CREATE DATABASE "?shop"? ', dump) and b"restored" in dump,
          "The full backup lacks the restored shop")
    copies = len(re.findall(rb'(?m)^CREATE DATABASE "?coolify_restore_(?:new|old)_', dump))
    left = temporary()
    files = len(db._exec(container, "find", "/tmp", "-name", "restore_*").splitlines())
    check(left == copies == 0, f"Original import {status}, original order safe, retry finished. Temporary databases "
          f"after reboot {after}, after retry {left}, in the next full backup {copies}, import files left {files}")


@_bounded
def test_PRSJ_79(bench):
    """Keep the SimStudio template's scheduled work running when its web server comes back."""
    bench.step = "Read the cron service from this release's SimStudio template"
    bundle = docker_checked("The release template file is unavailable", "exec", "coolify", "cat",
                            "/var/www/html/templates/service-templates-latest.json")
    source = base64.b64decode(json.loads(bundle)["simstudio"]["compose"]).decode()
    match = re.search(r"(?m)^  cron:\s*\n(?:    .*\n)+", source)
    check(match and "ghcr.io/simstudioai/cron:v0.9.66" in match[0], "The bundled cron image or section changed")
    # Keep the actual scheduler and its policy. A small receiver replaces
    # the heavy web app. Record only whether it received a scheduled call.
    receiver = """
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
marker = Path('/tmp/called')
marker.unlink(missing_ok=True)
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def do_GET(self):
        marker.touch()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(b'{}')
    do_POST = do_GET
server = HTTPServer(('', 3000), Handler)
server.serve_forever()
"""
    route = services._stopped(bench, f"""services:
  simstudio:
    image: python:3.12.11-alpine3.22
    init: true
    command: {json.dumps(["python", "-c", receiver])}
    healthcheck:
      test: ["CMD", "python", "-c", "import socket; socket.create_connection(('127.0.0.1',3000),1).close()"]
      interval: 2s
      timeout: 2s
      retries: 10
""" + match[0])
    cron = services._part(bench, route, "cron")
    web, worker = (part + "-" + route.split("/")[1] for part in ("simstudio", "cron"))

    def called():
        try:
            docker("exec", web, "test", "-f", "/tmp/called")
            return True
        except subprocess.CalledProcessError:
            return False

    check(_start(bench, route) == "finished", "The template scheduler did not start with the receiver")
    parts._status(bench, route, "running")
    bench.step = "Confirm the scheduler sends a real request before Docker restarts"
    wait(called, "a scheduled call from the SimStudio cron image", 66)
    old = inspect(web)
    check(_running(inspect(worker)) and _running(old), "The original scheduler or receiver stopped before reboot")
    started = _reboot(bench)
    bench.step = "Check that the web server and scheduled calls both return"

    def ready():
        row = inspect(web)
        return (_running(row) and row["State"]["StartedAt"] != old["State"]["StartedAt"]
                and row["State"]["Health"]["Status"] == "healthy")

    wait(ready, "the restarted web server to pass its health check", 18)
    observed = time.monotonic()
    end = observed + min(67, _left() - 4)
    while time.monotonic() < end:
        if _running(inspect(worker)) and called():
            return
        if not _running(inspect(worker)) and _status(bench, cron) == "exited":
            break
        time.sleep(2)
    up = _running(inspect(worker))
    state, part = _status(bench, route), _status(bench, cron)
    seconds = int(time.monotonic() - started)
    check(up, f"At {seconds}s the web server is healthy but scheduling is down. "
          f"Coolify shows service {state}, cron {part}, scheduled call received {int(called())}")
    if not called():
        if time.monotonic() - observed < 62:
            pytest.skip("Cron is running. Too little time remained to observe a full minute of scheduled calls")
        raise CheckFailed(f"At {seconds}s cron runs without a new scheduled call. "
                          f"Coolify shows service {state}, cron {part}")
