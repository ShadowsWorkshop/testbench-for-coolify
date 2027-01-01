"""Cases use real jobs. The only queue control is a PHP Horizon pause before dispatch."""
import json
import re
import subprocess
import time
from pathlib import Path

import httpx

from tests import deployment, running
from tests.bench import check, docker, name, wait
from tests.probes import test_copies as copies, test_import_restore as restores
from tests.probes import test_previews as previews
from tests.probes import test_queue as builds, test_running_backups as backups
from tests.probes import test_running_parts as parts, test_storage_backups as storage
from tests.probes import test_running_upkeep as upkeep
from tests.probes import test_volume_restore as volumes
from tests.workloads import postgres


ACTIVE = {"queued", "pending", "running", "in_progress", "in progress"}


def php(script):
    return docker("exec", "coolify", "php", "artisan", "tinker", "--execute", script)


def identifier(value):
    check(re.fullmatch(r"[a-zA-Z0-9-]+", value), "Unexpected fixture identifier")
    return value


def pause():
    docker("exec", "coolify", "php", "artisan", "horizon:pause")
    # Supervisors receive the pause asynchronously. Check the actual queued jobs below.
    time.sleep(3)


def redis(*args, db="0"):
    return docker("exec", "coolify-redis", "redis-cli", "-n", db, "--raw", *args)


def jobs(kind, queue="ready"):
    # Self-hosted Coolify uses high for crons and volume chains. Do not read out job arguments.
    suffix = "" if queue == "ready" else ":" + queue
    command = "LRANGE" if queue == "ready" else "ZRANGE"
    found = set()
    for key in redis("--scan", "--pattern", "*queues:high" + suffix).splitlines():
        for line in redis(command, key, "0", "-1").splitlines():
            row = json.loads(line)
            if row.get("data", {}).get("commandName", "").split("\\")[-1] == kind:
                found.add(row["uuid"])
    return found


def capture(kind, queue="ready"):
    ids = jobs(kind, queue)
    check(len(ids) == 1, "Expected one PHP job at the switch")
    return ids


def drained(report, kind, ids):
    # Import can wait for Horizon's last heartbeat, then for the next 15 s poll.
    def remaining():
        return ids & set().union(*(jobs(kind, q) for q in ("ready", "delayed", "reserved")))

    end = time.monotonic() + 42
    while (pending := remaining()) and time.monotonic() < end:
        time.sleep(2)
    report.count("php-pending", len(pending))
    report.expect(not pending, "handoff-incomplete")


def locks(kind):
    total = 0
    for db in ("0", "1"):
        for key in redis("--scan", "--pattern", "*overlap*" + kind + "-*", db=db).splitlines():
            total += int(redis("TTL", key, db=db)) > 0
    return total


def deployments(bench, s, phase, r):
    """MW-01. Replace Coolify with one deployment building and another waiting."""
    if phase == "PHP":
        r.step = "occupy server"
        bench.api("PATCH", "servers/" + bench.server, 201, {"concurrent_builds": 1})
        s.app = builds._app(bench)
        bench.api("PATCH", "applications/" + s.app, 200, {"health_check_host": "127.0.0.1",
                                                         "use_build_secrets": False})
        started = []
        s.busy, s.first = builds._held(bench, started, seconds=75)
        s.second = builds._queued(bench, started, s.app)
        s.history = []
    r.step = "deployment history"
    rows = [bench.api("GET", "deployments/" + uuid) for uuid in (s.first, s.second)]
    states = [row["status"] for row in rows]
    r.state("builder", states[0])
    r.state("waiting", states[1])
    if phase == "PHP":
        check(states == ["in_progress", "queued"], "Work already ended")
        return
    # Both versions explicitly fail interrupted deployments on startup.
    r.expect(states == ["failed", "failed"], "unexpected-recovery")
    r.expect(all(row.get("finished_at") for row in rows), "missing-end-time")
    r.step = "fresh deployment"
    marker = name()
    deployment.set_marker(bench, s.app, marker)
    fresh = deployment.queue(bench, s.app)
    deployment.wait_for_deployment(bench, fresh)
    s.history.append(fresh)
    finished = sum(builds._status(bench, uid) == "finished" for uid in s.history)
    r.count("fresh-finished", finished)
    r.expect(finished == len(s.history), "lost-deployment")
    r.step = "verify new container"
    deployment.verify(bench, s.app, marker)
    r.notes.append("http=200")
    r.expect(not deployment.containers(s.busy), "interrupted-build-started")
    r.expect(all(builds._status(bench, uid) == "failed" for uid in (s.first, s.second)), "replayed")


def web(bench, s):
    s.route, (row,) = running.service(bench, "services:\n" + parts._web("web", name()), "web")
    s.cid = row["Id"]
    parts._status(bench, s.route, "running")


def marks(s, filename):
    return docker("exec", s.cid, "sh", "-ec", f"if test -f /tmp/{filename}; then cat /tmp/{filename}; fi").splitlines()


