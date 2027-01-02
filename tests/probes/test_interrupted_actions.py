"""Repeat a normal operation with a restart of only Coolify on the disposable runner.

Source predictions under app/ (PHP v4.8.0-rc.2) and backend/internal/ (Go origin/laravel-go).
85. The worker stops each replica separately. Startup does not finish a partial stop.
    PHP Actions/Application/StopApplication.php:45-60,77-99 and Console/Commands/Init.php:105-145.
    Go stopping/application.go:122-134,167-182 and operator/boot.go:93-119.
86. Startup drops the schedule of a deleted database before the worker reads the
    backup filenames. PHP Console/Commands/CleanupStuckedResources.php:124-127,261-267,
    Models/ScheduledDatabaseBackup.php:68-70,144-159 and Jobs/DeleteResourceJob.php:197-208,232-240.
    Go cleanup/stuck.go:77-87,132-137 and jobs/misc/delete_backups.go:26-33,64-71.
87. Startup removes the service parts. The delete job needs them to find volumes and archives.
    PHP Console/Commands/CleanupStuckedResources.php:458-461, Models/ServiceApplication.php:88-93,
    Actions/Service/DeleteService.php:53-76 and Jobs/DeleteResourceJob.php:246-254.
    Go cleanup/stuck.go:30,96, jobs/misc/delete_rows.go:72-87, delete_resource.go:379-390
    and delete_backups.go:26-30.
88. A pre-deployment command runs in the live application. Startup ends its deployment
    and removes the helper. The command can still hold the application's database lock.
    PHP Jobs/ApplicationDeploymentJob.php:8151-8192, Console/Commands/Init.php:107-114,
    Jobs/CleanupHelperContainersJob.php:84-107. Go deploy/commands.go:74-92,
    operator/boot.go:311-324 and jobs/misc/containers.go:92-107.
"""

from contextlib import nullcontext
import json
import signal
import time

from .. import deployment
from ..bench import CheckFailed, check, docker, name, wait
from ..running import inspect, service
from . import test_coolify_start as startup
from . import test_running_backups as backups
from . import test_running_releases as releases
from . import test_static_sites as sites
from . import test_volume_restore as volumes
from .test_service_databases import _sql


def _budget(seconds):
    # Reserve time to report the final HTTP and Docker state before the alarm.
    return max(1, min(seconds, int(signal.getitimer(signal.ITIMER_REAL)[0]) - 9))


_SERVER = """import os, signal, sys, time
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
def stop(*args):
    Path('/tmp/stopping').touch()
    for _ in range(80):
        if Path('/tmp/drained').exists():
            break
        time.sleep(.25)
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
os.chdir('/tmp')
Path('index.html').write_text('online')
HTTPServer(('', 8080), SimpleHTTPRequestHandler).serve_forever()
"""


@startup._bounded
def test_PRSJ_85(bench):
    """Finish stopping both application replicas when Coolify restarts during the first shutdown."""
    signal.alarm(110)
    command = json.dumps(["python", "-c", _SERVER])
    app = sites._create(bench, "dockerfile", ports_exposes="8080", replicas=2, stop_grace_period=30,
                        dockerfile=deployment.encoded(f"FROM {volumes.IDLE}\nEXPOSE 8080\nCMD {command}\n"),
                        **(sites.HEALTH | {"health_check_command": "test -s /tmp/index.html"}))
    route = "applications/" + app
    for interrupt in (False, True):
        pair = sites._deploy(bench, app, 2)
        for row in pair:
            sites._page(bench, row, "/", "online")
        bench.step = "Stop both replicas and wait for the first to receive its shutdown signal"
        bench.api("POST", route + "/stop?docker_cleanup=false", 200, {})

        def stopping():
            return next((row for row in pair if releases.in_container(
                row, "sh", "-c", "test -f /tmp/stopping") == ""), None)

        first = wait(stopping, "a graceful shutdown in the first replica", 12)
        # The other replica has no pending requests. Let it exit as soon as it gets SIGTERM.
        for row in pair:
            if not interrupt or row["Id"] != first["Id"]:
                docker("exec", row["Id"], "touch", "/tmp/drained")
        if not interrupt:
            wait(lambda: not sites._rows(app) and bench.api("GET", route)["status"].startswith("exited"),
                 "a normal stop of both replicas", 18)
            continue
        startup._restart(bench)

    bench.step = "Check both replicas after the shutdown grace period"
    try:
        wait(lambda: not sites._rows(app), "both replicas to stop", _budget(32))
    except CheckFailed:
        pass
    rows = sites._rows(app)
    replies = [sites._direct(row, "/") for row in rows]
    online = sum(r is not None and r.status_code == 200 and r.text == "online" for r in replies)
    status = bench.api("GET", route)["status"].split(":")[0]
    if status not in ("running", "exited", "degraded", "stopping", "restarting"):
        status = "other"
    check(not rows, f"Stop left {len(rows)}/2 replicas running, {online} still serving the page, app status {status}")


