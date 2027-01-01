"""Interrupt work only on the disposable GitHub-hosted Docker runner."""
import os
import re
import json
import sqlite3
import subprocess
import time
from pathlib import Path

import httpx

from ci.security import postgres_query, sqlite_query

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import encoded
from ..running import database, host, inspect, service
from ..workloads import healthy, postgres, restart_coolify
from .test_copies import _mv_clone, _mv_db_command, _mv_running_status
from .test_import_restore import _start as _start_import
from .test_running_backups import _backup_file, _db, _executions as _backup_rows, _schedule, _successful
from .test_notifications import messages, webhook
from .test_running_parts import _cache, _executions as _task_rows, _part, _redis_port, _task, _web

ACTIVE = {"queued", "pending", "running", "in_progress", "in progress"}
REDIS = "redis:7.4.7-alpine"


def _runner():
    check(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted",
          "This case requires a disposable GitHub-hosted runner")
    endpoint = os.environ.get("DOCKER_HOST") or docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    check(endpoint == "unix:///var/run/docker.sock", "This case requires the runner's local Docker daemon")


def _api_ready(bench, timeout=55):
    def answers():
        try:
            return bench.http.get("version", timeout=3).status_code == 200
        except httpx.TransportError:
            return False

    wait(answers, "the Coolify API after interruption", timeout)


def _say(capsys, message):
    with capsys.disabled():
        print(message, flush=True)


def _php_observation(script):
    raw = docker("exec", "coolify", "php", "artisan", "tinker", "--execute", script)
    match = re.search(r"^PRRT (\{.*\})$", raw, re.M)
    check(match, "PHP did not return the requested diagnostic")
    return json.loads(match[1])


def _lock_probe(resource, kind):
    uuid = resource.rsplit("/", 1)[1]
    check(re.fullmatch(r"[a-zA-Z0-9-]+", uuid), "Unexpected fixture resource identifier")
    model, job = (("ScheduledDatabaseBackup", "DatabaseBackupJob") if kind == "database-backup"
                  else ("ScheduledTask", "ScheduledTaskJob"))
    script = (
        rf"$r=\App\Models\{model}::where('uuid','{uuid}')->firstOrFail(); "
        rf"$job=new \App\Jobs\{job}($r); $store=\Illuminate\Support\Facades\Cache::getStore(); "
        r"$key=$store->getPrefix().$job->middleware()[0]->getLockKey($job); "
        rf"$rows=\App\Models\ScheduledJobDelivery::where('job_type','{kind}')->where('resource_id',$r->id)->latest('id')->limit(4)->get(); "
        r"$skips=$rows->where('status','skipped')->pluck('uuid'); $logged=false; "
        r"foreach (glob(storage_path('logs/scheduled*.log')) as $file) { "
        r"foreach (file($file) ?: [] as $line) { foreach ($skips as $id) { "
        r"if (str_contains($line,$id) && str_contains($line,'previous run of this schedule is still running')) $logged=true; } } } "
        r'echo "PRRT ".json_encode(["key"=>$key,"ttl"=>$store->lockConnection()->ttl($key),'
        r'"occurrences"=>$rows->pluck("status"),"scheduled_log_reason"=>$logged]).PHP_EOL;'
    )
    return _php_observation(script)


def _after_php_lock(bench, capsys, resource, kind, rows, first):
    bench.step = "Read the surviving expiry on the fixture's overlap lock"
    initial = _lock_probe(resource, kind)
    _say(capsys, f"{kind}: key {initial['key']}, TTL {initial['ttl']}s, first execution {first['status']}")
    check(0 < initial["ttl"] <= 360, "The fixture does not have the expected expiring overlap lock")
    backup = kind == "database-backup"
    if backup:
        reply = bench.http.patch(resource, json={"backup_now": True})
    else:
        reply = bench.http.post(resource + "/execute", json={})
    _say(capsys, f"Manual retry returned HTTP {reply.status_code}; queued message={not backup and reply.status_code == 200}.")
    check(reply.status_code == 200, "The API refused the immediate manual retry")
    time.sleep(12)
    check(len(rows(bench, resource)) == 1, "The immediate retry produced an execution despite the held lock")
    _say(capsys, "The manual retry left no new execution row or execution message.")
    bench.step = "Observe a real scheduled occurrence before the overlap lock expires"
    bench.api("PATCH", resource, 200, {"frequency": "* * * * *", "enabled": True})
    try:
        occurrence = wait(lambda: state if "skipped" in (state := _lock_probe(resource, kind))["occurrences"] else None,
                          "a scheduled occurrence skipped with the lock held", 85)
        _say(capsys, f"Scheduled occurrence state={occurrence['occurrences']}; "
             f"overlap reason found in scheduled log={occurrence['scheduled_log_reason']}.")
        check(occurrence["scheduled_log_reason"], "No scheduled log reason was found for the skipped occurrence")
        check(len(rows(bench, resource)) == 1, "The scheduled occurrence created an execution before lock expiry")
    finally:
        bench.api("PATCH", resource, 200, {"enabled": False})
    bench.step = "Wait for natural Redis lock expiry without changing any key"
    current = _lock_probe(resource, kind)
    if current["ttl"] >= 0:
        time.sleep(current["ttl"] + 2)
    check(_lock_probe(resource, kind)["ttl"] == -2, "The isolated lock did not expire")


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