def pending_tasks(bench, s, phase, r):
    """MW-02. Transfer one ready job and one job with a future due time."""
    if phase == "PHP":
        r.step = "create service tasks"
        web(bench, s)
        s.tasks = {label: parts._task(bench, s.route, "date +%s >> /tmp/" + label, container="web")
                   for label in ("ready", "delayed")}
        r.step = "pause and dispatch"
        pause()
        bench.api("POST", s.tasks["ready"] + "/execute", 200, {})
        uuid = identifier(s.tasks["delayed"].split("/")[-1])
        # Use Laravel's actual dispatch and serialization, including the encrypted command.
        result = php(rf'$task=\App\Models\ScheduledTask::where("uuid","{uuid}")->firstOrFail(); '
                     r'$due=now()->addSeconds(55); $job=new \App\Jobs\ScheduledTaskJob($task); '
                     r'\Illuminate\Support\Facades\Bus::dispatch($job->delay($due)); '
                     r'echo "DUE ".$due->timestamp.PHP_EOL;')
        s.due = int(re.search(r"^DUE (\d+)$", result, re.M)[1])
        s.ids = capture("ScheduledTaskJob") | capture("ScheduledTaskJob", "delayed")
        check(len(s.ids) == 2 and all(not marks(s, label) for label in s.tasks), "Not waiting")
        r.notes.append("ready=1 delayed=1 starts=0")
        return
    r.step = "task handoff"
    drained(r, "ScheduledTaskJob", s.ids)
    for label, task in s.tasks.items():
        r.step = "observe " + label
        end = max(time.time(), s.due if label == "delayed" else 0) + (24 if phase == "Go" else 4)
        while time.time() < end:
            rows = parts._executions(bench, task) or []
            if rows and all(row["status"] not in ACTIVE for row in rows):
                break
            time.sleep(1)
    # Count side effects after both jobs have had time to run, and again on return.
    for label, task in s.tasks.items():
        rows = parts._executions(bench, task) or []
        starts = marks(s, label)
        r.count(label + "-runs", len(starts))
        r.count(label + "-records", len(rows))
        r.expect(len(starts) == len(rows) == 1 and rows[0]["status"] == "success", label + "-delivery")
        if label == "delayed":
            r.expect(all(int(t) >= s.due for t in starts), "early")


def hold_task(bench, s, origin, r):
    r.step = "hold scheduled task"
    command = (f"echo start >> /tmp/{origin}; "
               f"for i in $(seq 1 145); do test ! -f /tmp/{origin}-release || exit 0; sleep 1; done; exit 7")
    task = parts._task(bench, s.route, command, container="web", timeout=160)
    bench.api("POST", task + "/execute", 200, {})
    wait(lambda: marks(s, origin) == ["start"], "service task to start", 35)
    row, = parts._executions(bench, task)
    check(row["status"] in ACTIVE, "Task ended before switch")
    s.task, s.old, s.origin = task, row["uuid"], origin
    r.count("held", 1)
    r.count("expiring-locks", locks("scheduled-task"))
    if origin == "php":
        s.ids = capture("ScheduledTaskJob", "reserved")
        r.count("reserved", len(s.ids))


def interrupted_task(bench, s, phase, r):
    """MW-03. Interrupt a real command in each direction, then retry the same task."""
    if phase == "PHP":
        r.step = "create service"
        web(bench, s)
        hold_task(bench, s, "php", r)
        return
    r.step = "release command"
    docker("exec", s.cid, "touch", "/tmp/" + s.origin + "-release")
    drained(r, "ScheduledTaskJob", s.ids)
    time.sleep(4)
    rows = parts._executions(bench, s.task)
    old = next((row for row in rows if row["uuid"] == s.old), {})
    starts = len(marks(s, s.origin))
    r.state("interrupted", old.get("status", "missing"))
    r.count("starts", starts)
    r.count("records", len(rows))
    r.count("locks-after", locks("scheduled-task"))
    r.expect(old.get("status") in ("success", "failed") and old.get("finished_at"), "unsettled")
    r.expect(starts == len(rows) == 1, "replayed-or-lost")
    r.step = "retry scheduled task"
    retry = s.origin + "-retry"
    bench.api("PATCH", s.task, 200, {"command": "echo done >> /tmp/" + retry})
    parts._execute(bench, s.task, "success")
    r.count("retry", len(marks(s, retry)))
    r.expect(marks(s, retry) == ["done"], "retry-effect")
    r.expect(len(marks(s, "php")) == 1, "php-task-replayed")
    if phase == "Go":
        hold_task(bench, s, "go", r)
    else:
        r.expect(s.origin == "go", "reverse-interruption-missing")


