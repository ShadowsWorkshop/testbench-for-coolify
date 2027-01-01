"""Interrupt work only on the disposable GitHub-hosted Docker runner."""
import os
import subprocess
import time
from pathlib import Path

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import encoded
from ..running import database, host, inspect, service
from ..workloads import healthy, postgres, restart_coolify
from .test_copies import _mv_clone, _mv_db_command, _mv_running_status
from .test_import_restore import _start as _start_import
from .test_running_backups import _backup_file, _db, _executions as _backup_rows, _schedule, _successful
from .test_running_parts import _closed, _executions as _task_rows, _part, _redis_port, _task, _web

ACTIVE = {"queued", "pending", "running", "in_progress", "in progress"}
REDIS = "redis:7.4.7-alpine"


def _runner():
    check(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted",
          "This case requires a disposable GitHub-hosted runner")
    endpoint = os.environ.get("DOCKER_HOST") or docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    check(endpoint == "unix:///var/run/docker.sock", "This case requires the runner's local Docker daemon")


def _api_ready(bench):
    def answers():
        try:
            return bench.http.get("version", timeout=3).status_code == 200
        except httpx.TransportError:
            return False

    wait(answers, "the Coolify API after interruption", 55)


def _interrupt(bench, abrupt):
    _runner()
    bench.step = "Restart only Coolify while the fixture operation is active"
    if abrupt:
        # A zero grace period kills the Coolify process, while Docker still starts it again.
        docker("restart", "-t", "0", "coolify")
    else:
        restart_coolify()
    _api_ready(bench)


def _finished(rows, uuid=None):
    return next((row for row in rows if (uuid is None or row["uuid"] == uuid)
                 and row["status"] not in ACTIVE), None)


def _pg_gate(container):
    postgres(container, "CREATE TABLE prrt_gate (id integer PRIMARY KEY)")
    command = ('PGPASSWORD="$POSTGRES_PASSWORD" PGAPPNAME=prrt-gate '
               'psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -XAtq -v ON_ERROR_STOP=1 '
               '-c "BEGIN; LOCK TABLE prrt_gate IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(110);"')
    docker("exec", "-d", container, "sh", "-ec", command)
    held = ("SELECT count(*) FROM pg_stat_activity a JOIN pg_locks l ON a.pid=l.pid "
            "WHERE a.application_name='prrt-gate' AND l.relation='prrt_gate'::regclass "
            "AND l.mode='AccessExclusiveLock' AND l.granted")
    wait(lambda: postgres(container, held) == "1", "the fixture transaction to hold its table lock", 12)


def _blocked_query(container):
    query = ("SELECT count(*) FROM pg_locks WHERE relation='prrt_gate'::regclass AND NOT granted")
    return int(postgres(container, query)) > 0


def _release_pg(container):
    postgres(container, "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name='prrt-gate'")


def _interrupted_backup(bench, abrupt):
    _runner()
    route, container = _db(bench)
    bench.step = "Block pg_dump on a fixture table before restarting Coolify"
    _pg_gate(container)
    try:
        schedule = _schedule(bench, route)
        wait(lambda: _blocked_query(container), "pg_dump blocked on the fixture table", 20)
        _interrupt(bench, abrupt)
    finally:
        _release_pg(container)
    bench.step = "Check that the interrupted backup record reaches a terminal state"
    first = wait(lambda: _finished(_backup_rows(bench, schedule)), "a terminal backup record", 85)
    check(first["status"] in ("success", "failed"), "The interrupted backup has an unexpected terminal state")
    check(len(_backup_rows(bench, schedule)) == 1, "One backup request produced multiple records")
    # A backup can publish its result before releasing its overlap lock.
    time.sleep(5)
    bench.step = "Run a fresh backup on the same schedule"
    bench.api("PATCH", schedule, 200, {"backup_now": True})
    retry, = _successful(bench, schedule, previous=(first["uuid"],))
    _backup_file(retry)


def test_PRRT_58(bench):
    """Settle an active PostgreSQL backup after a graceful Coolify restart and retry it."""
    _interrupted_backup(bench, abrupt=False)


def test_PRRT_59(bench):
    """Settle an active PostgreSQL backup after losing the Coolify process and retry it."""
    _interrupted_backup(bench, abrupt=True)