def _interrupted_backup(bench, abrupt, capsys=None):
    _runner()
    route, container = _db(bench)
    bench.step = "Block pg_dump on a fixture table before restarting Coolify"
    _pg_gate(container)
    try:
        schedule = _schedule(bench, route, **({"timeout": 60} if bench.php and not abrupt else {}))
        wait(lambda: _blocked_query(container), "pg_dump blocked on the fixture table", 20)
        _interrupt(bench, abrupt)
    finally:
        _release_pg(container)
    bench.step = "Check that the interrupted backup record reaches a terminal state"
    first = wait(lambda: _finished(_backup_rows(bench, schedule)), "a terminal backup record", 85)
    check(first["status"] in ("success", "failed"), "The interrupted backup has an unexpected terminal state")
    check(len(_backup_rows(bench, schedule)) == 1, "One backup request produced multiple records")
    # A backup can publish its result before releasing its overlap lock.
    if bench.php and not abrupt:
        _after_php_lock(bench, capsys, schedule, "database-backup", _backup_rows, first)
    else:
        time.sleep(5)
    bench.step = "Run a fresh backup on the same schedule"
    bench.api("PATCH", schedule, 200, {"backup_now": True})
    retry, = _successful(bench, schedule, previous=(first["uuid"],))
    _backup_file(retry)


def test_PRRT_58(bench, capsys):
    """Settle an active PostgreSQL backup after a graceful Coolify restart and retry it."""
    _interrupted_backup(bench, abrupt=False, capsys=capsys)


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


def _container_state(container):
    row = inspect(container)
    if not row:
        return "absent"
    state = row["State"]
    status = state["Status"]
    health = state.get("Health", {}).get("Status")
    return status + ("/" + health if health else "")


def test_PRRT_62(bench, capsys):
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
        response = bench.http.post(route + "/start", json={})
        _say(capsys, f"First activity={result['status']}; retry HTTP {response.status_code}")
        check(response.status_code == 200, f"The retry was refused with HTTP {response.status_code}")
        retry = response.json().get("activity_id")
        check(retry, "The retry was accepted without an activity ID")
        started = time.monotonic()
        released = set()
        status = "unavailable"
        samples = []
        for seconds in range(0, 181, 5):
            time.sleep(max(0, started + seconds - time.monotonic()))
            if (row := inspect(gate)) and row["State"]["Running"] and row["Id"] not in released:
                try:
                    docker("exec", gate, "touch", "/tmp/prrt-release")
                    released.add(row["Id"])
                except subprocess.CalledProcessError:
                    pass
            status = bench.api("GET", f"{route}/activities/{retry}")["status"]
            sample = f"{seconds}s: activity={status}, gate={_container_state(gate)}, web={_container_state(web)}"
            samples.append(sample)
            _say(capsys, sample)
            if status not in ACTIVE:
                break
        check(status == "finished" and _container_state(web).startswith("running"),
              f"The retry did not finish with a running dependent container. {samples[0]} / {samples[-1]}")