def _pg_gate(container):
    postgres(container, "CREATE TABLE mw_gate (id integer PRIMARY KEY)")
    command = ('PGPASSWORD="$POSTGRES_PASSWORD" PGAPPNAME=mw-gate '
               'psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -XAtq -v ON_ERROR_STOP=1 '
               '-c "BEGIN; LOCK TABLE mw_gate IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(175);"')
    docker("exec", "-d", container, "sh", "-ec", command)
    held = ("SELECT count(*) FROM pg_stat_activity a JOIN pg_locks l ON a.pid=l.pid "
            "WHERE a.application_name='mw-gate' AND l.relation='mw_gate'::regclass "
            "AND l.mode='AccessExclusiveLock' AND l.granted")
    wait(lambda: postgres(container, held) == "1", "the fixture transaction to hold its table lock", 12)


def _blocked_query(container):
    query = ("SELECT count(*) FROM pg_locks WHERE relation='mw_gate'::regclass AND NOT granted")
    return int(postgres(container, query)) > 0


def _release_pg(container):
    postgres(container, "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name='mw-gate'")


def interrupted_backup(bench, s, phase, r):
    """MW-04. Hold a PostgreSQL dump and check its history, lock and next real files."""
    if phase == "PHP":
        r.step = "hold dump"
        s.route, s.db = backups._db(bench)
        _pg_gate(s.db)
        s.schedule = backups._schedule(bench, s.route, timeout=140)
        wait(lambda: _blocked_query(s.db), "blocked dump", 25)
        row, = backups._executions(bench, s.schedule)
        check(row["status"] in ACTIVE, "Backup ended before switch")
        s.old, s.retries = row["uuid"], []
        s.ids = capture("DatabaseBackupJob", "reserved")
        r.state("dump", row["status"])
        r.count("reserved", len(s.ids))
        r.count("expiring-locks", locks("database-backup"))
        return
    r.step = "release dump"
    _release_pg(s.db)
    drained(r, "DatabaseBackupJob", s.ids)
    time.sleep(4)
    rows = backups._executions(bench, s.schedule)
    first = next((row for row in rows if row["uuid"] == s.old), {})
    r.state("interrupted", first.get("status", "missing"))
    r.count("records", len(rows))
    r.count("locks-after", locks("database-backup"))
    r.expect(first.get("status") in ("success", "failed"), "unsettled")
    r.expect({row["uuid"] for row in rows} == {s.old, *s.retries}, "changed-history")
    if first.get("status") == "success":
        backups._backup_file(first)
    r.step = "retry dump"
    bench.api("PATCH", s.schedule, 200, {"backup_now": True})
    retry, = backups._successful(bench, s.schedule, previous={row["uuid"] for row in rows})
    backups._backup_file(retry)
    s.retries.append(retry["uuid"])
    r.notes.append("retry-file=1")


def start_import(bench, s, number):
    path = Path("/tmp") / (name() + ".sql")
    path.write_text(f"INSERT INTO mw_gate VALUES ({number});\n")
    path.chmod(0o644)
    # The remote worker opens the file later. Keep it on this disposable host until the last phase.
    return restores._start(bench, s.route, str(path))


def import_status(bench, endpoint, r, *, settling):
    # Both import APIs derive finished_at from updated_at for these five process states.
    terminal = {"finished", "error", "killed", "cancelled", "closed"}
    end = time.monotonic() + 20
    row = bench.api("GET", endpoint)
    while settling and row["status"] in ACTIVE and time.monotonic() < end:
        time.sleep(1)
        row = bench.api("GET", endpoint)
    status = row["status"]
    r.state("import-api", status)
    r.count("terminal", status in terminal)
    r.finished_at(row.get("finished_at"))
    code = row.get("exit_code")
    if type(code) is int and 0 <= code <= 255:
        r.count("exit_code", code)
    else:
        r.notes.append("exit_code=null" if code is None else "exit_code=other")
    r.expect("finished_at" in row and bool(row["finished_at"]) == (status in terminal), "end-time-mismatch")
    if settling:
        r.expect(status in terminal, "unsettled" if status in ACTIVE else "unknown-import-state")
    return status


def interrupted_import(bench, s, phase, r):
    """MW-05. Correlate a blocked import with the actual committed rows after replacement."""
    if phase == "PHP":
        r.step = "hold SQL import"
        s.route, s.db = backups._db(bench)
        _pg_gate(s.db)
        activity = start_import(bench, s, 1)
        s.endpoint = f"{s.route}/imports/{activity}"
        wait(lambda: _blocked_query(s.db), "blocked import", 25)
        status = import_status(bench, s.endpoint, r, settling=False)
        check(status in ACTIVE, "Import ended before switch")
        r.notes.append("blocked=1")
        return
    r.step = "release SQL import"
    _release_pg(s.db)
    time.sleep(3)
    status = import_status(bench, s.endpoint, r, settling=True)
    r.step = "retry SQL import"
    number = 2 if phase == "Go" else 3
    new = start_import(bench, s, number)
    retry = restores._end(bench, s.route, new)
    r.state("retry", retry)
    actual = {int(n) for n in postgres(s.db, "SELECT id FROM mw_gate").splitlines()}
    r.count("original-row", 1 in actual)
    r.count("retry-rows", len(actual - {1}))
    r.expect((1 in actual) == (status == "finished"), "status-and-rows-disagree")
    r.expect(retry == "finished" and actual - {1} == set(range(2, number + 1)), "retry-data")


