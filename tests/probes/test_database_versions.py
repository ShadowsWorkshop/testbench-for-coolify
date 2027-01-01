"""Database versions and recovery on the disposable runner.

Source predictions for PHP v4.8.0-rc.2 and Go origin/laravel-go.
PHP paths start in app/. Go paths start in backend/internal/ unless given in full.

52. Back up only shop on MongoDB 4. Restoring it should leave accounts
    alone. Both omit the database argument for this image. Replace can
    roll back both collections. PHP Jobs/DatabaseBackupJob.php:705-710 and
    Support/DatabaseImport/DatabaseImportCommandBuilder.php:560-563.
    Go jobs/backups/database_commands.go:222-236 and databaseimport/scripts/mongodb.sh:1,13.
    The selection is offered in resources/views/livewire/project/database/backup-edit/general.blade.php:82-85
    and backend/handlers/web/backups/database.go:412-413.
53. Import a valid PostgreSQL 17 backup of all databases on 15. A table
    uses IS JSON, which 15 cannot create. Report a failed restore if data
    is missing. Both allow psql to continue after SQL errors to handle
    existing roles. PHP Support/DatabaseImport/DatabaseImportCommandBuilder.php:413-416,433-440.
    Go databaseimport/scripts/postgresql_all.sh:10-18. First restore the same file on 17.
54. Set POSTGRES_DB before first start. The default backup and restore
    should use the same database. Startup and import use the container
    value, but backup falls back to the model. PHP Actions/Database/StartPostgresql.php:281-290,311,
    Jobs/DatabaseBackupJob.php:298-300 and Support/DatabaseImport/DatabaseImportCommandBuilder.php:397-400.
    Go dbstart/engines.go:131-138, jobs/backups/database.go:351-363 and databaseimport/commands.go:79-81.
55. Save a schedule with no selection. Change the initial database before
    first start. Expect the new default. Creation copies the old name into
    the schedule. PHP Http/Controllers/Api/DatabasesController.php:1273-1277,
    Livewire/Project/Database/CreateScheduledBackup.php:75-76 and Jobs/DatabaseBackupJob.php:296-300.
    Go backend/handlers/api/databases/backups.go:174-177 and jobs/backups/database.go:323-325,351-377.
    Default selection help for 54 and 55 appears in
    resources/views/livewire/project/database/backup-edit/general.blade.php:73-77
    and backend/handlers/web/backups/database.go:409-411. The initial name
    is editable before startup in database/postgresql/general.blade.php:37-40
    and resources/js/inertia/components/resource/sections/DatabaseGeneral.svelte:306-310.
56. Restart an existing 15 cluster on 17. Expect a clear failure if
    PostgreSQL cannot open it. Both announce startup after detached Compose
    returns. Check the activity, Docker and SQL, then recover on 15.
    PHP Actions/Database/StartPostgresql.php:228-233 and Services/DatabaseStartCommandExecutor.php:58-63.
    Go dbstart/start.go:124-126,299-307. Both majors use the same mount.
57. Pin a fresh PostgreSQL 18 by digest. Expect a working, persistent
    database. A digest has no major tag. The first digits after a colon
    can select the old data directory. PHP Rules/DockerImageFormat.php:40-41
    and Models/StandalonePostgresql.php:117-129. Go apiwrite/rule_docker_image_format.go:32-34
    and apiwrite/hooks_standalone_databases.go:91-116.
"""

import json
import os
import re
import time
from pathlib import PurePosixPath

from ci.security import postgres_query, sqlite_query

from ..bench import CheckFailed, check, docker, wait
from ..running import inspect
from . import test_import_restore as imports
from . import test_running_backups as db
from . import test_running_engines as engines
from . import test_schedules as schedules
from .test_compose_apps import docker_checked

PG = "postgresql"
PG15 = "postgres:15.15-alpine"
PG17 = "postgres:17.6-alpine"