def _delete(bench, route, container, path, interrupt):
    # GET already returns 404 while deletion waits. The worker removes the row last.
    kind, uuid = route.split("/")
    table = {"databases": "standalone_postgresqls", "services": "services"}[kind]
    count = f"SELECT count(*) FROM {table} WHERE uuid='{startup._id(uuid)}'"
    with startup._waiting(bench) if interrupt else nullcontext():
        bench.step = "Delete the resource including its volumes and backup files"
        bench.api("DELETE", route + "?delete_volumes=true&delete_backups=true&docker_cleanup=false")
        if interrupt:
            time.sleep(1.1)
            check(_sql(count + " AND deleted_at IS NOT NULL") == "1" and inspect(container)
                  and backups._file_exists(path), "The deletion did not wait with the container and backup present")
    bench.step = "Wait for permanent removal and check the files the user chose to delete"
    wait(lambda: _sql(count) == "0", "the worker to complete deletion", _budget(29))
    check(inspect(container) is None, "The resource disappeared from Coolify but the container remains")


@startup._bounded
def test_PRSJ_86(bench):
    """Delete the local PostgreSQL backup when Coolify restarts with database deletion queued."""
    signal.alarm(110)
    for interrupt in (False, True):
        route, uuid = backups._db(bench)
        backups._write_row(uuid, "postgresql")
        schedule = backups._schedule(bench, route)
        execution, = backups._successful(bench, schedule)
        path = backups._backup_file(execution)
        key = startup._id(schedule.split("/")[-1])
        count = f"SELECT count(*) FROM scheduled_database_backups WHERE uuid='{key}'"
        check(_sql(count) == "1", "Missing backup schedule before deletion")
        _delete(bench, route, uuid, path, interrupt)
        phase = "After restart" if interrupt else "Without restart"
        schedules = _sql(count)
        saved = backups._file_exists(path)
        size = backups._size(path) if saved else 0
        check(schedules == "0" and not saved,
              f"{phase}, database gone, schedules left {schedules}, local backup left {int(saved)} ({size} bytes)")


@startup._bounded
def test_PRSJ_87(bench):
    """Remove a service volume and its archive when Coolify restarts with service deletion queued."""
    signal.alarm(110)
    for interrupt in (False, True):
        route, (writer,) = service(bench, f"""services:
  writer:
    image: {volumes.IDLE}
    init: true
    command: ["sleep", "86400"]
    volumes:
      - orders:/probe
volumes:
  orders:
""", "writer")
        volume = releases.mounts(writer)["/probe"]
        check(volume["Type"] == "volume", "The service did not get a named volume")
        docker("exec", writer["Id"], "sh", "-ec", "printf order > /probe/order")
        schedule = volumes._schedule(bench, route, "/probe")
        row = volumes._execution(bench, schedule, volumes._start(bench, schedule))
        path = volumes._archive_path(row.get("filename"))
        with volumes._archive(row) as archive:
            member = volumes._members(archive).get("order")
            check(member and volumes._data(archive, member) == b"order", "Missing order in the service archive")
        _delete(bench, route, writer["Id"], path, interrupt)
        phase = "After restart" if interrupt else "Without restart"
        present = volume["Name"] in docker("volume", "ls", "-q").splitlines()
        order = startup._intact(volume["Source"] + "/order", b"order")
        saved = backups._file_exists(path)
        check(not (present or order or saved),
              f"{phase}, service gone, named volume left {int(present)}, saved order left {int(order)}, "
              f"local archive left {int(saved)}")