def clone(bench, s, phase, r):
    """MW-06. Transfer the complete stop, copy and restart chain for a running Redis."""
    command = copies._mv_db_command
    if phase == "PHP":
        r.step = "persist source"
        s.route, _ = running.database(bench, "redis", "redis:7.4.7-alpine")
        s.db = copies._mv_db_ready(bench, s.route, "redis")
        copies._mv_running_status(bench, s.route)
        s.before, s.changed = name(), name()
        command("redis", s.db, ("SET", "probe", s.before))
        check(command("redis", s.db, ("SAVE",)) == "OK", "Redis SAVE failed")
        check(command("redis", s.db, ("GET", "probe")) == s.before, "Missing source marker")
        s.initial = running.inspect(s.db)
        r.step = "queue clone"
        pause()
        s.copy = copies._mv_clone(bench, s.route)
        s.ids = capture("CallQueuedClosure")
        check(running.inspect(s.db)["State"]["Running"], "Source stopped before switch")
        r.notes.append("queued=1 source-running=1 persisted=1")
        return
    r.step = "clone handoff"
    drained(r, "CallQueuedClosure", s.ids)
    if phase == "Go":
        r.step = "resume clone source"
        copies._mv_resumed(bench, s.initial, lambda: running.inspect(s.db))
        copies._mv_db_ready(bench, s.route, "redis")
        r.step = "start copy"
        bench.api("POST", s.copy + "/start", 200, {})
    r.step = "read both volumes"
    target = copies._mv_db_ready(bench, s.copy, "redis")
    copies._mv_separate_volumes(running.inspect(s.db), running.inspect(target), "/data")
    current = command("redis", target, ("GET", "probe"))
    if phase == "Go":
        check(current == s.before, "Original data missing in copy")
        command("redis", target, ("SET", "probe", s.changed))
        check(command("redis", target, ("SAVE",)) == "OK", "Copy SAVE failed")
    r.expect(command("redis", target, ("GET", "probe")) == s.changed, "copy-data")
    r.expect(command("redis", s.db, ("GET", "probe")) == s.before, "source-data")
    r.notes.append("running=2 volumes=2")


def deletion(bench, s, phase, r):
    """MW-07. Finish a queued deletion while retaining the requested volume and its contents."""
    if phase == "PHP":
        r.step = "deploy mounted app"
        s.route, _ = copies._mv_create_app(bench)
        bench.api("PATCH", s.route, 200, {"health_check_host": "127.0.0.1"})
        copies._storage(bench, s.route, "/probe")
        app = running.redeploy(bench, s.route)
        s.marker, s.cid = name(), app["Id"]
        s.volume = copies._mv_volume_at(app, "/probe")
        check(s.volume, "No application volume")
        copies._mv_put_file(app, s.marker)
        check(copies._mv_get_file(app) == s.marker, "Marker not persisted")
        r.step = "queue deletion"
        pause()
        bench.api("DELETE", s.route + "?delete_volumes=false&docker_cleanup=false")
        s.ids = capture("DeleteResourceJob")
        check(running.inspect(s.cid)["State"]["Running"], "App already stopped")
        r.notes.append("queued=1 running=1")
    else:
        r.step = "remove container"
        drained(r, "DeleteResourceJob", s.ids)
        wait(lambda: running.inspect(s.cid) is None, "original container removed", 50)
        r.notes.append("removed=1")
    r.step = "read retained volume"
    r.expect(bench.http.get(s.route).status_code == 404, "app-visible")
    docker("volume", "inspect", s.volume)
    marker = docker("run", "--rm", "--network", "none", "--pull", "never", "--mount",
                    f"type=volume,source={s.volume},target=/probe,readonly", running.IMAGE, "cat", "/probe/marker")
    r.count("marker-retained", marker == s.marker)
    r.expect(marker == s.marker, "lost-volume-data")


def minio(bench, s):
    # Only this runner's Docker network and its loopback interface reach the fixture.
    storage.KEY, storage.SECRET = name(), name() + name()
    subprocess.run(["docker", "pull", storage.MINIO], check=True, capture_output=True, timeout=55)
    docker("run", "-d", "--network", "coolify", "--network-alias", "mw-minio.test",
           "-p", f"127.0.0.1:{storage.PORT}:9000", "-e", "MINIO_ROOT_USER=" + storage.KEY,
           "-e", "MINIO_ROOT_PASSWORD=" + storage.SECRET, storage.MINIO, "server", "/data")

    def ready():
        try:
            return storage._s3("GET", "/").status_code == 200
        except httpx.TransportError:
            return False

    wait(ready, "local object store", 22)
    s.bucket = name()
    check(storage._s3("PUT", "/" + s.bucket).status_code == 200, "Bucket creation")
    php(r'\App\Models\InstanceSettings::findOrFail(0)->forceFill('
        r'["webhook_allowed_internal_hosts"=>["mw-minio.test"]])->save();')
    settings = dict(name=name(), bucket=s.bucket, endpoint="http://mw-minio.test:9000", region="us-east-1",
                    key=storage.KEY, secret=storage.SECRET, use_path_style_endpoint=True)
    s.storage = bench.api("POST", "s3-storages", 201, settings)["uuid"]