def _interrupted_import(bench, abrupt):
    _runner()
    route, container = _db(bench)
    path = Path("/tmp") / (name() + ".sql")
    retry = path.with_suffix(".retry.sql")
    path.write_text("INSERT INTO prrt_gate VALUES (1);\n")
    retry.write_text("INSERT INTO prrt_gate VALUES (2);\n")
    path.chmod(0o644)
    retry.chmod(0o644)
    try:
        bench.step = "Block the SQL import on a fixture table before restarting Coolify"
        _pg_gate(container)
        try:
            activity = _start_import(bench, route, str(path))
            wait(lambda: _blocked_query(container), "the import blocked on the fixture table", 20)
            _interrupt(bench, abrupt)
        finally:
            _release_pg(container)
        bench.step = "Check that the original import settles with consistent database contents"
        endpoint = f"{route}/imports/{activity}"
        old = wait(lambda: _finished([bench.api("GET", endpoint)]), "the original import to end", 80)
        count = postgres(container, "SELECT count(*) FROM prrt_gate WHERE id=1")
        if old["status"] == "finished":
            check(count == "1", "The successful import did not write its row")
        bench.step = "Retry the import with different SQL after the interruption"
        new = _start_import(bench, route, str(retry))
        endpoint = f"{route}/imports/{new}"
        result = wait(lambda: _finished([bench.api("GET", endpoint)]), "the next import to end", 35)
        check(result["status"] == "finished" and postgres(container, "SELECT count(*) FROM prrt_gate WHERE id=2") == "1",
              "The next import did not finish and write its fixture row")
    finally:
        path.unlink(missing_ok=True)
        retry.unlink(missing_ok=True)


def test_PRRT_60(bench):
    """Settle a blocked SQL import after a graceful Coolify restart and import again."""
    _interrupted_import(bench, abrupt=False)


def test_PRRT_61(bench):
    """Settle a blocked SQL import after losing the Coolify process and import again."""
    _interrupted_import(bench, abrupt=True)


def test_PRRT_62(bench):
    """Settle an interrupted service start while a Compose dependency waits for health."""
    _runner()
    server, project = host(bench), bench.project()
    compose = ("services:\n" + _web("gate", name(),
               "    healthcheck:\n      test: [CMD, test, -f, /tmp/prrt-release]\n"
               "      interval: 1s\n      retries: 90\n")
               + _web("web", name(), "    depends_on:\n      gate:\n        condition: service_healthy\n"))
    data = dict(project_uuid=project, environment_name="production", server_uuid=server,
                name=name(), docker_compose_raw=encoded(compose), instant_deploy=False)
    route = "services/" + bench.api("POST", "services", 201, data)["uuid"]
    uuid = route.split("/")[1]
    activity = bench.api("POST", route + "/start", 200, {})["activity_id"]
    endpoint = f"{route}/activities/{activity}"
    gate, web = "gate-" + uuid, "web-" + uuid
    bench.step = "Observe the service start waiting for its dependency"
    wait(lambda: (row := inspect(gate)) and row["State"]["Running"]
         and row["State"].get("Health", {}).get("Status") == "starting",
         "the running dependency before its health gate opens", 35)
    check(bench.api("GET", endpoint)["status"] in ACTIVE, "The service start ended before the interruption")
    try:
        _interrupt(bench, abrupt=True)
    finally:
        if (row := inspect(gate)) and row["State"]["Running"]:
            docker("exec", gate, "touch", "/tmp/prrt-release")
    bench.step = "Wait for the interrupted service activity to settle"
    result = wait(lambda: _finished([bench.api("GET", endpoint)]), "a terminal service start activity", 80)
    if result["status"] == "finished":
        wait(lambda: (row := inspect(web)) and row["State"]["Running"], "the dependent web container", 20)
    else:
        bench.step = "Retry service start after releasing the health gate"
        retry = bench.api("POST", route + "/start", 200, {})["activity_id"]
        wait(lambda: (row := inspect(gate)) and row["State"]["Running"], "the retried dependency", 20)
        docker("exec", gate, "touch", "/tmp/prrt-release")
        status = wait(lambda: _finished([bench.api("GET", f"{route}/activities/{retry}")]),
                      "a terminal retry", 30)["status"]
        check(status == "finished", "The service could not start after the interrupted activity")


def test_PRRT_63(bench):
    """Settle a running task after a Coolify crash and run the task again."""
    _runner()
    route, (web,) = service(bench, "services:\n" + _web("web", name()), "web")
    cid = web["Id"]
    command = ("echo started >> /tmp/prrt-task-runs; "
               "for i in $(seq 1 85); do test ! -f /tmp/prrt-task-release || exit 0; sleep 1; done; exit 7")
    task = _task(bench, route, command, container="web", timeout=110)
    bench.api("POST", task + "/execute", 200, {})

    def entered():
        try:
            return docker("exec", cid, "cat", "/tmp/prrt-task-runs") == "started"
        except subprocess.CalledProcessError:
            return False

    bench.step = "Observe the scheduled command enter the real service container"
    wait(entered, "the scheduled command's first marker", 20)
    try:
        _interrupt(bench, abrupt=True)
    finally:
        docker("exec", cid, "touch", "/tmp/prrt-task-release")
    bench.step = "Check that one execution ends and the command ran once"
    first = wait(lambda: _finished(_task_rows(bench, task)), "the interrupted task to settle", 80)
    check(first.get("finished_at") and len(_task_rows(bench, task)) == 1 and entered(),
          "The interrupted task lacks a terminal record or ran more than once")
    bench.api("PATCH", task, 200, {"command": "echo retried >> /tmp/prrt-task-runs"})
    bench.api("POST", task + "/execute", 200, {})
    bench.step = "Check that the same task runs again"
    retry = wait(lambda: _finished([row for row in _task_rows(bench, task) if row["uuid"] != first["uuid"]]),
                 "the retry task to finish", 25)
    check(retry["status"] == "success" and docker("exec", cid, "cat", "/tmp/prrt-task-runs") == "started\nretried",
          "The retry did not execute exactly once")