def _import(bench, route, path, **fields):
    status = imports._import(bench, route, path, **fields)
    return status if status in ("finished", "failed", "error", "cancelled", "killed") else "other"


def _backup(bench, schedule):
    bench.step = "Wait for the local archive"

    def ended():
        return next((row for row in db._executions(bench, schedule)
                     if row["status"] in ("success", "failed", "skipped")), None)

    row = wait(ended, "a completed local backup", 100)
    check(row["status"] == "success", f"Local backup {row['status']}")
    return db._backup_file(row)


def _mongo(container, js):
    # MongoDB 4 ships the legacy shell. Return only the result of our own print.
    return db._exec(container, "sh", "-ec",
                    'mongo --quiet --norc --host 127.0.0.1 --authenticationDatabase admin '
                    '-u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --eval "$1"',
                    "query", js)


def test_PRSJ_52(bench):
    """Restore only the selected MongoDB 4 database and keep newer documents in the other one."""
    route, container = db._db(bench, "mongodb", "mongo:4.4.29")

    def snapshot():
        result = _mongo(container, """
            function revision(name) {
                var doc = db.getSiblingDB(name).orders.findOne({_id: 1});
                return doc ? doc.revision : 0;
            }
            print(revision('shop') + ',' + revision('accounts'));
        """).splitlines()
        labels = {"1": "original", "2": "newer", "0": "missing"}
        pair = result[-1].split(",") if result else []
        check(len(pair) == 2, "The MongoDB shell returned no pair of revisions")
        return tuple(labels.get(item, "other") for item in pair)

    bench.step = "Create one order in each database"
    _mongo(container, """
        db.getSiblingDB('shop').orders.insertOne({_id: 1, revision: 1});
        db.getSiblingDB('accounts').orders.insertOne({_id: 1, revision: 1});
    """)
    check(snapshot() == ("original", "original"), "One of the two original orders is missing")
    path = _backup(bench, db._schedule(bench, route, databases_to_backup="shop"))
    bench.step = "Change both orders after backing up only shop"
    _mongo(container, """
        db.getSiblingDB('shop').orders.updateOne({_id: 1}, {$set: {revision: 2}});
        db.getSiblingDB('accounts').orders.updateOne({_id: 1}, {$set: {revision: 2}});
    """)
    check(snapshot() == ("newer", "newer"), "One of the two changes is missing before restore")
    status = _import(bench, route, path, replace_existing=True)
    bench.step = "Read the selected and unselected orders after restore"
    shop, accounts = snapshot()
    check(status == "finished" and (shop, accounts) == ("original", "newer"),
          f"MongoDB 4 import {status}, selected order {shop}, unselected order {accounts}")


def _pg_row(container, target=""):
    try:
        if db._query(container, PG, "SELECT to_regclass('public.probe_data') IS NULL", target) == "t":
            return "no table"
        marker = db._query(container, PG, db.READ, target)
    except CheckFailed:
        return "unreadable"
    if marker == db.AFTER:
        return "changed"
    return marker if marker in ("sales", "postgres", "original", "control") else "other"