def encrypted_storage(bench, s, phase, r):
    """MW-08. Read a new PostgreSQL dump from MinIO using the original PHP storage each time."""
    if phase == "PHP":
        r.step = "local MinIO"
        minio(bench, s)
        s.objects = {}
        s.route, _ = backups._db(bench)
    r.step = "validate saved storage"
    valid = bench.api("POST", f"s3-storages/{s.storage}/validate", 200, {}).get("valid") is True
    r.count("validated", valid)
    r.expect(valid, "storage-rejected")
    r.step = "upload dump"
    if phase == "PHP":
        s.schedule = storage._schedule(bench, s.route, save_s3=True, s3_storage_uuid=s.storage)
        previous = set()
    else:
        previous = {row["uuid"] for row in storage._rows(bench, s.schedule)}
        bench.api("PATCH", s.schedule, 200, {"backup_now": True})
    row = storage._finished(bench, s.schedule, previous=previous, timeout=65)
    r.state("backup", row["status"])
    r.step = "read uploaded dump"
    filename = row["filename"].lstrip("/")
    r.expect(filename not in s.objects, "object-overwritten")
    s.objects[filename] = int(row["size"])
    keys = set(storage._keys(s.bucket))
    r.count("objects", len(keys))
    r.expect(keys == set(s.objects), "unexpected-object-list")
    for key, size in s.objects.items():
        data = storage._object(s.bucket, key)
        r.expect(data.startswith(b"PGDMP") and len(data) == size, "incomplete-dump")


def legacy_names(bench, s, phase, r):
    """MW-09. Resolve PHP-normalized names by UUID and by name in the correct project."""
    if phase == "PHP":
        r.step = "create projects"
        first, second = bench.project(), bench.project()
        s.apps = []
        # PHP converts slashes to hyphens before inserting. Names must be unique within a project.
        for project, old in ((first, "legacy-blue"), (first, "legacy/red"), (second, "legacy/blue")):
            route = "projects/" + project
            r.step = "create environment"
            env = bench.api("POST", route + "/environments", 201, {"name": old})["uuid"]
            r.step = "attach application"
            data = dict(project_uuid=project, environment_uuid=env, server_uuid=bench.server,
                        name=name(), autogenerate_domain=False, docker_registry_image_name="localhost:5000/testbench",
                        docker_registry_image_tag="1", ports_exposes="8080")
            app = bench.api("POST", "applications/dockerimage", 201, data)["uuid"]
            s.apps.append((route, env, old.replace("/", "-"), app))
    for lookup in ("by-uuid", "by-name"):
        r.step = "resolve environment " + lookup
        matched = 0
        for route, env, saved, app in s.apps:
            key = env if lookup == "by-uuid" else saved
            row = bench.api("GET", route + "/" + key)
            matched += (row["uuid"] == env and row["name"] == saved
                        and [a["uuid"] for a in row["applications"]] == [app])
        r.count(lookup, matched)
        r.expect(matched == len(s.apps), lookup + "-mismatch")


def release_archive(helper):
    row = running.inspect(helper)
    if row and row["State"]["Paused"]:
        docker("unpause", helper)


def hold_archive(s):
    # Pause only this job's own short-lived archive helper, as in PRRT-68.
    end = time.monotonic() + 32
    while time.monotonic() < end:
        row = running.inspect("volume-backup-" + s.old)
        if row and row["State"]["Running"]:
            s.helper = row["Id"]
            s.after_switch.callback(release_archive, s.helper)
            docker("pause", s.helper)
            return
        time.sleep(0.1)
    check(False, "Missed archive helper")


def volume_ttl():
    # Exactly one volume schedule on this runner. Read the lock lifetime only.
    keys = redis("--scan", "--pattern", "*laravel-queue-overlap:volume-backup-*").splitlines()
    check(len(keys) <= 1, "Unexpected volume locks")
    return int(redis("TTL", keys[0])) if keys else -2


def volume_row(bench, s, uuid):
    rows = volumes._history(bench, s.schedule)
    return next((row for row in rows if row["uuid"] == uuid), {})


def verify_archive(row, marker):
    with volumes._archive(row) as archive:
        entry = volumes._members(archive).get("marker")
        check(entry and volumes._data(archive, entry) == marker.encode(), "Missing archived marker")