def test_PRRT_63(bench, capsys):
    """Settle a running task after a Coolify crash and run the task again."""
    _runner()
    route, (web,) = service(bench, "services:\n" + _web("web", name()), "web")
    cid = web["Id"]
    command = ("echo started >> /tmp/prrt-task-runs; "
               "for i in $(seq 1 85); do test ! -f /tmp/prrt-task-release || exit 0; sleep 1; done; exit 7")
    task = _task(bench, route, command, container="web", timeout=10 if bench.php else 110)
    bench.api("POST", task + "/execute", 200, {})

    def entered():
        try:
            return docker("exec", cid, "cat", "/tmp/prrt-task-runs") == "started"
        except subprocess.CalledProcessError:
            return False

    bench.step = "Observe the scheduled command enter the real service container"
    try:
        wait(entered, "the scheduled command's first marker", 20 if bench.php else 65)
    except CheckFailed:
        rows = _task_rows(bench, task)
        diagnostics = [
            {"status": row.get("status") if row.get("status") in ACTIVE | {"success", "failed", "skipped"} else "unknown",
             "finished": bool(row.get("finished_at")), "has_message": bool(row.get("message"))}
            for row in rows
        ]
        _say(capsys, f"Initial task execution records: {diagnostics or 'none'}")
        raise CheckFailed(f"The task did not write its first marker. Execution records: {diagnostics or 'none'}") from None
    try:
        _interrupt(bench, abrupt=True)
    finally:
        docker("exec", cid, "touch", "/tmp/prrt-task-release")
    bench.step = "Check that one execution ends and the command ran once"
    first = wait(lambda: _finished(_task_rows(bench, task)), "the interrupted task to settle", 80)
    check(first.get("finished_at") and len(_task_rows(bench, task)) == 1 and entered(),
          "The interrupted task lacks a terminal record or ran more than once")
    settings = {"command": "echo retried >> /tmp/prrt-task-runs"}
    if bench.php:
        settings["timeout"] = 1
    bench.api("PATCH", task, 200, settings)
    if bench.php:
        _after_php_lock(bench, capsys, task, "scheduled-task", _task_rows, first)
    bench.api("POST", task + "/execute", 200, {})
    bench.step = "Check that the same task runs again"
    retry = wait(lambda: _finished([row for row in _task_rows(bench, task) if row["uuid"] != first["uuid"]]),
                 "the retry task to finish", 120)
    check(retry["status"] == "success" and docker("exec", cid, "cat", "/tmp/prrt-task-runs") == "started\nretried",
          "The retry did not execute exactly once")


def _clone_queue(bench):
    if not bench.php:
        try:
            rows = bench.api("GET", "workers/failed-jobs").get("failed_jobs") or []
        except (CheckFailed, httpx.HTTPError):
            return {"failed": "unavailable"}
        failed = [row for row in rows if (row.get("class") or "").endswith(("GoVolumeTransfer", "VolumeCloneJob"))]
        return {"failed": len(failed), "failure_classes": [_clone_error_kind(row.get("error")) for row in failed]}
    return _php_observation(
        r"$redis=\Illuminate\Support\Facades\Redis::connection(config('queue.connections.redis.connection')); "
        r"$reserved=array_filter($redis->zrange('queues:high:reserved',0,-1),"
        r"fn($job)=>str_ends_with(json_decode($job,true)['displayName']??'','VolumeCloneJob')); "
        r"$failed=\Illuminate\Support\Facades\DB::table('failed_jobs')->where('payload','like','%VolumeCloneJob%')->count(); "
        r'echo "PRRT ".json_encode(["reserved"=>count($reserved),"failed"=>$failed,'
        r'"retry_after"=>config("queue.connections.redis.retry_after")]).PHP_EOL;')


def _clone_error_kind(error):
    text = (error or "").lower()
    found = []
    for category, phrases in (
        ("worker shutdown", ("worker stopped before the job finished",)),
        ("attempt budget", ("attempted too many times",)),
        ("SQLite lock", ("sqlite_busy", "sqlite_locked", "database is locked", "database table is locked")),
        ("database closed", ("database is closed",)),
        ("context canceled", ("context canceled", "context cancelled")),
        ("deadline", ("deadline exceeded", "timed out")),
    ):
        if any(phrase in text for phrase in phrases):
            found.append(category)
    return ", ".join(found) if found else "other" if text else "unavailable"


def _go_clone_starts(source):
    check(re.fullmatch(r"[a-zA-Z0-9-]+", source), "Unexpected fixture database identifier")
    sql = f"""
        SELECT id, created_at,
               CASE WHEN properties->>'status' IN ('queued','in_progress','finished','failed')
                    THEN properties->>'status' ELSE 'other' END,
               CASE WHEN properties->>'error' = 'Interrupted by a Coolify restart.' THEN 'startup interrupted'
                    WHEN properties->>'error' = 'Database start could not be queued.' THEN 'enqueue failed'
                    WHEN properties->>'error' IS NOT NULL THEN 'other error' ELSE 'no error' END
          FROM activity_log
         WHERE properties->>'operation' = 'database-start' AND properties->>'type_uuid' = '{source}'
         ORDER BY id DESC LIMIT 12
    """
    try:
        rows = sqlite_query(sql) if os.environ["DATABASE"] == "sqlite" else postgres_query(sql, "coolify")
        return {str(row[0]): tuple(row[1:]) for row in rows}
    except (CheckFailed, RuntimeError, OSError, sqlite3.DatabaseError, subprocess.SubprocessError):
        return None