def test_PRSJ_53(bench):
    """Report an incomplete restore when PostgreSQL 15 cannot create a table from a full version 17 backup."""
    route, source = db._db(bench, image=PG17, postgres_user="salesowner", postgres_db="postgres")
    bench.step = "Save a plain row and a form with a PostgreSQL 17 JSON check"
    db._write_row(source, PG, marker="control")
    db._query(source, PG, """
        CREATE TABLE web_forms (payload text NOT NULL CHECK (payload IS JSON));
        INSERT INTO web_forms VALUES ('{"order":17}');
    """)
    path = _backup(bench, db._schedule(bench, route, dump_all=True))

    def form(container):
        try:
            if db._query(container, PG, "SELECT to_regclass('public.web_forms') IS NULL") == "t":
                return "no table"
            count = db._query(container, PG, """SELECT count(*) FROM web_forms WHERE payload = '{"order":17}'""")
        except CheckFailed:
            return "unreadable"
        return "present" if count == "1" else "missing"

    # Use distinct initial users so restoring source roles cannot replace the
    # account used to read the result. Both targets start with empty databases.
    control, same = db._db(bench, image=PG17, postgres_user="sameversion", postgres_db="postgres")
    status = _import(bench, control, path, dump_all=True)
    bench.step = "Check that the same file restores both rows on 17"
    plain, checked = _pg_row(same), form(same)
    check(status == "finished" and plain == "control" and checked == "present",
          f"Version 17 control import {status}, plain row {plain}, JSON form {checked}")
    target, older = db._db(bench, image=PG15, postgres_user="olderversion", postgres_db="postgres")
    status = _import(bench, target, path, dump_all=True)
    bench.step = "Compare the version 15 import result with the restored tables"
    if status in ("error", "failed"):
        return  # The target rejected an incompatible dump and reported it.
    plain, checked = _pg_row(older), form(older)
    check(status == "finished" and plain == "control" and checked == "present",
          f"Same file restored both rows on 17, import on 15 {status}, plain row {plain}, JSON form {checked}")


def _start_sales(bench, route, container):
    bench.step = "Start the database and verify the actual default database"
    bench.api("POST", route + "/start", 200, {})
    db._sql_ready(container, PG)
    check(db._query(container, PG, "SELECT current_database()") == "sales",
          "The running container did not select sales as its default")
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running database status", 60)
    bench.step = "Write distinct orders to sales and postgres"
    for target in ("sales", "postgres"):
        db._write_row(container, PG, target, marker=target)


def _archive_label(path):
    filename = PurePosixPath(path).name
    return next((label for label in ("sales", "postgres") if filename.startswith(f"pg-dump-{label}-")), "other")


def _selection(bench, schedule):
    collection, uuid = schedule.rsplit("/", 1)
    rows = bench.api("GET", collection)
    if isinstance(rows, dict):
        rows = rows["backups"]
    row = next((entry for entry in rows if entry["uuid"] == uuid), None)
    check(row, "The backup schedule is missing from the list")
    if "databases_to_backup" not in row:
        return "unreported"
    selected = row["databases_to_backup"] or "empty"
    return selected if selected in ("postgres", "sales", "empty") else "other"


def test_PRSJ_54(bench):
    """Use the same database for backup and restore when POSTGRES_DB selects the initial database."""
    route, container = engines._create(bench, PG, image=PG15, postgres_db="postgres")
    bench.step = "Set the initial database with a runtime variable before first start"
    bench.api("POST", route + "/envs", 201, {"key": "POSTGRES_DB", "value": "sales"})
    _start_sales(bench, route, container)
    schedule = schedules._backup(bench, route, enabled=False)
    bench.step = "Clear the database selection and run a default backup"
    bench.api("PATCH", schedule, 200, {"databases_to_backup": None, "backup_now": True})
    path = _backup(bench, schedule)
    selected = _selection(bench, schedule)
    bench.step = "Change the active order and restore the default backup on the same server"
    db._change_row(container, PG, "sales")
    status = _import(bench, route, path, replace_existing=True)
    bench.step = "Compare both orders after the default restore"
    sales, postgres = _pg_row(container, "sales"), _pg_row(container, "postgres")
    check(status == "finished" and sales == "sales" and postgres == "postgres",
          f"Runtime default sales, selection {selected}, archive {_archive_label(path)}, import {status}, "
          f"sales contains {sales}, postgres contains {postgres}")