def local_schedule(bench, route, *, stop=False):
    path = storage._volume(bench, route, "/probe")
    limits = dict(retention_amount_locally=0, retention_days_locally=0, retention_max_storage_locally=0)
    saved = bench.api("PUT", path, 201, dict(frequency="0 0 * * *", enabled=False, save_s3=False,
                                             stop_during_backup=stop, **limits))
    check(all(float(saved[key]) == 0 for key in limits), "Unexpected retention limits")
    return path


def interrupted_volume(bench, s, phase, r):
    """MW-10. Interrupt a live local volume backup, then check its execution, lock and retries."""
    if phase == "PHP":
        r.step = "create live volume"
        route, s.app = volumes._app(bench)
        s.schedule = local_schedule(bench, route)
        r.step = "save an earlier good archive"
        before = name()
        copies._mv_put_file(s.app, before)
        baseline = volumes._start(bench, s.schedule)
        verify_archive(volumes._execution(bench, s.schedule, baseline), before)
        s.keep = {baseline: before}
        s.cleanup_allowed = False
        wait(lambda: volume_ttl() == -2, "first backup lock released", 10)
        # Archive names use whole seconds. Keep the next archive separate.
        time.sleep(1.1)
        s.marker = name()
        copies._mv_put_file(s.app, s.marker)
        # Keep compression busy long enough to catch the real archive container.
        docker("exec", s.app["Id"], "dd", "if=/dev/urandom", "of=/probe/fixture", "bs=1M", "count=32")
        r.step = "pause active archive"
        s.old = volumes._start(bench, s.schedule)
        hold_archive(s)
        s.ids = capture("VolumeBackupJob", "reserved")
        row = volume_row(bench, s, s.old)
        s.partial = volumes._archive_path(row["filename"])
        ttl = volume_ttl()
        r.count("good-archives", len(s.keep))
        r.state("original", row.get("status", "missing"))
        r.count("reserved", len(s.ids))
        r.count("lock-ttl-s", ttl)
        check(row.get("status") == "running" and ttl > 0, "Expected a running and locked backup")
        check(copies._mv_get_file(s.app) == s.marker, "Volume user unavailable")
        return

    r.step = "observe archive recovery"
    if phase == "Go":
        drained(r, "VolumeBackupJob", s.ids)
    else:
        reserved = s.ids & jobs("VolumeBackupJob", "reserved")
        r.count("php-reserved", len(reserved))
        r.expect(not reserved, "still-reserved")
    end = time.monotonic() + 20
    while True:
        original = volume_row(bench, s, s.old)
        ttl = volume_ttl()
        settled = (not original and s.cleanup_allowed) or (
            original.get("status") in ("success", "failed") and bool(original.get("finished_at")))
        if (settled and ttl == -2) or time.monotonic() >= end:
            break
        time.sleep(1)
    r.state("original", original.get("status", "missing"))
    if original:
        r.count("ended", bool(original.get("finished_at")))
    else:
        r.count("expected-cleanup", s.cleanup_allowed)
    r.count("lock-ttl-s", ttl)
    r.expect(settled, "unsettled")
    r.expect(ttl == -2, "lock-remains")
    r.expect(copies._mv_get_file(s.app) == s.marker, "volume-changed")
    if original.get("status") == "success":
        s.keep[s.old] = s.marker
    # Both versions remove a record without a remaining copy after a successful backup,
    # even with all retention limits disabled. Verify the failed file was actually removed.
    disposable = (original.get("status") == "failed" and settled and not original.get("s3_uploaded")
                  and original.get("local_storage_deleted") is True and not backups._file_exists(s.partial))
    if original.get("status") == "failed":
        r.count("partial-removed", disposable)
        r.expect(disposable, "failed-archive-remains")

    # A retry can be accepted but never create a record while the old lock survives.
    r.step = "retry volume backup"
    reply = bench.http.post(s.schedule + "/run", json={})
    r.count("retry-http", reply.status_code)
    retry = reply.json().get("execution_uuid") if reply.status_code == 200 else None
    fresh = retry and retry != s.old and retry not in s.keep
    r.expect(fresh, "retry-not-created")
    new = {}
    if fresh:
        end = time.monotonic() + 32
        while True:
            new = volume_row(bench, s, retry)
            if new.get("finished_at") or time.monotonic() >= end:
                break
            time.sleep(1)
    r.state("retry", new.get("status", "missing"))
    succeeded = new.get("status") == "success" and bool(new.get("finished_at"))
    r.expect(succeeded, "retry-incomplete")
    if succeeded:
        s.keep[retry] = s.marker
        s.cleanup_allowed |= disposable
    after = volume_row(bench, s, s.old)
    r.state("original-after-retry", after.get("status", "missing"))
    if after:
        r.expect(after.get("status") == original.get("status") and after.get("finished_at"), "original-changed")
    else:
        r.count("failed-record-cleaned", s.cleanup_allowed)
        r.expect(s.cleanup_allowed, "unexpected-history-loss")
    r.step = "verify all successful backups"
    for uuid, marker in s.keep.items():
        row = volume_row(bench, s, uuid)
        check(row.get("status") == "success" and row.get("finished_at"), "Lost successful backup")
        verify_archive(row, marker)
    r.count("good-archives", len(s.keep))