def _clone_notice_state(notices):
    for notice in reversed(notices):
        message = notice.get("message") or ""
        if "volume data" not in message.lower() or "clone" not in message.lower():
            continue
        if "Start it manually." in message:
            return "start refused; manual start requested"
        if "Coolify started " in message and " again." in message:
            return "reported source start"
        return "clone failure without a restart result"
    return "no clone notice"


def _interrupted_clone(bench, capsys, abrupt):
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
    notice_path = webhook(bench)
    baseline = _clone_queue(bench)
    starts_before = None if bench.php else _go_clone_starts(source)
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
        _say(capsys, f"Clone queue before interruption: {_clone_queue(bench)}; initial counts: {baseline}")
        _interrupt(bench, abrupt=abrupt)
    finally:
        if (row := inspect(copier)) and row["State"]["Paused"]:
            docker("unpause", copier)
    bench.step = "Observe the source, clone and queue after Coolify returns"
    started = time.monotonic()
    detail = ""
    last_notice = None
    for seconds in range(0, 361, 15):
        time.sleep(max(0, started + seconds - time.monotonic()))
        current = _container_state(source)
        saved = bench.api("GET", route).get("status")
        copied = bench.api("GET", clone).get("status")
        clone_state = _container_state(clone.split("/")[1])
        copy_state = _container_state(copier)
        notice = _clone_notice_state(messages(notice_path, "general"))
        start_detail = ""
        if not bench.php and (seconds in (0, 360) or notice != last_notice or current.startswith("running")):
            starts = _go_clone_starts(source)
            added = ("unavailable" if starts is None or starts_before is None else
                     {key: value for key, value in starts.items() if key not in starts_before})
            start_detail = f", new source start activities={added}"
        last_notice = notice
        detail = (f"{seconds}s: source={current}, saved={saved}, clone={clone_state}/{copied}, "
                  f"copy helper={copy_state}, queue={_clone_queue(bench)}, clone notice={notice}{start_detail}")
        _say(capsys, detail)
        if current.startswith("running"):
            break
    check(current.startswith("running"), "The clone source did not return in 6 minutes. " + detail)
    healthy(source)
    check(_mv_db_command("redis", source, ("GET", "prrt-clone")) == marker,
          "The recovered source lost its Redis marker")
    check(bench.api("GET", clone).get("uuid") == clone.split("/")[1], "The clone record disappeared")


def test_PRRT_64(bench, capsys):
    """Bring a running source database back after a Coolify crash during its volume clone."""
    _interrupted_clone(bench, capsys, abrupt=True)


def test_PRRT_67(bench, capsys):
    """Bring a running source database back after a graceful Coolify restart during its volume clone."""
    _interrupted_clone(bench, capsys, abrupt=False)


def _reboot_docker(bench):
    _runner()
    bench.step = "Restart Docker on the disposable GitHub runner"
    check(docker("info", "--format", "{{.LiveRestoreEnabled}}") == "false",
          "Docker live restore would bypass the resource restart check")
    stack = [name for name in ("coolify-db", "coolify-redis", "coolify")
             if (row := inspect(name)) and row["State"]["Running"]]
    check("coolify" in stack, "Coolify was not running before the Docker restart")
    result = subprocess.run(["sudo", "-n", "systemctl", "restart", "docker"],
                            capture_output=True, timeout=60, check=False)
    check(result.returncode == 0, "The runner could not restart Docker through systemd")
    bench.step = "Start the Coolify containers that ran before Docker restarted"
    for container in stack:
        docker("start", container)
        if container != "coolify":
            wait(lambda: (row := inspect(container)) and row["State"].get("Health", {}).get("Status") == "healthy",
                 f"{container} to become healthy", 65)
    bench.step = "Wait for the API after restoring the Coolify stack"
    _api_ready(bench, timeout=150)


def test_PRRT_65(bench):
    """Keep a stopped service part stopped and restore its running neighbor after a Docker restart."""
    _runner()
    compose = "services:\n" + _web("web", name()) + _web("worker", name())
    route, (web, worker) = service(bench, compose, "web", "worker")
    part = _part(bench, route, "worker")
    bench.step = "Wait for the initial service start to settle before stopping the worker"
    wait(lambda: (bench.api("GET", route).get("status") or "").startswith("running"),
         "running service status", 35)
    time.sleep(5)
    bench.step = "Stop the worker and observe its current container by name"
    bench.api("POST", part + "/stop", 200, {})
    worker_name = worker["Name"].lstrip("/")
    try:
        wait(lambda: not (row := inspect(worker_name)) or not row["State"]["Running"],
             "the worker to stop before the Docker restart", 55)
    except CheckFailed:
        status = bench.api("GET", part).get("status")
        raise CheckFailed(f"The worker did not stop. API status={status}, Docker={_container_state(worker_name)}") from None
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