def test_PRSJ_55(bench):
    """Back up the new default on the next scheduled run after a change before first start."""
    route, container = engines._create(bench, PG, image=PG15, postgres_db="postgres")
    schedule = schedules._backup(bench, route, enabled=False)
    before = _selection(bench, schedule)
    bench.step = "Change the initial database before the first start"
    bench.api("PATCH", route, 200, {"postgres_db": "sales"})
    _start_sales(bench, route, container)
    bench.step = "Enable the existing minute schedule without requesting an immediate backup"
    bench.api("PATCH", schedule, 200, {"enabled": True})
    try:
        path = _backup(bench, schedule)
    finally:
        bench.api("PATCH", schedule, 200, {"enabled": False})
    after = _selection(bench, schedule)
    target, copy = db._db(bench, image=PG15, postgres_user="reader", postgres_db="recovery")
    status = _import(bench, target, path)
    bench.step = "Read the row restored into a separate database with another user"
    actual = _pg_row(copy)
    check(status == "finished" and actual == "sales",
          f"Initial database changed to sales, selection {before} then {after}, automatic archive {_archive_label(path)}, "
          f"import {status}, recovery contains {actual}")


def _activity(container):
    # The database API queues work without returning an activity ID.
    # Read only status and a flag for the fixed message shown in the start log.
    check(re.fullmatch(r"[a-zA-Z0-9_-]+", container), "Unexpected database ID format")
    sql = ("SELECT id, properties->>'status', CASE WHEN description LIKE '%Database started.%' "
           "THEN 1 ELSE 0 END FROM activity_log WHERE properties->>'operation'='database-start' "
           f"AND properties->>'type_uuid'='{container}' ORDER BY id DESC LIMIT 1")
    rows = sqlite_query(sql) if os.environ["DATABASE"] == "sqlite" else postgres_query(sql, "coolify")
    return rows[0] if rows else (None, None, 0)


def _action(bench, route, container, action):
    previous = _activity(container)[0]
    bench.api("POST", route + "/" + action, 200, {})

    def ended():
        number, status, message = _activity(container)
        if number != previous and status in ("finished", "error", "failed", "cancelled", "killed", "closed"):
            return status, str(message) == "1"

    return wait(ended, f"the database {action} activity to finish", 55)


def _server(container):
    row = inspect(container)
    if not row or not row["State"]["Running"] or row["State"]["Restarting"]:
        return "offline"
    try:
        version = db._query(container, PG, "SELECT current_setting('server_version_num')::int / 10000")
    except CheckFailed:
        return "offline"
    return version if version in ("15", "17", "18") else "other"


def _state(bench, route, container):
    saved = (bench.api("GET", route).get("status") or "").split(":")[0]
    if saved not in ("running", "starting", "restarting", "degraded", "exited", "stopped"):
        saved = "other"
    row = inspect(container)
    if not row:
        return f"API {saved}, container missing"
    actual = row["State"]["Status"]
    if actual not in ("running", "restarting", "created", "exited", "dead"):
        actual = "other"
    return f"API {saved}, Docker {actual}, restarts {int(row['RestartCount'])}"


def test_PRSJ_56(bench):
    """Report a failed PostgreSQL major change and recover the original row on the original version."""
    route, container = db._db(bench, image=PG15, postgres_db="sales")
    db._write_row(container, PG, marker="original")
    check(_server(container) == "15", "The first connection did not reach PostgreSQL 15")
    time.sleep(10)  # Keep the separate PRDB-10 overlap case out of this check.
    bench.step = "Change the running database from PostgreSQL 15 to 17"
    response = bench.http.patch(route, json={"image": PG17})
    if response.status_code == 422:
        check(_server(container) == "15" and _pg_row(container) == "original",
              "The image edit was refused but the original database is no longer readable")
        return
    check(response.status_code == 200, f"Version edit returned HTTP {response.status_code}")
    result, announced = _action(bench, route, container, "restart")
    bench.step = "Compare the start result with the PostgreSQL process"
    # Give a crashing process time to exit and the previous activity time to release its lock.
    time.sleep(10)
    row = inspect(container)
    attempted = bool(row and row["Config"]["Image"] == PG17)
    incompatible = attempted and "database files are incompatible" in docker(
        "logs", "--tail", "60", row["Id"], logs=True).lower()
    served = _server(container)
    before = _state(bench, route, container)
    kept = served != "offline" and _pg_row(container) == "original"
    bench.step = "Restore the original image and check the same row on PostgreSQL 15"
    bench.api("PATCH", route, 200, {"image": PG15})
    retry, _ = _action(bench, route, container, "restart")
    try:
        wait(lambda: _server(container) == "15", "PostgreSQL 15 after recovery", 30)
    except CheckFailed:
        pass  # Include both attempts in the same failure message.
    recovered = _server(container)
    marker = _pg_row(container) if recovered == "15" else "unreadable"
    accurate = (result in ("error", "failed") and not announced) or (served == "17" and kept)
    check(accurate and retry == "finished" and marker == "original",
          f"17 restart {result}, says started {announced}, {before}, SQL {served}, "
          f"17 container {attempted}, incompatible files {incompatible}. "
          f"Return to 15 {retry}, SQL {recovered}, row {marker}")