def preview_change(bench, s):
    before, s.marker = s.sha, name()
    s.sha = s.repo.pull(s.marker, parent=before)
    previews._pr(bench, s.repo, s.secret, "synchronize", s.sha, before=before)
    s.commits.append(s.sha)


def preview_update(bench, s, phase, r):
    """MW-11. Upgrade with a new commit waiting to update an open pull request preview."""
    if phase == "PHP":
        r.step = "deploy production and preview"
        s.repo = s.resources.enter_context(previews._repository(bench))
        s.route, s.secret = previews._application(bench, s.repo)
        s.live = previews._production(bench, s.route)
        s.marker = name()
        s.sha = s.repo.pull(s.marker)
        s.commits = [s.sha]
        previews._pr(bench, s.repo, s.secret, "opened", s.sha)
        previews._deployed(bench, s.route, s.sha, 1)
        previews._container(bench, s.route, 1, s.marker)
        s.preview = previews._preview(bench, s.route, 1)["uuid"]
        r.step = "queue preview update"
        pause()
        preview_change(bench, s)
        s.ids = capture("ProcessGithubPullRequestWebhook")
        r.notes.append("production=1 preview=1 queued-update=1")
        return

    r.step = "read preview after switch"
    if phase == "Go":
        drained(r, "ProcessGithubPullRequestWebhook", s.ids)
        previews._deployed(bench, s.route, s.sha, 1)
    previews._container(bench, s.route, 1, s.marker)
    r.expect(previews._preview(bench, s.route, 1)["uuid"] == s.preview, "preview-replaced")
    r.step = "publish next preview"
    preview_change(bench, s)
    previews._deployed(bench, s.route, s.sha, 1)
    previews._container(bench, s.route, 1, s.marker)
    r.expect(previews._preview(bench, s.route, 1)["uuid"] == s.preview, "new-preview-record")
    rows = [row for row in previews._history(bench, s.route) if int(row.get("pull_request_id") or 0) == 1]
    r.count("preview-deployments", len(rows))
    r.expect(len(rows) == len(s.commits) and {row.get("commit") for row in rows} == set(s.commits)
             and all(row["status"] == "finished" for row in rows), "missing-or-repeated-update")
    if phase == "return-PHP":
        r.step = "close preview"
        previews._pr(bench, s.repo, s.secret, "closed", s.sha)
        previews._closed(bench, s.route, 1)
        r.notes.append("closed=1")
    r.step = "check production"
    live = previews._container(bench, s.route, 0, "production")
    unchanged = live["Id"] == s.live["Id"] and live["State"]["StartedAt"] == s.live["State"]["StartedAt"]
    r.count("production-unchanged", unchanged)
    r.expect(unchanged, "production-restarted")


def stop_app(bench, s):
    bench.api("POST", s.route + "/stop", 200, {})
    wait(lambda: not deployment.containers(s.app_id)
         and bench.api("GET", s.route)["status"].startswith(("exited", "stopped")), "app stopped", 45)


def stopped_backup(bench, s, phase, r):
    """MW-12. A backup must leave an application stopped until the user starts it."""
    if phase == "PHP":
        r.step = "stop application with a saved file"
        s.route, app = volumes._app(bench)
        s.app_id = s.route.split("/")[1]
        s.marker = name()
        copies._mv_put_file(app, s.marker)
        s.schedule = local_schedule(bench, s.route, stop=True)
        stop_app(bench, s)
        r.step = "queue backup of stopped application"
        pause()
        s.first = volumes._start(bench, s.schedule)
        s.ids = capture("VolumeBackupJob")
        s.keep = {s.first: s.marker}
        check(not volume_row(bench, s, s.first) and not deployment.containers(s.app_id), "Backup started early")
        r.notes.append("stopped=1 queued-backup=1")
        return

    r.step = "check stopped application"
    r.expect(not deployment.containers(s.app_id), "started-during-switch")
    if phase == "Go":
        drained(r, "VolumeBackupJob", s.ids)
        r.step = "read queued backup by original ID"
        verify_archive(volumes._execution(bench, s.schedule, s.first), s.marker)
        wait(lambda: volume_ttl() == -2, "backup lock released", 10)
        time.sleep(1.1)
    r.step = "back up stopped application again"
    retry = volumes._start(bench, s.schedule)
    check(retry not in s.keep, "Reused backup execution")
    volumes._execution(bench, s.schedule, retry)
    s.keep[retry] = s.marker
    rows = volumes._history(bench, s.schedule)
    r.count("backups", len(rows))
    r.expect({row["uuid"] for row in rows} == set(s.keep), "changed-history")
    for uuid, marker in s.keep.items():
        verify_archive(volume_row(bench, s, uuid), marker)
    stopped = (not deployment.containers(s.app_id)
               and bench.api("GET", s.route)["status"].startswith(("exited", "stopped")))
    r.count("still-stopped", stopped)
    check(stopped, "Backup started the stopped application")
    r.step = "start and read original volume"
    result = bench.api("POST", s.route + "/start", 200, {})
    deployment.wait_for_deployment(bench, result["deployment_uuid"])
    app = wait(lambda: copies._mv_app_container(s.route), "running application", 25)
    check(copies._mv_get_file(app) == s.marker, "Volume changed while stopped")
    r.notes.append("started=1 file-intact=1")
    if phase == "Go":
        r.step = "write new file and stop before return"
        s.marker = name()
        copies._mv_put_file(app, s.marker)
        stop_app(bench, s)