def test_PRRT_64(bench):
    """Bring a running source database back after Coolify stops during its volume clone."""
    _runner()
    route, _ = database(bench, "redis", REDIS)
    source = route.split("/")[1]
    healthy(source)
    _mv_running_status(bench, route)
    marker = name()
    check(_mv_db_command("redis", source, ("SET", "prrt-clone", marker)) == "OK", "Redis did not save its marker")
    _mv_db_command("redis", source, ("SAVE",))
    # Small files widen the local copy window without allocating a large data volume.
    docker("exec", source, "sh", "-ec",
           "mkdir -p /data/prrt-copy; for i in $(seq 1 12000); do : > /data/prrt-copy/$i; done")
    row = inspect(source)
    volume = next((mount.get("Name") for mount in row["Mounts"] if mount["Destination"] == "/data"), None)
    check(volume, "The source database has no persistent data volume to clone")
    clone = _mv_clone(bench, route)
    bench.step = "Pause the copy helper while the source database is stopped"
    copier = None
    deadline = time.monotonic() + 30
    while not copier and time.monotonic() < deadline:
        for cid in docker("ps", "-q", "--filter", f"volume={volume}").splitlines():
            row = inspect(cid)
            if not row or not any(mount["Destination"] == "/source" and mount.get("Name") == volume
                                  for mount in row["Mounts"]):
                continue
            try:
                docker("pause", cid)
                copier = cid
                break
            except subprocess.CalledProcessError:
                continue
        if not copier:
            time.sleep(0.15)
    check(copier, "The copy helper finished or never started before the interruption could be armed")
    try:
        check(not (row := inspect(source)) or not row["State"]["Running"],
              "The source was running while the clone helper was active")
        _interrupt(bench, abrupt=True)
    finally:
        if (row := inspect(copier)) and row["State"]["Paused"]:
            docker("unpause", copier)
    bench.step = "Wait for the clone flow to recover the source"
    wait(lambda: (row := inspect(source)) and row["State"]["Running"], "the source database to return", 60)
    healthy(source)
    check(_mv_db_command("redis", source, ("GET", "prrt-clone")) == marker,
          "The recovered source lost its Redis marker")
    check(bench.api("GET", clone).get("uuid") == clone.split("/")[1], "The clone record disappeared")


def _reboot_docker(bench):
    _runner()
    bench.step = "Restart Docker on the disposable GitHub runner"
    check(docker("info", "--format", "{{.LiveRestoreEnabled}}") == "false",
          "Docker live restore would bypass the resource restart check")
    result = subprocess.run(["sudo", "-n", "systemctl", "restart", "docker"],
                            capture_output=True, timeout=60, check=False)
    check(result.returncode == 0, "The runner could not restart Docker through systemd")
    _api_ready(bench)


def test_PRRT_65(bench):
    """Keep a stopped service part stopped and restore its running neighbor after a Docker restart."""
    _runner()
    compose = "services:\n" + _web("web", name()) + _web("worker", name())
    route, (web, worker) = service(bench, compose, "web", "worker")
    part = _part(bench, route, "worker")
    bench.api("POST", part + "/stop", 200, {})
    wait(lambda: not (row := inspect(worker["Id"])) or not row["State"]["Running"],
         "the worker to stop before the Docker restart", 25)
    _reboot_docker(bench)
    bench.step = "Compare the running and stopped service parts after Docker returns"
    wait(lambda: (row := inspect(web["Name"].lstrip("/"))) and row["State"]["Running"]
         and row["State"]["StartedAt"] != web["State"]["StartedAt"], "the web container to return", 40)
    time.sleep(4)
    row = inspect(worker["Name"].lstrip("/"))
    check(not row or not row["State"]["Running"], "The manually stopped worker started after the Docker restart")


def test_PRRT_66(bench):
    """Restore a running public Redis proxy after Docker restarts."""
    _runner()
    route, _ = service(bench, "services:\n" + _cache(), "cache")
    part = _part(bench, route, "cache", "databases")
    port = 18779
    bench.api("PATCH", part, 200, {"is_public": True, "public_port": port})
    wait(lambda: _redis_port(port), "Redis through its public proxy before Docker restarts", 30)
    proxy = part.rsplit("/", 1)[1] + "-proxy"
    old = inspect(proxy)
    check(old and old["State"]["Running"], "The initial public proxy is missing")
    _reboot_docker(bench)
    bench.step = "Verify the public Redis port after Docker restarts"
    wait(lambda: (row := inspect(proxy)) and row["State"]["Running"]
         and row["State"]["StartedAt"] != old["State"]["StartedAt"] and _redis_port(port),
         "the restarted public proxy to serve Redis replies", 45)
    check(bench.api("GET", part).get("is_public") is True, "The public access setting changed after Docker restarted")