def _pinned_image():
    # Read real published references on the runner. A leading decimal number
    # of 18 or higher in the digest can accidentally give the correct mount.
    for tag in ("postgres:18.1-alpine", "postgres:18.2-alpine"):
        docker_checked("PostgreSQL 18 image pull failed", "pull", tag)
        image = json.loads(docker_checked("Image metadata unavailable", "image", "inspect", tag))[0]
        check("/var/lib/postgresql" in (image["Config"].get("Volumes") or {}),
              "The PostgreSQL 18 image does not declare the parent volume")
        reference = next((value for value in image["RepoDigests"]
                          if re.fullmatch(r"(?:docker.io/library/)?postgres@sha256:[a-f0-9]{64}", value)), None)
        check(reference, "Docker has no published PostgreSQL image digest")
        leading = re.match(r"[0-9]+", reference.rsplit(":", 1)[1])
        if not leading or int(leading[0]) < 18:
            break
    return reference, image["Id"]


def test_PRSJ_57(bench):
    """Start PostgreSQL 18 pinned by digest and keep its row on the next restart."""
    bench.step = "Read the published digest and declared volume of a PostgreSQL 18 image"
    reference, image_id = _pinned_image()
    route, container = engines._create(bench, PG, image=reference, postgres_db="sales")
    bench.step = "Start a new database with the digest and no version tag"
    result, announced = _action(bench, route, container, "start")
    row = inspect(container)
    check(row, f"Digest start {result}, no container, says started {announced}")
    check(row["Image"] == image_id, f"Digest start {result}, container uses a different image")
    old_path = any(m["Destination"] == "/var/lib/postgresql/data" for m in row["Mounts"])
    bench.step = "Check that the server accepts SQL on the first start"
    try:
        wait(lambda: _server(container) == "18", "PostgreSQL 18 on the pinned image", 20)
    except CheckFailed:
        output = docker("logs", "--tail", "60", row["Id"], logs=True).lower()
        mount_warning = "/var/lib/postgresql/data" in output
        raise CheckFailed(f"Digest start {result}, says started {announced}, {_state(bench, route, container)}, "
                          f"SQL {_server(container)}, old path mounted {old_path}, "
                          f"old path in log {mount_warning}") from None
    db._write_row(container, PG, marker="original")
    time.sleep(10)
    bench.step = "Restart the same digest and read the original row"
    retry, _ = _action(bench, route, container, "restart")
    try:
        wait(lambda: _server(container) == "18", "PostgreSQL 18 after restart", 25)
    except CheckFailed:
        raise CheckFailed(f"Digest restart {retry}, {_state(bench, route, container)}, "
                          f"SQL {_server(container)}, old path mounted {old_path}") from None
    marker = _pg_row(container)
    check(result == retry == "finished" and marker == "original",
          f"Digest start {result}, restart {retry}, SQL 18, old path mounted {old_path}, row {marker}")