def cleanup_records(bench, s):
    return [row for row in bench.api("GET", s.route + "/executions") if row["uuid"] not in s.before]


def cleanup_data(s, r):
    r.expect(not upkeep._exists("network", s.network), "unused-network-remains")
    check(upkeep._exists("volume", s.volume), "Unused volume removed")
    text = docker("run", "--rm", "--pull", "never", "--network", "none", "--mount",
                  f"type=volume,source={s.volume},target=/probe,readonly", running.IMAGE, "cat", "/probe/marker")
    r.expect(text == s.marker, "volume-data-changed")


def scheduled_cleanup(bench, s, phase, r):
    """MW-13. Keep unused volumes when an hourly Docker cleanup is queued during the upgrade."""
    if phase == "PHP":
        r.step = "prepare cleanup on disposable runner"
        s.route = "servers/" + bench.server + "/docker-cleanup"
        # Keep both the return image and the fixture image in use during Docker cleanup.
        image = docker("inspect", "-f", "{{.Config.Image}}", "coolify")
        docker("create", "--network", "none", "--entrypoint", "/bin/true", image)
        docker("run", "-d", "--name", "prup-fixture-image-guard", "--network", "none",
               "-e", "TEST_MARKER=guard", running.IMAGE)
        s.volume, s.network, s.marker = name(), name(), name()
        docker("volume", "create", s.volume)
        docker("run", "--rm", "--network", "none", "-v", s.volume + ":/probe", running.IMAGE,
               "sh", "-ec", 'printf "%s" "$1" > /probe/marker', "fixture", s.marker)
        docker("network", "create", s.network)
        r.step = "queue hourly cleanup"
        pause()
        s.before = {row["uuid"] for row in bench.api("GET", s.route + "/executions")}
        s.options = dict(docker_cleanup_frequency=f"{time.gmtime().tm_min} * * * *",
                         force_docker_cleanup=True, delete_unused_volumes=False, delete_unused_networks=True)
        bench.api("PATCH", s.route, 200, s.options)
        # Let PHP decide whether the schedule is due and create its normal delivery record.
        php(r'(new \App\Jobs\ScheduledJobManager("docker-cleanups"))->handle();')
        s.ids = capture("DockerCleanupJob")
        check(not cleanup_records(bench, s) and upkeep._exists("network", s.network), "Cleanup already ran")
        s.seen = set()
        r.notes.append("queued=1 unused-network=1 unused-volume=1")
        return

    r.step = "check scheduled cleanup"
    if phase == "Go":
        drained(r, "DockerCleanupJob", s.ids)
        wait(lambda: any(row.get("finished_at") for row in cleanup_records(bench, s)), "scheduled cleanup", 50)
    saved = bench.api("GET", s.route)
    r.expect(all(saved.get(k) == v for k, v in s.options.items()), "changed-cleanup-options")
    rows = cleanup_records(bench, s)
    r.count("before-retry", len(rows))
    r.expect(len(rows) == (1 if phase == "Go" else 2), "missing-or-repeated-cleanup")
    r.expect(s.seen <= {row["uuid"] for row in rows}, "missing-cleanup-history")
    cleanup_data(s, r)
    r.step = "run cleanup again"
    s.network = name()
    docker("network", "create", s.network)
    upkeep._cleanup(bench, s.route)
    cleanup_data(s, r)
    final = cleanup_records(bench, s)
    s.seen = {row["uuid"] for row in final}
    r.count("after-retry", len(final))
    r.expect(len(final) == len(rows) + 1 and {row["uuid"] for row in rows} <= s.seen, "retry-history")
    r.expect(all(row["status"] == "success" and row.get("finished_at") for row in final), "cleanup-incomplete")


CASES = {
    "MW-01": deployments, "MW-02": pending_tasks, "MW-03": interrupted_task,
    "MW-04": interrupted_backup, "MW-05": interrupted_import, "MW-06": clone,
    "MW-07": deletion, "MW-08": encrypted_storage, "MW-09": legacy_names,
    "MW-10": interrupted_volume, "MW-11": preview_update, "MW-12": stopped_backup,
    "MW-13": scheduled_cleanup,
}