# A migration of the fixture application's own SQLite file. The first attempt
# waits inside the transaction. Its retry uses the same database straight away.
_MIGRATE = """import sqlite3, time
from pathlib import Path
folder = Path('/release-data')
db = sqlite3.connect(folder / 'orders.db', timeout=1)
try:
    db.execute('BEGIN IMMEDIATE')
except sqlite3.OperationalError as error:
    if 'locked' in str(error):
        (folder / 'busy').touch()
    raise
db.execute('CREATE TABLE IF NOT EXISTS revisions (id INTEGER PRIMARY KEY)')
db.execute('INSERT INTO revisions DEFAULT VALUES')
slow = Path('/tmp/slow')
if slow.exists():
    slow.unlink()
    Path('/tmp/writing').touch()
    for _ in range(320):
        if Path('/tmp/resume').exists():
            break
        time.sleep(.25)
db.commit()
Path('/tmp/committed').touch()
"""


def _revisions(row):
    count = releases.in_container(row, "python", "-c",
                                  "import sqlite3\n"
                                  "db = sqlite3.connect('file:/release-data/orders.db?mode=ro', uri=True)\n"
                                  "print(db.execute('SELECT count(*) FROM revisions').fetchone()[0])")
    return int(count) if count and count.isdecimal() else "unavailable"


def _begin_migration(bench, app, live, page):
    deployment.set_marker(bench, app, page)
    docker("exec", live["Id"], "touch", "/tmp/slow")
    job = deployment.queue(bench, app)
    bench.step = "Wait until the application migration has opened a write transaction"
    wait(lambda: releases.in_container(live, "sh", "-c", "test -f /tmp/writing") == "",
         "the pre-deployment migration to start", 17)
    check(releases.status(bench, job) == "in_progress", "The migration started outside an active deployment")
    return job


def _end(bench, job):
    def result():
        state = releases.status(bench, job)
        if state not in ("queued", "pending", "in_progress"):
            return state if state in ("failed", "finished", "cancelled", "cancelled-by-user") else "other"

    return wait(result, "a final deployment status", _budget(28))


@startup._bounded
def test_PRSJ_88(bench):
    """Retry a deployment after Coolify restarts during a database migration in the live application."""
    signal.alarm(110)
    image = deployment.DOCKERFILE + f"\nRUN echo {deployment.encoded(_MIGRATE)} | base64 -d > /migrate.py\n"
    app, marker = releases.prepare(bench, dockerfile=image)
    releases.storage(bench, app)
    live = releases.deploy_release(bench, app)
    releases.serves_in_container(bench, live, marker)
    releases.save(bench, app, pre_deployment_command="python /migrate.py")

    control, next_page = name(), name()
    job = _begin_migration(bench, app, live, control)
    docker("exec", live["Id"], "touch", "/tmp/resume")
    releases.completed(bench, job)
    live = releases.live_release(bench, app, previous=live["Id"])
    releases.serves_in_container(bench, live, control)
    check(_revisions(live) == 1, "The normal deployment did not save exactly one migration")

    job = _begin_migration(bench, app, live, next_page)
    try:
        startup._restart(bench)
        bench.step = "Check the interrupted deployment before retrying it"
        first = _end(bench, job)
        check(first in ("failed", "finished"), f"Interrupted deployment ended as {first}")
        retry = "not needed"
        if first == "failed":
            job = deployment.queue(bench, app)
            bench.step = "Check whether the previous command blocks the new migration"
            retry = _end(bench, job)
    finally:
        # Also release the earlier command when the retry fails.
        releases.in_container(live, "touch", "/tmp/resume")

    bench.step = "Compare the deployed page and the application's committed changes"
    row = releases.live_release(bench, app)
    busy = releases.in_container(row, "sh", "-c", "test -f /release-data/busy") == ""
    if busy:
        wait(lambda: releases.in_container(row, "sh", "-c", "test -f /tmp/committed") == "",
             "the original transaction to finish after the retry", 4)
    count = _revisions(row)
    page = startup._served(app, control, next_page) or "unavailable"
    check((first == "finished" or retry == "finished") and not busy and count == 2 and page == "new",
          f"Deployment {first}, retry {retry}, database lock on retry {int(busy)}, "
          f"live page {page}, committed revisions {count} of 2")
